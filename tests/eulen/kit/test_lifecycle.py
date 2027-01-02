"""How a Kit request lives and ends (§16.7): resent, left, continued, stopped with its key, and read
again.

Each test here stands for a way the first version went wrong, found by review: a failure replayed
for ever, a resend that stopped the work it was following, a conversation that showed one branch of
itself to another, an answer that could still be read after its key was told to forget.
"""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx2
import openai
import pytest
from sqlalchemy import func, select, update

from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import CreditLedgerEntry, LedgerStatus
from eulen.accounts.models import KitKey
from eulen.accounts.subscriptions import Tier
from eulen.agent.models import CouncilSession, DeepResearchRun
from eulen.chat import attachment_context, kit_threads, service
from eulen.chat.models import Generation, GenerationStatus, Message, MessageRole, Thread
from eulen.inference import tokens
from eulen.kit import requests, runners
from eulen.kit.models import KitRequestStatus
from eulen.kit.responses import response_id
from tests.conftest import bearer
from tests.eulen.chat import windows
from tests.eulen.chat.conftest import InlineQueue
from tests.eulen.kit.conftest import TOKEN, Caller, Kit, add_paper, admitted
from tests.eulen.kit.test_answers import (
    CITED,
    LONG,
    _running,
    script_cards,
    script_council,
    script_draft,
    script_research,
    through_chat,
    through_responses,
)
from tests.eulen.kit.test_surface import ANSWER, QUESTION, _prompt, _rows

KitFor = Callable[..., Awaitable[Kit]]

CHAT: Final = "/kit/v1/chat/completions"
RESPONSES: Final = "/kit/v1/responses"
ONCE: Final = {"Idempotency-Key": "once"}
OTHERS: Final[tuple[dict[str, Any], ...]] = (
    {"input": "Something else"},
    {"input": QUESTION, "instructions": "Briefly"},
)
LENGTHY: Final = ("One cell ", "becomes two ", "and then four ", "and so on, for ever.")


def asking(model: str = "eulen", question: str = QUESTION, **extra: Any) -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": question}], **extra}


async def charged(kit: Kit) -> list[uuid.UUID]:
    """The reservation of each action that was charged for."""
    async with kit.runtime.database.session() as session:
        return list(
            await session.scalars(
                select(CreditLedgerEntry.reservation_id).where(
                    CreditLedgerEntry.status == LedgerStatus.SETTLED
                )
            )
        )


async def count(kit: Kit, what: type[Any]) -> int:
    async with kit.runtime.database.session() as session:
        return int(await session.scalar(select(func.count()).select_from(what)) or 0)


def held_at(kit: Kit, purpose: Purpose) -> tuple[asyncio.Event, asyncio.Event]:
    """Stop the work at `purpose`: the first event says it got there, the second lets it go on."""
    there, go_on = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        there.set()
        await go_on.wait()

    kit.model.before(purpose.value, hold)
    return there, go_on


async def within(waited: Awaitable[Any], seconds: float = 20) -> Any:
    async with asyncio.timeout(seconds):
        return await waited


