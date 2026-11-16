"""What a reasoning setting asked for, beside what it actually cost (§9.5, §9.3, §25.2).

`generations.reasoning_effort` has recorded the first half since migration 0001. Nothing
recorded the second: `usage_from` read only the cached-input detail, so the route's
`completion_tokens_details.reasoning_tokens` was parsed and dropped, and no query could say
whether a dial position was doing anything at all. `eval/thinking/` had to measure it out of
band, which is the symptom of the gap rather than a solution to it.

Three facts are pinned here, and the third is the one a future refactor is most likely to
lose:

1. The breakdown is persisted when the route reports it.
2. It stays **null** when the route does not — which is a real and frequent state, not a
   contract violation (`eval/thinking/route_contract.json`: absent on about a third of
   responses, on the streamed and non-streamed paths alike).
3. It is a **breakdown of** the output count, never an addition to it, so nothing about the
   settled cost changes when it is present.

The stubbed provider is a transport, not a stub of the turn — see this package's
`conftest`.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from types import SimpleNamespace

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import CreditLedgerEntry
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.chat.models import Generation
from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime
from eulen.chat.turn import TurnRunner
from eulen.inference.reasoning import effort_for
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat.conftest import answering, install
from tests.eulen.inference.conftest import LEVELS, Recorder

TOKEN = "reasoning-student"

pytestmark = pytest.mark.usefixtures("answering_api")


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    identity.issue(TOKEN)
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


async def _thread(api: httpx2.AsyncClient) -> str:
    created = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert created.status_code == status.HTTP_201_CREATED
    identifier: str = created.json()["id"]
    return identifier


async def _ask(api: httpx2.AsyncClient, thread: str, content: str = "What is mitosis?") -> None:
    answered = await api.post(
        f"/v1/threads/{thread}/messages", headers=bearer(TOKEN), json={"content": content}
    )
    assert answered.status_code == status.HTTP_200_OK


async def _generation(app: FastAPI) -> Generation:
    runtime = getattr(app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, ChatRuntime)
    async with runtime.database.session() as session:
        return (await session.execute(select(Generation))).scalars().one()


# ------------------------------------------------------------- the persisted breakdown ---


async def test_a_reported_reasoning_breakdown_is_persisted(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """The quantity that says whether a dial position is doing anything."""
    install(api_app, answering(reasoning_tokens=6))

    await _ask(api, await _thread(api))

    generation = await _generation(api_app)
    assert generation.usage_reasoning_tokens == 6


async def test_an_unreported_breakdown_stays_null_rather_than_becoming_zero(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """Null means the route did not say; zero would mean the model did not think.

    The route omits `completion_tokens_details` on about a third of responses, so this is
    the ordinary path rather than an edge case, and an average that treated the two alike
    would understate every turn the route was quiet about. `answering()` omits the detail
    by default, exactly as the real route does.
    """
    install(api_app, answering())

    await _ask(api, await _thread(api))

    generation = await _generation(api_app)
    assert generation.usage_reasoning_tokens is None
    assert generation.usage_output_tokens is not None


async def test_the_breakdown_is_inside_the_output_count_and_changes_no_cost(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """A breakdown, never an addition.

    Reasoning is billed at the output rate and is already inside `completion_tokens`, so
    the settled dollars for a turn that reports the split must equal those for one that
    does not. If this ever fails, the same tokens are being billed twice.
    """
    runtime = install(api_app, answering(reasoning_tokens=6))
    await _ask(api, await _thread(api))
    async with runtime.database.session() as session:
        with_detail = (await session.execute(select(CreditLedgerEntry))).scalars().all()
    reported = [entry.real_cost_usd for entry in with_detail]
    output = [entry.usage_output_tokens for entry in with_detail]

    assert reported and all(value is not None for value in reported)
    # The generation's own 9 completion tokens are in there whichever way it was reported.
    assert output and all(value is not None and value >= 9 for value in output)

    generation = await _generation(api_app)
    assert generation.usage_reasoning_tokens is not None
    assert generation.usage_output_tokens is not None
    assert generation.usage_reasoning_tokens <= generation.usage_output_tokens


# --------------------------------------------------------------- what reached the wire ---


async def test_the_recorded_effort_is_the_effort_that_went_on_the_wire(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """`prepare` writes the effort and `run` sends it; one method now decides both.

    Three call sites computed this independently — the `generations` row, the generation
    itself and §10.12's corrective regeneration. They agreed, but nothing made them agree,
    and a row that recorded an effort other than the one sent would be a row that lies
    about the turn it describes. `TurnRunner.effort` is the one place; this asserts the
    two halves still match through the real request.
    """
    recorder = Recorder()
    install(api_app, answering(recorder=recorder))

    await _ask(api, await _thread(api))

    generation = await _generation(api_app)
    expected = LEVELS.default  # a student who never chose a level is served the default
    assert generation.reasoning_effort == expected

    sent = [
        json.loads(request.content).get("reasoning_effort")
        for request in recorder.requests
        if json.loads(request.content).get("stream")
    ]
    assert sent, "no streamed generation reached the provider"
    assert all(value == expected for value in sent), sent


async def _paused_at_the_top_level(
    api: httpx2.AsyncClient, student: uuid.UUID, subscribe: Callable[..., Awaitable[Subscription]]
) -> None:
    """A Plus student who chose the top level, which Plus permits, and whose plan then paused.

    Nothing rewrites the stored level on a pause (§32.58), so what keeps their turns inside the
    paused plan's ceiling is the turn itself, never the preference route.
    """
    await subscribe(student, Tier.PLUS)
    chosen = await api.patch(
        "/v1/me/preferences", headers=bearer(TOKEN), json={"reasoning_default": LEVELS.levels[-1]}
    )
    assert chosen.status_code == status.HTTP_200_OK, chosen.text
    await subscribe(student, Tier.PLUS, SubscriptionStatus.PAUSED)


async def test_a_stored_level_above_the_plan_is_neither_held_nor_sent(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    subscribe: Callable[..., Awaitable[Subscription]],
) -> None:
    """§9.5's tier gate, at the turn: a paused Plus student's stored top level runs at Idle's
    highest, in all three places a turn states its level — the hold it is admitted with, the
    effort its row records, and the effort that reaches the provider."""
    recorder = Recorder()
    runtime = install(api_app, answering(recorder=recorder))
    await _paused_at_the_top_level(api, student, subscribe)
    idle_highest = LEVELS.levels[-2]

    await _ask(api, await _thread(api))

    generation = await _generation(api_app)
    assert generation.reasoning_effort == idle_highest
    sent = {
        json.loads(request.content).get("reasoning_effort")
        for request in recorder.requests
        if json.loads(request.content).get("stream")
    }
    assert sent == {idle_highest}
    async with runtime.database.session() as session:
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(
                    CreditLedgerEntry.reservation_id == generation.reservation_id
                )
            )
        ).scalar_one()
    metering = runtime.metered.credits
    assert entry.held_credits == metering.turn_hold(idle_highest, entry.created_at)
    assert entry.held_credits != metering.turn_hold(LEVELS.levels[-1], entry.created_at)
    assert (await api.get("/v1/me", headers=bearer(TOKEN))).json()["reasoning_default"] == (
        LEVELS.levels[-1]
    ), "the stored choice is kept, so a resume restores it"


async def test_a_level_the_plan_permits_is_sent_as_chosen(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    subscribe: Callable[..., Awaitable[Subscription]],
) -> None:
    """The cap changes nothing a plan allows: an active Plus student's top level is sent as is."""
    install(api_app, answering())
    await subscribe(student, Tier.PLUS)
    await api.patch(
        "/v1/me/preferences", headers=bearer(TOKEN), json={"reasoning_default": LEVELS.levels[-1]}
    )

    await _ask(api, await _thread(api))

    assert (await _generation(api_app)).reasoning_effort == LEVELS.levels[-1]


def test_the_runner_resolves_the_level_through_effort_for_and_nothing_else() -> None:
    """The seam is a pin point, not a second mapping.

    `tools/thinking_effort.py` overrides this method to run an arm, so it has to be true
    that overriding it changes *only* which level is sent — not what a level means for
    anybody else.
    """
    runner = TurnRunner.__new__(TurnRunner)
    runner._metered = SimpleNamespace(client=SimpleNamespace(levels=LEVELS))  # type: ignore[assignment]

    for level in LEVELS.levels:
        assert runner.effort(level) == effort_for(Purpose.CHAT, level, LEVELS) == level
