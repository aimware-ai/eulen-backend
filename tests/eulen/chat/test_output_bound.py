"""What the output bound is, and what it is not (§9.3, §18.5, §18.9).

**The bound is a number this backend sends, not a promise the route keeps.** Every call
carries `max_tokens` and the cap is what makes a hold and a worst-case cost exact
(`eulen/accounts/pricing/bounds.py`), but `eval/thinking/runs/primary.jsonl` holds one `low`
turn that reported 17,007 output tokens against the 16,000 sent — with an answer that ends
normally, so the model was not cut off by the bound: it went past it. Every other turn in
the three `eval/thinking/runs/*.jsonl` files stayed inside its cap.

Two behaviours follow from that and neither was asserted anywhere, so both are pinned here
against the real application — the real database, the real Redis-backed stream, the real
`TurnRunner`, with only the provider answered in-process by a `MockTransport` (this
package's `conftest`):

1. **An over-cap generation is recorded, not silently absorbed.** `TurnRunner._finish`
   logs the warning with the provider's own count and the cap this turn sent, and the
   generation row keeps the count the provider reported rather than the cap.
2. **A `length` finish is a `truncated` turn, and the client is told so.** `GenerationStatus`
   has a terminal state that is not `complete` and not a failure, the answer the model did
   produce stays in the thread, the reservation settles rather than releasing — §18.5
   charges exactly what was generated — and the last event on the stream is
   `output_truncated` rather than `done`, because a client must be able to offer the rest
   instead of presenting an answer that merely stops.

Both tests need Postgres and Redis; this suite skips cleanly without them, as every
route-level test here does (§29.3).
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable, Sequence
from typing import Any

import httpx
import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import CreditLedgerEntry, LedgerLine, LedgerStatus
from eulen.accounts.models import DEFAULT_REASONING_TEMPERATURE
from eulen.chat import turn
from eulen.chat.models import Generation, GenerationStatus
from eulen.chat.runtime import ChatRuntime
from eulen.chat.streaming import EventKind
from eulen.inference.reasoning import WIRE_EFFORT
from eulen.knowledge.routing import RoutingDecision
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat.conftest import NO_RETRIEVAL, install
from tests.eulen.inference.conftest import (
    OUTPUT_CAPS,
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)

TOKEN = "output-bound-student"

CAP = OUTPUT_CAPS[WIRE_EFFORT[DEFAULT_REASONING_TEMPERATURE].value]
"""The `max_tokens` the default dial's turn carries — `medium` → wire `high`, 96,000.

Read from the suite's own cap mapping rather than written out, because what these tests
assert is the *relationship* between the cap and what the provider reported; a literal here
would pass on the day the cap moved and the relationship did not.
"""

OVER_CAP = CAP + 7
"""What the provider reports on a turn that went past the bound.

Small enough to be an ordinary overrun rather than a fantasy: the measured row is 1,007
tokens past a 16,000 cap, and this is the same shape one rung up.
"""

WARNING = "The provider returned more output than the bound this turn sent"
"""`TurnRunner._finish`'s own line, matched by text so a second warning cannot satisfy it."""

pytestmark = pytest.mark.usefixtures("answering_api")


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    identity.issue(TOKEN)
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