class TestAResend:
    async def test_after_a_dropped_connection_gets_the_whole_answer_charged_once(
        self, kit: Kit
    ) -> None:
        kit.model.gate = asyncio.Event()
        caller = Caller(kit, CHAT, asking(stream=True), idempotency_key="once")
        await _running(kit)
        await caller.leave()
        [row] = await _rows(kit)
        assert (row.status, row.idempotency_key) == (KitRequestStatus.RUNNING, "once")

        kit.model.gate.set()
        again = await kit.openai.chat.completions.create(**asking(), extra_headers=ONCE)

        assert again.choices[0].message.content == ANSWER
        assert again.choices[0].finish_reason == "stop"
        await InlineQueue.settle()
        assert len(kit.model.streamed) == 1
        assert len(await charged(kit)) == 1

    @pytest.mark.parametrize("experience", list(LONG))
    async def test_finds_long_work_that_went_on_without_its_caller(
        self, kit: Kit, experience: str
    ) -> None:
        await add_paper(kit)
        script_research(kit, CITED)
        script_council(kit, ANSWER)
        there, go_on = held_at(kit, Purpose(LONG[experience]))
        caller = Caller(kit, CHAT, asking(experience, stream=True), idempotency_key="once")
        await within(there.wait())
        await caller.leave()
        go_on.set()
        await InlineQueue.settle()
        again = await through_chat(kit, experience, QUESTION, extra_headers=ONCE)
        assert again.choices[0].message.content.startswith(
            CITED if "research" in experience else ANSWER
        )
        assert len(await _rows(kit)) == 1

    async def test_of_a_draft_that_was_left_writes_it_again_uncharged_before(
        self, kit: Kit
    ) -> None:
        script_draft(kit, "Cells", "They divide.")
        there, go_on = held_at(kit, Purpose.AGENT_TASK)
        caller = Caller(kit, CHAT, asking("eulen-writer"), idempotency_key="once")
        await within(there.wait())
        await caller.leave()
        go_on.set()
        [left] = await _rows(kit)
        assert (left.status, left.idempotency_key) == (KitRequestStatus.CANCELLED, None)
        assert await charged(kit) == []

        again = await kit.openai.chat.completions.create(
            **asking("eulen-writer"), extra_headers=ONCE
        )
        assert again.choices[0].message.content == "# Cells\n\nThey divide."
        assert len(await charged(kit)) == 1

    async def test_after_a_failure_is_asked_afresh(self, kit: Kit) -> None:
        kit.model.refuses = True
        with pytest.raises(openai.APIStatusError) as failed:
            await kit.openai.chat.completions.create(**asking(), extra_headers=ONCE)
        assert failed.value.status_code == 503
        kit.model.refuses = False
        again = await kit.openai.chat.completions.create(**asking(), extra_headers=ONCE)
        assert again.choices[0].message.content == ANSWER

    async def test_after_a_refusal_is_refused_for_the_same_reason(self, kit: Kit) -> None:
        for _ in range(2):
            with pytest.raises(openai.BadRequestError, match="not a level"):
                await kit.openai.chat.completions.create(
                    **asking(), reasoning_effort="medium", extra_headers=ONCE
                )
        assert [row.idempotency_key for row in await _rows(kit)] == [None, None]

    async def test_work_that_fails_unattended_frees_its_key(self, kit: Kit) -> None:
        kit.model.gate, kit.model.breaks = asyncio.Event(), True
        caller = Caller(kit, CHAT, asking(), idempotency_key="once")
        await _running(kit)
        await caller.leave()
        kit.model.gate.set()
        await InlineQueue.settle()
        kit.model.gate, kit.model.breaks = None, False
        again = await kit.openai.chat.completions.create(**asking(), extra_headers=ONCE)
        assert again.choices[0].message.content == ANSWER
        assert [row.status for row in await _rows(kit)] == [
            KitRequestStatus.FAILED,
            KitRequestStatus.SUCCEEDED,
        ]

    async def test_two_at_once_are_one_request(self, kit: Kit) -> None:
        both = await asyncio.gather(
            *(kit.openai.chat.completions.create(**asking(), extra_headers=ONCE) for _ in range(2))
        )
        assert [found.choices[0].message.content for found in both] == [ANSWER] * 2
        assert len(kit.model.streamed) == len(await _rows(kit)) == 1

    @pytest.mark.parametrize("stream", [False, True])
    async def test_of_one_whose_caller_left_before_it_began_is_answered_afresh(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch, stream: bool
    ) -> None:
        beginning = asyncio.Event()
        real = runners._require_worth
        left = False

        async def slow(*args: Any, **kwargs: Any) -> None:
            if not left:
                beginning.set()
                await asyncio.Event().wait()
            await real(*args, **kwargs)

        monkeypatch.setattr(runners, "_require_worth", slow)
        first = Caller(kit, CHAT, asking(), idempotency_key="once")
        await within(beginning.wait())
        resent = asyncio.create_task(
            kit.http.post(CHAT, headers=kit.headers | ONCE, json=asking(stream=stream))
        )
        await asyncio.sleep(0.3)
        assert not resent.done()
        left = True
        await first.leave()
        answer = await within(resent)
        assert answer.status_code == 200
        assert "two" in answer.text
        assert sorted(row.status for row in await _rows(kit)) == ["cancelled", "succeeded"]
        assert len(kit.model.streamed) == len(await charged(kit)) == 1

    async def test_of_ones_that_keep_coming_to_nothing_is_told_to_ask_again(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def nothing(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(runners, "_again", nothing)
        await through_chat(kit, "eulen", QUESTION, extra_headers=ONCE)
        answer = await kit.http.post(CHAT, headers=kit.headers | ONCE, json=asking())
        assert answer.status_code == 409
        assert answer.json()["error"]["code"] == "idempotency_key_in_use"

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("ends", ["written", "left"])
    async def test_of_a_draft_still_being_written_waits_for_it(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch, ends: str, stream: bool
    ) -> None:
        """As when a proxy holds the first connection open though its caller has gone."""
        monkeypatch.setattr(runners, "_BEGUN_WITHIN", 0.2)
        monkeypatch.setattr(runners, "KEEP_ALIVE_SECONDS", 0.2)
        script_draft(kit, "Cells", "They divide.")
        there, go_on = held_at(kit, Purpose.AGENT_TASK)
        body = {"model": "eulen-writer", "input": QUESTION}
        first = Caller(kit, RESPONSES, body, idempotency_key="once")
        await within(there.wait())
        resent = asyncio.create_task(
            kit.http.post(RESPONSES, headers=kit.headers | ONCE, json=body | {"stream": stream})
        )
        await asyncio.sleep(1)
        assert not resent.done()
        if ends == "left":
            await first.leave()
        go_on.set()
        answer = await within(resent)
        assert answer.status_code == 200, answer.text
        assert "They divide." in answer.text
        assert len(await charged(kit)) == 1
        rows = await _rows(kit)
        assert len(rows) == (1 if ends == "written" else 2)
        answered = next(row for row in rows if row.status == KitRequestStatus.SUCCEEDED)
        assert response_id(answered.id) in answer.text, "it names the request it is the answer of"
        assert all(response_id(row.id) not in answer.text for row in rows if row is not answered)
        if stream:
            assert answer.text.startswith(": ")
        await first.leave()

    async def test_that_leaves_while_it_waits_does_not_stop_a_draft(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(runners, "_BEGUN_WITHIN", 0.2)
        script_draft(kit, "Cells", "They divide.")
        there, go_on = held_at(kit, Purpose.AGENT_TASK)
        first = asyncio.create_task(
            kit.openai.chat.completions.create(**asking("eulen-writer"), extra_headers=ONCE)
        )
        await within(there.wait())
        for stream in (False, True):
            waiting = Caller(
                kit, CHAT, asking("eulen-writer", stream=stream), idempotency_key="once"
            )
            await asyncio.sleep(0.6)
            await waiting.leave()
        go_on.set()
        answer = await within(first)
        assert answer.choices[0].message.content == "# Cells\n\nThey divide."
        assert [row.status for row in await _rows(kit)] == [KitRequestStatus.SUCCEEDED]

    async def test_that_leaves_once_it_is_asked_afresh_stops_its_own(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(runners, "_BEGUN_WITHIN", 0.2)
        monkeypatch.setattr(runners, "KEEP_ALIVE_SECONDS", 0.2)
        script_draft(kit, "Cells", "They divide.")
        there, _ = held_at(kit, Purpose.AGENT_TASK)
        body = asking("eulen-writer", stream=True)
        first = Caller(kit, CHAT, body, idempotency_key="once")
        await within(there.wait())
        second = Caller(kit, CHAT, body, idempotency_key="once")
        await asyncio.sleep(1)
        afresh, _ = held_at(kit, Purpose.AGENT_TASK)
        await first.leave()
        await within(afresh.wait())
        assert [row.status for row in await _rows(kit)] == ["cancelled", "running"]
        await second.leave()
        assert [row.status for row in await _rows(kit)] == ["cancelled", "cancelled"]
        assert await admitted(kit) == await charged(kit) == []

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("waits", ["before it answers", "on an open connection"])
    @pytest.mark.parametrize("how", ["revoked", "forgotten"])
    async def test_waiting_when_the_owner_ends_the_first_is_not_asked_afresh(
        self,
        kit_for: KitFor,
        api: httpx2.AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
        how: str,
        waits: str,
        stream: bool,
    ) -> None:
        """The first looks at the key four times while the resend, which looked before its owner
        ended it, waits once. So it finds the first ended before it looks again."""
        kit = await kit_for(knows_me=True)
        opened = waits == "on an open connection"
        monkeypatch.setattr(runners, "_BEGUN_WITHIN", 0.2 if opened else 10.0)
        monkeypatch.setattr(runners, "KEEP_ALIVE_SECONDS", 0.25)
        waiting = asyncio.Event()
        real = runners._once_begun

        async def once_begun(*args: Any, seconds: float, every: float) -> Any:
            if opened is (every == 1.0):
                waiting.set()
            return await real(*args, seconds=seconds, every=every)

        monkeypatch.setattr(runners, "_once_begun", once_begun)
        script_draft(kit, "Cells", "They divide.")
        there, _ = held_at(kit, Purpose.AGENT_TASK)
        body = asking("eulen-writer", stream=stream)
        first = asyncio.create_task(kit.http.post(CHAT, headers=kit.headers | ONCE, json=body))
        await within(there.wait())
        resent = asyncio.create_task(kit.http.post(CHAT, headers=kit.headers | ONCE, json=body))
        await within(waiting.wait())
        place = f"/v1/kit/keys/{kit.key_id}"
        if how == "revoked":
            done = await api.delete(place, headers=bearer(TOKEN))
        else:
            done = await api.patch(place, headers=bearer(TOKEN), json={"knows_me": False})
        assert done.status_code == 200, done.text

        code = '"kit_key_invalid"' if how == "revoked" else '"unavailable"'
        for answer in [await within(first), await within(resent)]:
            assert code in answer.text, answer.text
            assert "They divide." not in answer.text
        assert len(kit.model.bodies(Purpose.AGENT_TASK.value)) == 1
        assert len(await _rows(kit)) == 1
        assert await admitted(kit) == await charged(kit) == []

    async def test_that_waited_long_enough_is_told_when_to_come_back(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(runners, "_BEGUN_WITHIN", 0.2)
        monkeypatch.setattr(runners, "KEEP_ALIVE_SECONDS", 0.2)
        monkeypatch.setattr(runners, "_WAITED_FOR", 0.5)
        script_draft(kit, "Cells", "They divide.")
        there, go_on = held_at(kit, Purpose.AGENT_TASK)
        first = Caller(kit, CHAT, asking("eulen-writer"), idempotency_key="once")
        await within(there.wait())
        answer = await within(
            kit.http.post(CHAT, headers=kit.headers | ONCE, json=asking("eulen-writer"))
        )
        assert answer.status_code == 409
        assert answer.json()["error"]["code"] == "idempotency_key_in_use"
        assert "x-should-retry" not in answer.headers
        assert int(answer.headers["retry-after"]) > 0
        go_on.set()
        await first.leave()

    @pytest.mark.parametrize("stream", [False, True])
    async def test_following_an_answer_that_is_stopped_is_not_given_half_of_it(
        self, kit: Kit, stream: bool
    ) -> None:
        kit.model.gate = asyncio.Event()
        body = {"model": "eulen", "input": QUESTION}
        first = Caller(kit, RESPONSES, body | {"stream": True}, idempotency_key="once")
        await _running(kit)
        resent = asyncio.create_task(
            kit.http.post(RESPONSES, headers=kit.headers | ONCE, json=body | {"stream": stream})
        )
        await asyncio.sleep(0.3)
        [row] = await _rows(kit)
        stopped = await kit.http.post(
            f"{RESPONSES}/{response_id(row.id)}/cancel", headers=kit.headers
        )
        assert stopped.status_code == 200, stopped.text
        answer = await within(resent)
        assert answer.status_code == (200 if stream else 409)
        assert "was stopped before it had finished" in answer.text
        assert ("response.failed" in answer.text) is stream
        await first.leave()

    async def test_with_another_question_is_refused(self, kit: Kit) -> None:
        await kit.openai.responses.create(model="eulen", input=QUESTION, extra_headers=ONCE)
        for other in OTHERS:
            with pytest.raises(openai.ConflictError) as refused:
                await kit.openai.responses.create(model="eulen", **other, extra_headers=ONCE)
            assert refused.value.code == "idempotency_key_reused"
        [row] = await _rows(kit)
        assert row.request_seal is not None and len(row.request_seal) == 32

    async def test_that_leaves_does_not_stop_the_first(self, kit: Kit) -> None:
        kit.model.gate = asyncio.Event()
        body: dict[str, Any] = {"model": "eulen", "input": QUESTION}
        first = asyncio.create_task(kit.openai.responses.create(**body, extra_headers=ONCE))
        await _running(kit)
        follower = Caller(kit, RESPONSES, body, idempotency_key="once")
        await asyncio.sleep(0.5)
        await follower.leave()
        kit.model.gate.set()
        answer = await first
        assert (answer.status, answer.output_text) == ("completed", ANSWER)
        read = await kit.openai.responses.retrieve(answer.id)
        assert (read.status, read.output_text) == ("completed", ANSWER)
        going_on = await kit.openai.responses.create(
            model="eulen", input="And then?", previous_response_id=answer.id
        )
        assert going_on.status == "completed"

    async def test_with_a_shorter_length_cuts_only_itself(self, kit: Kit) -> None:
        kit.model.words, kit.model.gate = LENGTHY, asyncio.Event()
        first = asyncio.create_task(
            kit.openai.chat.completions.create(**asking(), extra_headers=ONCE)
        )
        await _running(kit)
        second = asyncio.create_task(
            kit.openai.chat.completions.create(
                **asking(), max_completion_tokens=3, extra_headers=ONCE
            )
        )
        cut = await within(second)
        assert cut.choices[0].finish_reason == "length"
        kit.model.gate.set()
        whole = (await first).choices[0]
        assert (whole.message.content, whole.finish_reason) == ("".join(LENGTHY), "stop")


class TestReadingAgain:
    """What a replay and a stored read say is what the first caller was sent."""

    async def test_an_answer_cut_at_the_length_asked_for(self, kit: Kit) -> None:
        kit.model.words = LENGTHY
        bounded = {**asking(), "max_completion_tokens": 3, "extra_headers": ONCE}
        first = await kit.openai.chat.completions.create(**bounded)
        await InlineQueue.settle()
        again = await kit.openai.chat.completions.create(**bounded)
        assert first.choices[0].finish_reason == "length"
        assert again.choices[0].message.content == first.choices[0].message.content
        assert again.choices[0].finish_reason == first.choices[0].finish_reason
        assert again.usage == first.usage

    async def test_a_response_and_its_usage(self, kit: Kit) -> None:
        made = await kit.openai.responses.create(
            model="eulen",
            instructions="Be brief, please.",
            input=[
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "A long earlier answer, in a good many words."},
                {"role": "user", "content": QUESTION},
            ],
        )
        read = await kit.openai.responses.retrieve(made.id)
        assert read.output_text == made.output_text
        assert read.usage == made.usage

    async def test_a_stopped_answer_keeps_what_was_written(self, kit: Kit) -> None:
        kit.model.gate = asyncio.Event()
        caller = Caller(kit, RESPONSES, {"model": "eulen", "input": QUESTION})
        row = await _running(kit)
        await caller.leave()
        await InlineQueue.settle()
        read = await kit.openai.responses.retrieve(f"resp_{row.id.hex}")
        assert (read.status, read.output_text) == ("cancelled", ANSWER)

    async def test_a_background_answer_has_no_length_limit(self, kit: Kit) -> None:
        kit.model.words = LENGTHY
        ended = await through_responses(
            kit, "eulen", QUESTION, background=True, max_output_tokens=3
        )
        assert (ended.status, ended.output_text) == ("completed", "".join(LENGTHY))


class TestContinuingFromAnAnswer:
    """Each request that continues one has a conversation of its own, up to exactly that answer."""

    async def test_shows_nothing_of_what_else_was_asked_there(self, kit: Kit) -> None:
        first = await kit.openai.responses.create(model="eulen", input=QUESTION)
        for question in ("SIBLINGWORD one", "and another"):
            await kit.openai.responses.create(
                model="eulen", input=question, previous_response_id=first.id
            )
        assert "SIBLINGWORD" not in _prompt(kit)
        assert QUESTION in _prompt(kit) and ANSWER in _prompt(kit)

        scripts: tuple[tuple[str, Callable[[], None], Purpose], ...] = (
            ("eulen-writer", lambda: script_draft(kit, "Cells", "x"), Purpose.AGENT_TASK),
            ("eulen-quiz", lambda: script_cards(kit, "quiz"), Purpose.AGENT_TASK),
            ("eulen-council", lambda: script_council(kit, ANSWER), Purpose.COUNCIL_TAKE),
            (
                "eulen-deep-research",
                lambda: script_research(kit, ANSWER),
                Purpose.DEEP_RESEARCH_PLAN,
            ),
        )
        for experience, script, purpose in scripts:
            kit.model.answers.clear()
            script()
            await kit.openai.responses.create(
                model=experience,
                input="one cell becomes two",
                previous_response_id=first.id,
                background=experience in LONG,
            )
            await InlineQueue.settle()
            asked = json.dumps(kit.model.bodies(purpose.value))
            assert QUESTION in asked, experience
            assert "SIBLINGWORD" not in asked, experience

    async def test_many_at_once_neither_wait_nor_are_refused(self, kit: Kit) -> None:
        first = await kit.openai.responses.create(model="eulen", input=QUESTION)
        asked = len(kit.model.streamed)
        found = await asyncio.gather(
            *(
                kit.openai.responses.create(
                    model="eulen", input=f"BRANCH{number}", previous_response_id=first.id
                )
                for number in range(3)
            )
        )
        assert [each.status for each in found] == ["completed"] * 3
        for body in kit.model.streamed[asked:]:
            sent = json.dumps(body["messages"])
            assert sum(f"BRANCH{number}" in sent for number in range(3)) == 1

    @pytest.mark.parametrize("experience", list(LONG))
    async def test_long_work_keeps_its_question_and_its_files_once(
        self, kit: Kit, experience: str
    ) -> None:
        await add_paper(kit)
        script_research(kit, CITED)
        script_council(kit, ANSWER)
        data = base64.b64encode(b"UNIQUEWORDS of a file about cells").decode()
        content: Any = [
            {
                "type": "input_file",
                "filename": "notes.txt",
                "file_data": f"data:text/plain;base64,{data}",
            },
            {"type": "input_text", "text": "ASKEDWORD: how does a cell divide?"},
        ]
        made = await kit.openai.responses.create(
            model=experience, input=[{"role": "user", "content": content}], background=True
        )
        await InlineQueue.settle()
        for purpose in (Purpose.COUNCIL_TAKE, Purpose.DEEP_RESEARCH_PLAN):
            for body in kit.model.bodies(purpose.value):
                sent = json.dumps(body["messages"])
                assert sent.count("ASKEDWORD") == sent.count("UNIQUEWORDS") == 1

        await kit.openai.responses.create(
            model="eulen", input="Go on.", previous_response_id=made.id
        )
        assert _prompt(kit).count("UNIQUEWORDS") == 1
        assert "ASKEDWORD" in _prompt(kit)
        script_draft(kit, "Cells", "They divide.")
        await kit.openai.responses.create(
            model="eulen-writer", input="Write it up.", previous_response_id=made.id
        )
        written = json.dumps(kit.model.bodies(Purpose.AGENT_TASK.value)[-1]["messages"])
        assert written.count("UNIQUEWORDS") == 1 and "ASKEDWORD" in written


class TestWhatIsKeptAndCharged:
    @pytest.mark.parametrize("experience", ["eulen-writer", "eulen-quiz"])
    async def test_what_could_not_be_kept_is_not_charged(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch, experience: str
    ) -> None:
        real = service.extend

        async def broken(*args: Any, **kwargs: Any) -> Any:
            if kwargs["role"] is MessageRole.ASSISTANT:
                raise RuntimeError("the database went away")
            return await real(*args, **kwargs)

        script_draft(kit, "Cells", "They divide.")
        if experience == "eulen-quiz":
            kit.model.answers.clear()
            script_cards(kit, "quiz")
        monkeypatch.setattr(service, "extend", broken)
        answer = await kit.http.post(
            CHAT, headers=kit.headers, json=asking(experience, "one cell becomes two")
        )
        assert answer.status_code == 500
        assert await charged(kit) == []
        [row] = await _rows(kit)
        assert row.status == KitRequestStatus.FAILED

    async def test_a_kept_draft_names_its_charge(self, kit: Kit) -> None:
        script_draft(kit, "Cells", "They divide.")
        await kit.openai.chat.completions.create(**asking("eulen-writer"))
        [row], [paid] = await _rows(kit), await charged(kit)
        assert row.reservation_id == paid

    async def test_a_turn_and_its_request_are_tied_in_one_transaction(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A process that dies as it hands the turn over leaves a request that names it."""

        dying = asyncio.Event()

        async def died(*_args: Any, **_kwargs: Any) -> Any:
            dying.set()
            raise asyncio.CancelledError

        monkeypatch.setattr(runners, "_followed", died)
        caller = Caller(kit, CHAT, asking(), idempotency_key="once")
        await within(dying.wait())
        await caller.leave()
        await InlineQueue.settle()
        [row] = await _rows(kit)
        assert row.turn_request_id is not None


class TestLeavingAsItIsStored:
    """The connection's end is told to the work again at every step it takes. What is being stored
    is stored whole, and its request says what became of it."""

    @pytest.mark.parametrize("experience", list(LONG))
    @pytest.mark.parametrize("once", [None, "once"])
    async def test_while_long_work_opens(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch, experience: str, once: str | None
    ) -> None:
        await add_paper(kit)
        script_research(kit, CITED)
        script_council(kit, ANSWER)
        opening = self._slowly(monkeypatch, "ask")
        caller = Caller(kit, CHAT, asking(experience, stream=True), idempotency_key=once)
        await within(opening.wait())
        await asyncio.sleep(0.1)
        assert caller.sent[0]["status"] == 200
        await caller.leave()
        [row] = await _rows(kit)
        work = CouncilSession if experience == "eulen-council" else DeepResearchRun
        if once is None:
            assert row.status == KitRequestStatus.CANCELLED
            await InlineQueue.settle()
            async with kit.runtime.database.session() as session:
                assert [item.value for item in await session.scalars(select(work.status))] == [
                    "cancelled"
                ]
            assert await admitted(kit) == []
            return
        assert row.status == KitRequestStatus.RUNNING
        assert row.council_session_id or row.deep_research_run_id
        await InlineQueue.settle()
        again = await through_chat(kit, experience, QUESTION, extra_headers=ONCE)
        assert again.choices[0].message.content
        assert await count(kit, work) == len(await charged(kit)) == 1

    @pytest.mark.parametrize("experience", ["eulen-writer", "eulen-flashcards"])
    async def test_while_a_finished_draft_or_set_is_kept(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch, experience: str
    ) -> None:
        script_draft(kit, "Cells", "They divide.")
        if experience == "eulen-flashcards":
            script_cards(kit, "flashcards")
        keeping = self._slowly(monkeypatch, "open_kit_thread")
        caller = Caller(kit, CHAT, asking(experience, stream=True), idempotency_key="once")
        await within(keeping.wait())
        await caller.leave()
        [row] = await _rows(kit)
        assert (row.status, row.idempotency_key) == (KitRequestStatus.SUCCEEDED, "once")
        assert row.message_id is not None
        assert len(await charged(kit)) == 1
        await through_chat(kit, experience, QUESTION, extra_headers=ONCE)
        assert len(await charged(kit)) == 1

    @pytest.mark.parametrize("experience", ["eulen", *LONG])
    async def test_a_request_that_has_ended_gets_no_work(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch, experience: str
    ) -> None:
        real = kit_threads.open_kit_thread

        async def ended_first(*args: Any, **kwargs: Any) -> Any:
            [row] = await _rows(kit)
            await runners._finish(kit.runtime.database, row.id, KitRequestStatus.CANCELLED)
            return await real(*args, **kwargs)

        monkeypatch.setattr(kit_threads, "open_kit_thread", ended_first)
        answer = await kit.http.post(
            CHAT, headers=kit.headers, json=asking(experience, stream=True)
        )
        assert answer.status_code == 503, answer.text
        assert await admitted(kit) == await charged(kit) == []
        for stored in (Thread, Generation, CouncilSession, DeepResearchRun):
            assert await count(kit, stored) == 0

    async def test_an_answer_that_ended_as_it_was_stopped_is_an_answer(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        kit.model.gate = asyncio.Event()
        body = {"model": "eulen", "input": QUESTION, "background": True}
        begun = await kit.http.post(RESPONSES, headers=kit.headers, json=body)
        await _running(kit)
        real = runners._stop

        async def too_late(*args: Any) -> None:
            assert kit.model.gate is not None
            kit.model.gate.set()
            await InlineQueue.settle()
            await real(*args)

        monkeypatch.setattr(runners, "_stop", too_late)
        stopped = await kit.http.post(
            f"{RESPONSES}/{begun.json()['id']}/cancel", headers=kit.headers
        )
        assert stopped.json()["status"] == "completed", stopped.text
        [row] = await _rows(kit)
        assert row.status == KitRequestStatus.SUCCEEDED

    async def test_the_end_of_an_answer_is_recorded_though_its_caller_goes(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ending = asyncio.Event()
        real = requests.finished

        async def slow(*args: Any, **kwargs: Any) -> Any:
            ending.set()
            await asyncio.sleep(0.3)
            return await real(*args, **kwargs)

        monkeypatch.setattr(requests, "finished", slow)
        caller = Caller(kit, CHAT, asking(stream=True))
        await within(ending.wait())
        await caller.leave()
        [row] = await _rows(kit)
        assert row.status == KitRequestStatus.SUCCEEDED

    @staticmethod
    def _slowly(monkeypatch: pytest.MonkeyPatch, step: str) -> asyncio.Event:
        """Hold `step` of storing the work for long enough to leave during it."""
        there = asyncio.Event()
        real = getattr(kit_threads, step)

        async def slow(*args: Any, **kwargs: Any) -> Any:
            found = await real(*args, **kwargs)
            there.set()
            await asyncio.sleep(0.4)
            return found

        monkeypatch.setattr(kit_threads, step, slow)
        monkeypatch.setattr(runners, "KEEP_ALIVE_SECONDS", 0.02)
        return there


class TestBeginning:
    async def test_waiting_for_a_file_is_done_inside_the_stream(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A caller of long work hears that the connection is alive, and can leave before it has
        begun."""
        reading = asyncio.Event()

        async def wait(*_args: Any, **_kwargs: Any) -> None:
            reading.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(attachment_context, "wait_until_read", wait)
        monkeypatch.setattr(runners, "KEEP_ALIVE_SECONDS", 0.05)
        script_council(kit, ANSWER)
        caller = Caller(kit, CHAT, asking("eulen-council", stream=True))
        await within(reading.wait())
        await asyncio.sleep(0.5)
        assert caller.sent and caller.sent[0]["status"] == 200
        assert any(b": " in sent.get("body", b"") for sent in caller.sent[1:])
        await caller.leave()
        [row] = await _rows(kit)
        assert row.status == KitRequestStatus.CANCELLED
        assert await count(kit, CouncilSession) == 0

    async def test_a_caller_who_goes_while_it_begins_is_noticed(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        beginning = asyncio.Event()

        async def slow(*_args: Any, **_kwargs: Any) -> None:
            beginning.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(runners, "_require_worth", slow)
        caller = Caller(kit, CHAT, asking())
        await within(beginning.wait())
        await caller.leave()
        [row] = await _rows(kit)
        assert row.status == KitRequestStatus.CANCELLED
        assert await count(kit, Thread) == 0


class TestALongHistory:
    """It is stored with the request that is admitted, or not at all."""

    @pytest.mark.parametrize(
        ("history", "last"),
        [
            ([("a", 1)] * (kit_threads.MAX_HISTORY_MESSAGES + 2), 1),
            ([("b", 2_000_001)], 1),
            ([("c", 1_500_000)] * 3, 1),
        ],
        ids=["messages", "one message", "altogether"],
    )
    async def test_past_its_bounds_is_refused(
        self, kit: Kit, history: list[tuple[str, int]], last: int
    ) -> None:
        said = [
            {"role": "assistant" if place % 2 else "user", "content": letter * length}
            for place, (letter, length) in enumerate(history)
        ]
        answer = await kit.http.post(
            CHAT,
            headers=kit.headers,
            json={"model": "eulen", "messages": [*said, {"role": "user", "content": "x" * last}]},
        )
        assert answer.status_code == 413, answer.text
        assert answer.json()["error"]["code"] == "context_too_large"
        assert await count(kit, Message) == await count(kit, Thread) == 0

    async def test_before_a_question_that_does_not_fit_is_not_stored(self, kit: Kit) -> None:
        said = [
            {"role": "assistant" if place % 2 else "user", "content": "a"} for place in range(200)
        ]
        answer = await kit.http.post(
            CHAT,
            headers=kit.headers,
            json={
                "model": "eulen",
                "messages": [*said, {"role": "user", "content": "x " * 900_000}],
            },
        )
        assert answer.status_code == 413, answer.text
        assert await count(kit, Message) == await count(kit, Thread) == 0

    @pytest.mark.parametrize("experience", ["eulen", *LONG, "eulen-writer"])
    async def test_of_an_account_with_nothing_left_is_not_stored(
        self, kit: Kit, experience: str
    ) -> None:
        await windows.overdraw(kit.runtime.database, kit.runtime.metered.credits, kit.user_id)
        answer = await kit.http.post(
            CHAT,
            headers=kit.headers,
            json={
                "model": experience,
                "stream": True,
                "messages": [
                    {"role": "user", "content": "Hello"},
                    {"role": "assistant", "content": "Hello."},
                    {"role": "user", "content": QUESTION},
                ],
            },
        )
        assert answer.status_code == 429 or '"error"' in answer.text, answer.text
        assert await count(kit, Message) == await count(kit, Thread) == 0

    @pytest.mark.parametrize("experience", [*LONG, "eulen-writer"])
    async def test_that_the_work_cannot_read_is_refused_as_a_turns_question_is(
        self, kit: Kit, experience: str
    ) -> None:
        """Deep Research and Council read what was said whole, so what is over the budget of one
        answer is refused and never admitted to fail at its first call."""
        said = [{"role": "user", "content": "x " * 900_000}, {"role": "assistant", "content": "a"}]
        answer = await kit.http.post(
            CHAT,
            headers=kit.headers,
            json={
                "model": experience,
                "stream": True,
                "messages": [*said, asking()["messages"][0]],
            },
        )
        assert answer.status_code == 413, answer.text
        assert answer.json()["error"]["code"] == "context_too_large"
        assert await count(kit, Thread) == 0
        assert await charged(kit) == await admitted(kit) == []
        if experience in LONG:
            turn = await kit.http.post(
                CHAT, headers=kit.headers, json=asking(question="x " * 900_000)
            )
            assert answer.json()["error"]["message"] == turn.json()["error"]["message"]

    @pytest.mark.parametrize("experience", ["eulen", *LONG, "eulen-writer", "eulen-flashcards"])
    async def test_is_never_counted_on_the_event_loop(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch, experience: str
    ) -> None:
        counted: list[str] = []
        real = tokens._tokenizer()

        class Counting:
            def encode_batch_fast(self, texts: list[str], **options: Any) -> Any:
                if len(texts[0]) > 10_000:
                    counted.append(threading.current_thread().name)
                return real.encode_batch_fast(texts, **options)

        monkeypatch.setattr(tokens, "_tokenizer", Counting)
        script_council(kit, ANSWER)
        said = [
            {"role": "user", "content": "A cell divides. " * 3_000},
            {"role": "assistant", "content": "It does."},
        ]
        await kit.http.post(
            CHAT,
            headers=kit.headers,
            json={
                "model": experience,
                "stream": True,
                "messages": [*said, asking()["messages"][0]],
            },
        )
        await InlineQueue.settle()
        assert counted
        assert threading.main_thread().name not in counted

    async def test_is_kept_whole_and_in_order_however_many_statements_write_it(
        self, kit: Kit
    ) -> None:
        said = [
            {"role": "assistant" if n % 2 else "user", "content": f"said {n}"}
            for n in range(2 * kit_threads.WRITTEN_AT_ONCE + 2)
        ]
        body = {"model": "eulen", "input": [*said, {"role": "user", "content": QUESTION}]}
        answer = await kit.http.post(RESPONSES, headers=kit.headers, json=body)
        assert answer.status_code == 200, answer.text
        async with kit.runtime.database.session() as session:
            kept = (await session.scalars(select(Message).order_by(Message.sequence))).all()
        assert [row.content for row in kept] == [*(s["content"] for s in said), QUESTION, ANSWER]
        assert [row.parent_message_id for row in kept] == [None, *(row.id for row in kept[:-1])]


class TestTurningKnowsMeOff:
    async def test_closes_what_was_answered_while_it_was_on(
        self, kit_for: KitFor, api: httpx2.AsyncClient
    ) -> None:
        kit = await kit_for(knows_me=True)
        made = await kit.openai.responses.create(model="eulen", input=QUESTION, extra_headers=ONCE)
        await self._off(kit, api)

        with pytest.raises(openai.NotFoundError):
            await kit.openai.responses.retrieve(made.id)
        with pytest.raises(openai.BadRequestError, match="no response with this id"):
            await kit.openai.responses.create(
                model="eulen", input="And then?", previous_response_id=made.id
            )
        kit.model.words = ("Something ", "new.")
        again = await kit.openai.responses.create(model="eulen", input=QUESTION, extra_headers=ONCE)
        assert again.id != made.id
        assert again.output_text == "Something new."

    async def test_stops_what_is_being_answered(
        self, kit_for: KitFor, api: httpx2.AsyncClient
    ) -> None:
        kit = await kit_for(knows_me=True)
        kit.model.gate = asyncio.Event()
        await kit.openai.responses.create(model="eulen", input=QUESTION, background=True)
        await _running(kit)
        await self._off(kit, api)
        await InlineQueue.settle()
        assert await generations(kit) == [GenerationStatus.CANCELLED]

    async def test_stops_a_draft_while_it_is_written(
        self, kit_for: KitFor, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        kit = await kit_for(knows_me=True)
        monkeypatch.setattr(runners, "KEEP_ALIVE_SECONDS", 0.05)
        script_draft(kit, "Cells", "They divide.")
        there, _ = held_at(kit, Purpose.AGENT_TASK)
        asked = asyncio.create_task(kit.openai.chat.completions.create(**asking("eulen-writer")))
        await within(there.wait())
        await self._off(kit, api)
        with pytest.raises(openai.APIStatusError):
            await within(asked)
        assert await charged(kit) == []
        assert await count(kit, Message) == 0

    async def test_leaves_what_never_knew_its_owner(
        self, kit: Kit, api: httpx2.AsyncClient
    ) -> None:
        made = await kit.openai.responses.create(model="eulen", input=QUESTION)
        await self._off(kit, api)
        assert (await kit.openai.responses.retrieve(made.id)).output_text == ANSWER

    @staticmethod
    async def _off(kit: Kit, api: httpx2.AsyncClient) -> None:
        answer = await api.patch(
            f"/v1/kit/keys/{kit.key_id}", json={"knows_me": False}, headers=bearer(TOKEN)
        )
        assert answer.status_code == 200, answer.text


async def generations(kit: Kit) -> list[GenerationStatus]:
    async with kit.runtime.database.session() as session:
        return list(await session.scalars(select(Generation.status)))


class TestAnAnswerItsOwnerEnds:
    """Its caller is told that it was ended, and not that it reached its length."""

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("path", [CHAT, RESPONSES, "/kit/v1/messages"])
    @pytest.mark.parametrize("how", ["revoked", "forgotten"])
    async def test_says_so(
        self, kit_for: KitFor, api: httpx2.AsyncClient, how: str, path: str, stream: bool
    ) -> None:
        kit = await kit_for(knows_me=True)
        kit.model.gate = asyncio.Event()
        body = (
            {"model": "eulen", "input": QUESTION}
            if path == RESPONSES
            else asking() | ({"max_tokens": 500} if "messages" in path else {})
        )
        asked = [
            asyncio.create_task(
                kit.http.post(path, headers=kit.headers | ONCE, json=body | {"stream": stream})
            )
        ]
        await _running(kit)
        # A resend that follows it is told the same.
        asked.append(
            asyncio.create_task(
                kit.http.post(path, headers=kit.headers | ONCE, json=body | {"stream": stream})
            )
        )
        await asyncio.sleep(0.5)
        place = f"/v1/kit/keys/{kit.key_id}"
        if how == "revoked":
            done = await api.delete(place, headers=bearer(TOKEN))
        else:
            done = await api.patch(place, headers=bearer(TOKEN), json={"knows_me": False})
        assert done.status_code == 200, done.text
        said = "its owner has not ended it" if how == "revoked" else "could not finish this"
        for answer in [await within(each) for each in asked]:
            assert answer.status_code == (200 if stream else 401 if how == "revoked" else 503)
            assert said in answer.text, answer.text
            assert "Nothing was charged" not in answer.text
            for length in ('"length"', 'incomplete_details":{', 'max_tokens"', "message_stop"):
                assert length not in answer.text
        assert [row.status for row in await _rows(kit)] == [KitRequestStatus.CANCELLED]
        await InlineQueue.settle()
        assert len(await charged(kit)) == 1

    async def test_a_council_says_so_too(self, kit: Kit, api: httpx2.AsyncClient) -> None:
        script_council(kit, ANSWER)
        there, go_on = held_at(kit, Purpose.COUNCIL_REVIEW)
        asked = asyncio.create_task(
            kit.http.post(CHAT, headers=kit.headers, json=asking("eulen-council", stream=True))
        )
        await within(there.wait())
        await api.delete(f"/v1/kit/keys/{kit.key_id}", headers=bearer(TOKEN))
        go_on.set()
        answer = await within(asked)
        assert "kit_key_invalid" in answer.text
        assert '"length"' not in answer.text


class TestEndingAKey:
    async def _end(self, api: httpx2.AsyncClient, kit: Kit) -> None:
        answer = await api.delete(f"/v1/kit/keys/{kit.key_id}", headers=bearer(TOKEN))
        assert answer.status_code == 200, answer.text

    async def test_stops_the_turn_it_has_running(self, kit: Kit, api: httpx2.AsyncClient) -> None:
        kit.model.gate = asyncio.Event()
        await kit.openai.responses.create(model="eulen", input=QUESTION, background=True)
        await _running(kit)
        await self._end(api, kit)
        await InlineQueue.settle()
        assert await generations(kit) == [GenerationStatus.CANCELLED]
        assert len(await charged(kit)) == 1, "what was done is paid for"

    @pytest.mark.parametrize(
        ("experience", "step", "work"),
        [
            ("eulen-deep-research", Purpose.DEEP_RESEARCH_PLAN, DeepResearchRun),
            ("eulen-council", Purpose.COUNCIL_REVIEW, CouncilSession),
        ],
    )
    async def test_stops_its_long_work(
        self, kit: Kit, api: httpx2.AsyncClient, experience: str, step: Purpose, work: Any
    ) -> None:
        script_research(kit, CITED)
        script_council(kit, ANSWER)
        there, go_on = held_at(kit, step)
        await kit.openai.responses.create(model=experience, input=QUESTION, background=True)
        await within(there.wait())
        await self._end(api, kit)
        go_on.set()
        await InlineQueue.settle()
        async with kit.runtime.database.session() as session:
            assert [found.value for found in await session.scalars(select(work.status))] == [
                "cancelled"
            ]

    @pytest.mark.parametrize("experience", ["eulen", *LONG])
    @pytest.mark.parametrize("how", ["revoked", "expired", "paused"])
    async def test_work_that_has_not_begun_does_not(
        self,
        kit: Kit,
        experience: str,
        how: str,
        subscribe: Callable[..., Awaitable[Any]],
    ) -> None:
        """Between the request and the worker's claiming it, the key stops being good."""
        script_research(kit, CITED)
        script_council(kit, ANSWER)
        kit.worker.hold()
        answer = await kit.openai.responses.create(
            model=experience, input=QUESTION, background=True
        )
        now = datetime.now(UTC)
        if how == "paused":
            await subscribe(kit.user_id, Tier.IDLE)
        else:
            column = {"revoked": "revoked_at", "expired": "expires_at"}[how]
            async with kit.runtime.database.session() as session:
                await session.execute(
                    update(KitKey)
                    .where(KitKey.id == kit.key_id)
                    .values({column: now - timedelta(seconds=1)})
                )
        await kit.worker.release()
        await InlineQueue.settle()
        assert kit.model.streamed == []
        assert kit.model.bodies(Purpose.DEEP_RESEARCH_PLAN.value) == []
        assert kit.model.bodies(Purpose.COUNCIL_TAKE.value) == []
        assert await charged(kit) == []
        row = next(row for row in await _rows(kit) if f"resp_{row.id.hex}" == answer.id)
        async with kit.runtime.database.session() as session:
            await requests.settle(session, [await session.get_one(type(row), row.id)])
        [row] = await _rows(kit)
        assert row.status in (KitRequestStatus.FAILED, KitRequestStatus.CANCELLED)

    async def test_running_work_of_an_expired_key_may_finish(self, kit: Kit) -> None:
        kit.model.gate = asyncio.Event()
        await kit.openai.responses.create(model="eulen", input=QUESTION, background=True)
        await _running(kit)
        async with kit.runtime.database.session() as session:
            await session.execute(
                update(KitKey)
                .where(KitKey.id == kit.key_id)
                .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
        kit.model.gate.set()
        await InlineQueue.settle()
        assert await generations(kit) == [GenerationStatus.COMPLETE]