def reporting(
    *,
    finish_reason: str = "stop",
    output_tokens: int,
    chunks: Sequence[str] = ("an answer that ends normally",),
    routing: RoutingDecision | None = NO_RETRIEVAL,
) -> Callable[[httpx.Request], httpx.Response]:
    """A provider that streams `chunks`, then states how the generation ended and what it cost.

    One transport for both call shapes, as the other route tests use: the router's structured
    call is a non-streamed request and the generation is a streamed one. `finish_reason` is
    the provider's own statement — `stop` for a generation the model chose to end (which is
    what an over-cap turn looked like when it was measured) and `length` for one it ran out
    of room on — and `output_tokens` is what its `usage` block reports, never what this
    backend sent.
    """

    def respond(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = json.loads(request.content)
        if not body.get("stream"):
            if routing is not None and body.get("response_format") is not None:
                return httpx.Response(
                    200, json=completion_payload(content=routing.model_dump_json())
                )
            return httpx.Response(200, json=completion_payload(content="".join(chunks)))
        payload = [chunk_payload(delta={"content": text}) for text in chunks]
        payload.append(chunk_payload(delta={}, finish_reason=finish_reason))
        payload.append(
            chunk_payload(usage=usage_payload(prompt_tokens=400, completion_tokens=output_tokens))
        )
        return stream_response(payload)

    return respond


async def _thread(api: httpx2.AsyncClient) -> str:
    created = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert created.status_code == status.HTTP_201_CREATED
    identifier: str = created.json()["id"]
    return identifier


async def _ask(api: httpx2.AsyncClient, thread: str, content: str = "What is mitosis?") -> str:
    answered = await api.post(
        f"/v1/threads/{thread}/messages", headers=bearer(TOKEN), json={"content": content}
    )
    assert answered.status_code == status.HTTP_200_OK, answered.text
    return answered.text


def _events(body: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse an SSE body into (event, data) pairs, as `test_routes` does."""
    parsed: list[tuple[str, dict[str, Any]]] = []
    for frame in body.split("\n\n"):
        if not frame.strip():
            continue
        kind = ""
        payload: dict[str, Any] = {}
        for line in frame.splitlines():
            if line.startswith("event: "):
                kind = line.removeprefix("event: ")
            elif line.startswith("data: "):
                payload = json.loads(line.removeprefix("data: "))
        parsed.append((kind, payload))
    return parsed


async def _generation(runtime: ChatRuntime) -> Generation:
    async with runtime.database.session() as session:
        return (await session.execute(select(Generation))).scalars().one()


async def _ledger(runtime: ChatRuntime, generation: Generation) -> CreditLedgerEntry:
    async with runtime.database.session() as session:
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(
                    CreditLedgerEntry.reservation_id == generation.reservation_id
                )
            )
        ).scalar_one()
        return entry


async def _line(runtime: ChatRuntime, generation: Generation, purpose: Purpose) -> LedgerLine:
    """The one ledger line a given call wrote for this turn (§18.6).

    **`ledger_lines` is the per-call record — "one row per cost an action caused" — so this is
    where a single generation's own count lives.** `_ledger` above reads the *action* row,
    whose token columns are `ledger._totals`' sum over every student line the turn wrote, and
    a turn writes more than one: it routes before it answers, and the router's own response
    reports output of its own (`completion_payload`'s 700 by default). Two different facts,
    and the tests below need both — the per-call one to say what a charge was drawn from, the
    per-action one to say the action was not clamped.
    """
    async with runtime.database.session() as session:
        return (
            await session.execute(
                select(LedgerLine).where(
                    LedgerLine.reservation_id == generation.reservation_id,
                    LedgerLine.purpose == purpose.value,
                )
            )
        ).scalar_one()


# ------------------------------------------------- an overrun is recorded, not absorbed ---


async def test_a_generation_past_the_cap_is_logged_with_both_numbers(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """§18.5's bound is a request, so the one turn that went past it must leave a trace.

    The warning is the whole point of the change that added it: a hold and a worst-case cost
    bound are sized from this cap, an overrun is the one thing that arithmetic cannot
    absorb, and before this line existed nothing recorded that it had happened. Both numbers
    are asserted because one alone is not a finding — the count without the cap cannot say
    whether the route went past anything.
    """
    install(api_app, reporting(output_tokens=OVER_CAP))

    with caplog.at_level(logging.WARNING, logger=turn.__name__):
        await _ask(api, await _thread(api))

    [warned] = [
        record
        for record in caplog.records
        if record.name == turn.__name__ and WARNING in record.getMessage()
    ]
    assert warned.levelno == logging.WARNING
    fields = vars(warned)
    assert (fields["output_tokens"], fields["max_output_tokens"]) == (OVER_CAP, CAP)
    assert fields["reasoning_effort"] == WIRE_EFFORT[DEFAULT_REASONING_TEMPERATURE].value


async def test_the_row_keeps_the_provider_count_rather_than_the_cap(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """A cap clamped onto the row would hide exactly what the warning reports.

    `usage_output_tokens` is settlement's number (§18.6) — the same one the ledger charges
    — so a row capped to what Eulen asked for would understate the charge it was drawn from
    and disagree with the provider's own account of the call.
    """
    runtime = install(api_app, reporting(output_tokens=OVER_CAP))

    await _ask(api, await _thread(api))

    generation = await _generation(runtime)
    assert generation.usage_output_tokens == OVER_CAP
    assert generation.reasoning_effort == WIRE_EFFORT[DEFAULT_REASONING_TEMPERATURE].value

    # **Asserted on the line, because that is where the charge was drawn from.** The
    # generation row is one call's record and `ledger_lines` is one call's record, so they
    # are the two ends of the same fact and they must agree. This assertion used to be made
    # against `_ledger`'s action row instead, which reads `ledger._totals`' sum over *every*
    # student line the turn wrote — so it was asserting that a turn makes exactly one call,
    # which is not a property of the product. A turn routes before it answers, the router's
    # response reports output of its own, and the sum therefore lands 700 above the
    # generation's count by default (`completion_payload`). The equality held only by
    # accident, on a turn whose other calls happened to report nothing.
    line = await _line(runtime, generation, Purpose.CHAT)
    assert line.output_tokens == OVER_CAP
    assert line.estimated is False, "the provider's usage block arrived, so nothing is estimated"

    # And the action is not clamped either: the entry's total contains the provider's count
    # rather than the cap this turn sent. A row written from `max_tokens` would sit at or
    # below `CAP`, which is what makes this half of the test able to fail on its own.
    entry = await _ledger(runtime, generation)
    assert entry.usage_output_tokens is not None
    assert entry.usage_output_tokens >= line.output_tokens
    assert entry.usage_output_tokens > CAP


# ------------------------------------------------- a length finish is a truncated turn ---


async def test_a_length_finish_is_truncated_and_told_to_the_client(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§18.5, item 2 of the change: the provider's own statement decides how a turn ended.

    Both were `complete` before, so a student whose model ran out of room received an answer
    that simply stopped and nothing anywhere could count how often the bound is hit. The
    terminal event is `output_truncated` on the `error` kind — already terminal, so a follower
    stops where it always did and no new event kind was invented — and `done` is not emitted,
    because the turn did not finish on its own terms.
    """
    runtime = install(api_app, reporting(finish_reason="length", output_tokens=90))

    body = await _ask(api, await _thread(api))

    events = _events(body)
    kinds = [kind for kind, _ in events]
    assert events[-1] == (EventKind.ERROR.value, {"code": "output_truncated"})
    assert EventKind.DONE.value not in kinds, kinds
    generation = await _generation(runtime)
    assert generation.status is GenerationStatus.TRUNCATED
    assert generation.finish_reason == "length"


async def test_a_truncated_answer_is_kept_and_charged_rather_than_released(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """The answer is real, and §18.5 charges exactly what was generated.

    A truncated turn is the student's cost, not an absorbed one (§18.9 Group B): the bound
    that ended it is the one their own dial carries, and the text it did produce was
    delivered. So the reservation settles — where a failed turn's is released — and the
    answer stays in the thread rather than being withdrawn.
    """
    runtime = install(api_app, reporting(finish_reason="length", output_tokens=90))
    thread = await _thread(api)

    await _ask(api, thread)

    detail = (await api.get(f"/v1/threads/{thread}", headers=bearer(TOKEN))).json()
    [_, answer] = detail["messages"]
    assert answer["content"] == "an answer that ends normally"
    generation = await _generation(runtime)
    entry = await _ledger(runtime, generation)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits is not None and entry.charged_credits > 0
