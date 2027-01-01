"""What surrounds an answer on the Eulen Kit's surface (§16.7): what chat programs send besides the
question, coming back to an answer by its id, resending, leaving, files, and the lists."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Awaitable, Callable
from typing import Any, Final

import openai
import pytest
from sqlalchemy import func, select

from eulen.accounts.ledger import Purpose
from eulen.accounts.subscriptions import Tier
from eulen.chat.attachments import Attachment
from eulen.chat.models import Generation, GenerationStatus, Message
from eulen.kit.models import KitRequest, KitRequestStatus
from tests.eulen.chat.conftest import InlineQueue
from tests.eulen.kit.conftest import Kit
from tests.eulen.kit.test_answers import (
    QUESTIONS,
    WORDS,
    _running,
    script_cards,
    script_council,
    script_draft,
    script_research,
    through_messages,
    through_responses,
)

ANSWER: Final = "".join(WORDS["en"])
QUESTION: Final = QUESTIONS["en"]
NOTES: Final = b"Notes: one cell becomes two when it divides."


async def _rows(kit: Kit) -> list[KitRequest]:
    async with kit.runtime.database.session() as session:
        rows = list(await session.scalars(select(KitRequest).order_by(KitRequest.created_at)))
        session.expunge_all()
    return rows


def _prompt(kit: Kit) -> str:
    """Everything the last streamed answer was asked with."""
    return json.dumps(kit.model.streamed[-1]["messages"], ensure_ascii=False)


class TestWhatChatProgramsSend:
    async def test_the_usual_chat_completions_fields_are_taken(self, kit: Kit) -> None:
        stream = await kit.openai.chat.completions.create(
            model="eulen",
            messages=[
                {"role": "system", "content": "You answer in one line."},
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hello. What are you studying?"},
                {"role": "user", "content": [{"type": "text", "text": QUESTION}]},
            ],
            stream=True,
            stream_options={"include_usage": True},
            temperature=0.7,
            top_p=0.9,
            presence_penalty=0,
            frequency_penalty=0,
            user="someone",
            metadata={"chat": "1"},
            store=False,
            tools=[],
            n=1,
            seed=7,
        )
        chunks = [chunk async for chunk in stream]
        said = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
        assert said == ANSWER
        assert chunks[-1].usage is not None and chunks[-1].usage.prompt_tokens > 0
        prompt = _prompt(kit)
        assert "You answer in one line." in prompt
        assert "What are you studying?" in prompt
        system = json.dumps(kit.model.streamed[-1]["messages"][0], ensure_ascii=False)
        assert "You answer in one line." not in system

    async def test_the_usual_messages_fields_are_taken(self, kit: Kit) -> None:
        message = await through_messages(
            kit,
            "eulen",
            QUESTION,
            system=[{"type": "text", "text": "Be kind.", "cache_control": {"type": "ephemeral"}}],
            extra_body={"temperature": 1.0, "top_p": 0.9, "top_k": 40},
            metadata={"user_id": "u"},
            tools=[],
        )
        assert [block.type for block in message.content] == ["text"]
        assert "Be kind." in _prompt(kit)

    async def test_the_usual_responses_fields_are_taken(self, kit: Kit) -> None:
        response = await through_responses(
            kit,
            "eulen",
            QUESTION,
            instructions="Be brief.",
            reasoning={"effort": "low", "summary": "auto"},
            temperature=1,
            metadata={"chat": "1"},
            include=["reasoning.encrypted_content"],
            parallel_tool_calls=True,
            tool_choice="auto",
            truncation="auto",
            user="u",
            store=True,
        )
        assert response.output_text == ANSWER
        assert response.metadata == {"chat": "1"}

    async def test_a_level_that_does_not_exist_is_refused_with_those_that_do(
        self, kit: Kit
    ) -> None:
        with pytest.raises(openai.BadRequestError) as refused:
            await kit.openai.chat.completions.create(
                model="eulen",
                messages=[{"role": "user", "content": QUESTION}],
                reasoning_effort="medium",
            )
        assert refused.value.param == "reasoning_effort"
        assert "low" in refused.value.message

    async def test_eulens_own_options_go_in_their_own_object(self, kit: Kit) -> None:
        listed = (await kit.http.get("/kit/v1/skills", headers=kit.headers)).json()["data"]
        skill = next(item for item in listed if "eulen-writer" in item["models"])
        script_cards(kit, "flashcards")
        made = await kit.openai.chat.completions.create(
            model="eulen-flashcards",
            messages=[{"role": "user", "content": NOTES.decode()}],
            extra_body={"eulen": {"count": 3, "skills": [skill["id"]]}},
        )
        assert json.loads(made.choices[0].message.content or "")["cards"]
        with pytest.raises(openai.BadRequestError) as unknown:
            await kit.openai.chat.completions.create(
                model="eulen",
                messages=[{"role": "user", "content": QUESTION}],
                extra_body={"eulen": {"skills": ["no-such-skill"]}},
            )
        assert "no-such-skill" in unknown.value.message


class TestComingBack:
    async def test_a_background_response_is_read_by_its_id(self, kit: Kit) -> None:
        script_council(kit, ANSWER)
        started = await kit.openai.responses.create(
            model="eulen-council", input=QUESTION, background=True
        )
        assert started.status == "queued"
        await InlineQueue.settle()
        read = await kit.openai.responses.retrieve(started.id)
        assert (read.status, read.output_text) == ("completed", ANSWER)
        assert read.background is True
        assert read.usage is not None and read.usage.input_tokens > 0

    async def test_a_background_response_goes_on_when_its_reader_leaves(self, kit: Kit) -> None:
        kit.model.gate = asyncio.Event()
        started = await kit.openai.responses.create(model="eulen", input=QUESTION, background=True)
        await _running(kit)
        reading = await kit.openai.responses.retrieve(started.id)
        assert reading.status == "in_progress"
        kit.model.gate.set()
        await InlineQueue.settle()
        assert (await kit.openai.responses.retrieve(started.id)).output_text == ANSWER

    async def test_a_background_response_can_be_stopped(self, kit: Kit) -> None:
        kit.model.gate = asyncio.Event()
        started = await kit.openai.responses.create(model="eulen", input=QUESTION, background=True)
        await _running(kit)
        assert (await kit.openai.responses.cancel(started.id)).status == "cancelled"
        await InlineQueue.settle()
        assert (await kit.openai.responses.retrieve(started.id)).status == "cancelled"

    @pytest.mark.parametrize(
        ("experience", "step"),
        [
            ("eulen-deep-research", Purpose.DEEP_RESEARCH_PLAN),
            ("eulen-council", Purpose.COUNCIL_REVIEW),
        ],
    )
    async def test_a_long_one_can_be_stopped_while_it_works(
        self, kit: Kit, experience: str, step: Purpose
    ) -> None:
        script_research(kit, ANSWER)
        script_council(kit, ANSWER)
        working, go_on = asyncio.Event(), asyncio.Event()

        async def hold() -> None:
            working.set()
            await go_on.wait()

        kit.model.before(step.value, hold)
        started = await kit.openai.responses.create(
            model=experience, input=QUESTION, background=True
        )
        async with asyncio.timeout(20):
            await working.wait()
        assert (await kit.openai.responses.cancel(started.id)).status == "cancelled"
        go_on.set()
        await InlineQueue.settle()
        read = await kit.openai.responses.retrieve(started.id)
        assert (read.status, read.output_text) == ("cancelled", "")

    async def test_a_failed_one_says_why(self, kit: Kit) -> None:
        kit.model.refuses = True
        started = await kit.openai.responses.create(model="eulen", input=QUESTION, background=True)
        await InlineQueue.settle()
        read = await kit.openai.responses.retrieve(started.id)
        assert read.status == "failed"
        assert read.error is not None and read.error.message

    async def test_the_next_question_continues_from_an_answer(self, kit: Kit) -> None:
        first = await kit.openai.responses.create(model="eulen", input=QUESTION)
        second = await kit.openai.responses.create(
            model="eulen", input="And then?", previous_response_id=first.id
        )
        assert second.previous_response_id == first.id
        assert QUESTION in _prompt(kit) and ANSWER in _prompt(kit)
        script_draft(kit, "Cells", "They divide.")
        third = await kit.openai.responses.create(
            model="eulen-writer", input="Write it up.", previous_response_id=second.id
        )
        assert third.output_text == "# Cells\n\nThey divide."
        again = await kit.openai.responses.retrieve(third.id)
        assert again.output_text == third.output_text

    async def test_another_keys_response_is_not_there(
        self, kit: Kit, kit_for: Callable[..., Awaitable[Kit]]
    ) -> None:
        first = await kit.openai.responses.create(model="eulen", input=QUESTION)
        other = await kit_for(token="someone-else")
        with pytest.raises(openai.NotFoundError):
            await other.openai.responses.retrieve(first.id)
        with pytest.raises(openai.NotFoundError):
            await other.openai.responses.cancel(first.id)
        with pytest.raises(openai.BadRequestError):
            await other.openai.responses.create(
                model="eulen", input="And?", previous_response_id=first.id
            )


class TestResending:
    async def test_the_same_key_gives_the_same_answer_once(self, kit: Kit) -> None:
        asked: dict[str, Any] = {
            "model": "eulen",
            "messages": [{"role": "user", "content": QUESTION}],
        }
        headers = {"Idempotency-Key": "once"}
        first = await kit.openai.chat.completions.create(**asked, extra_headers=headers)
        again = await kit.openai.chat.completions.create(**asked, extra_headers=headers)
        assert again.id == first.id
        assert again.choices[0].message.content == first.choices[0].message.content == ANSWER
        assert len(kit.model.streamed) == 1

    async def test_while_the_first_is_still_being_answered(self, kit: Kit) -> None:
        kit.model.gate = asyncio.Event()
        headers = {"Idempotency-Key": "twice"}

        async def ask() -> Any:
            return await kit.openai.responses.create(
                model="eulen", input=QUESTION, extra_headers=headers
            )

        first = asyncio.create_task(ask())
        await _running(kit)
        second = asyncio.create_task(ask())
        await asyncio.sleep(0.3)
        kit.model.gate.set()
        assert (await first).output_text == (await second).output_text == ANSWER
        assert len(await _rows(kit)) == 1

    async def test_a_key_used_for_something_else_is_refused(self, kit: Kit) -> None:
        headers = {"Idempotency-Key": "mixed"}
        await kit.openai.responses.create(model="eulen", input=QUESTION, extra_headers=headers)
        with pytest.raises(openai.ConflictError):
            await kit.openai.responses.create(
                model="eulen-writer", input=QUESTION, extra_headers=headers
            )
        [row] = await _rows(kit)
        assert row.status == KitRequestStatus.SUCCEEDED


class TestLeaving:
    """The connection closes while Eulen is still writing, as a program that gave up closes it."""

    @pytest.mark.parametrize("stream", [True, False])
    async def test_stops_the_answer(self, kit: Kit, stream: bool) -> None:
        kit.model.gate = asyncio.Event()
        body = json.dumps(
            {
                "model": "eulen",
                "stream": stream,
                "messages": [{"role": "user", "content": QUESTION}],
            }
        ).encode()
        left = asyncio.Event()
        received = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive() -> dict[str, Any]:
            if received:
                return received.pop()
            await left.wait()
            return {"type": "http.disconnect"}

        async def send(_message: Any) -> None:
            if left.is_set():
                raise OSError("the client has gone")

        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/kit/v1/chat/completions",
            "raw_path": b"/kit/v1/chat/completions",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"authorization", f"Bearer {kit.secret}".encode()),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
            "client": ("testclient", 1),
            "server": ("kit", 80),
        }
        served = asyncio.create_task(kit.app(scope, receive, send))
        await _running(kit)
        left.set()
        await asyncio.wait({served}, timeout=20)
        assert served.done()
        await InlineQueue.settle()
        [row] = await _rows(kit)
        assert row.status == KitRequestStatus.CANCELLED
        async with kit.runtime.database.session() as session:
            statuses = set(await session.scalars(select(Generation.status)))
        assert statuses == {GenerationStatus.CANCELLED}


class TestFiles:
    async def test_a_file_is_uploaded_and_asked_about(self, kit: Kit) -> None:
        uploaded = await kit.openai.files.create(
            file=("notes.txt", NOTES, "text/plain"), purpose="user_data"
        )
        assert (uploaded.filename, uploaded.bytes) == ("notes.txt", len(NOTES))
        response = await kit.openai.responses.create(
            model="eulen",
            input=[
                {
                    "role": "user",
                    "content": [
                        {"type": "input_file", "file_id": uploaded.id},
                        {"type": "input_text", "text": QUESTION},
                    ],
                }
            ],
        )
        assert response.output_text == ANSWER
        assert "one cell becomes two when it divides" in _prompt(kit)
        assert (await kit.openai.files.retrieve(uploaded.id)).status == "processed"
        async with kit.runtime.database.session() as session:
            row = (await session.scalars(select(Attachment))).one()
        assert row.from_kit is True

    async def test_the_other_protocols_file_and_document(self, kit: Kit) -> None:
        uploaded = await kit.http.post(
            "/kit/v1/files",
            headers={"x-api-key": kit.secret, "anthropic-version": "2023-06-01"},
            files={"file": ("notes.txt", NOTES, "text/plain")},
        )
        assert uploaded.json()["type"] == "file"
        assert uploaded.json()["size_bytes"] == len(NOTES)
        script_cards(kit, "quiz")
        source = {
            "type": "base64",
            "media_type": "text/plain",
            "data": base64.b64encode(NOTES).decode(),
        }
        content: Any = [
            {"type": "document", "source": source},
            {"type": "text", "text": "Ten questions."},
        ]
        message = await kit.anthropic.messages.create(
            model="eulen-quiz", max_tokens=1000, messages=[{"role": "user", "content": content}]
        )
        block = message.content[0]
        assert block.type == "text"
        [card] = json.loads(block.text)["cards"]
        assert card["source"]["quote"] == "one cell becomes two"
        async with kit.runtime.database.session() as session:
            assert await session.scalar(select(func.count()).select_from(Attachment)) == 1

    async def test_council_reads_the_files_it_was_sent(self, kit: Kit) -> None:
        script_council(kit, ANSWER)
        data = "data:text/plain;base64," + base64.b64encode(NOTES).decode()
        content: Any = [
            {"type": "file", "file": {"filename": "notes.txt", "file_data": data}},
            {"type": "text", "text": QUESTION},
        ]
        chunks = await kit.openai.chat.completions.create(
            model="eulen-council", messages=[{"role": "user", "content": content}], stream=True
        )
        assert [chunk async for chunk in chunks]
        takes = json.dumps(kit.model.bodies("council_take"), ensure_ascii=False)
        assert "one cell becomes two when it divides" in takes
        assert "[attachment: notes.txt]" in takes

    async def test_a_file_that_cannot_be_read_is_named(self, kit: Kit) -> None:
        uploaded = await kit.openai.files.create(
            file=("scan.txt", b"UNREADABLE", "text/plain"), purpose="user_data"
        )
        with pytest.raises(openai.BadRequestError) as refused:
            await kit.openai.chat.completions.create(
                model="eulen-writer",
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "file", "file": {"file_id": uploaded.id}},
                            {"type": "text", "text": "Write it up."},
                        ],
                    }
                ],
            )
        assert "scan.txt" in refused.value.message

    async def test_another_accounts_file_is_not_there(
        self, kit: Kit, kit_for: Callable[..., Awaitable[Kit]]
    ) -> None:
        uploaded = await kit.openai.files.create(
            file=("notes.txt", NOTES, "text/plain"), purpose="user_data"
        )
        other = await kit_for(token="someone-else")
        with pytest.raises(openai.NotFoundError):
            await other.openai.files.retrieve(uploaded.id)
        with pytest.raises(openai.BadRequestError):
            await other.openai.responses.create(
                model="eulen",
                input=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_file", "file_id": uploaded.id},
                            {"type": "input_text", "text": QUESTION},
                        ],
                    }
                ],
            )

    async def test_the_upload_has_room_for_the_largest_document(self, kit: Kit) -> None:
        """Past the default body bound, and held to its own."""
        large = await kit.http.post(
            "/kit/v1/files", headers=kit.headers, files={"file": ("a.txt", b"a" * 20_000_000)}
        )
        assert large.status_code == 200, large.text
        over = await kit.http.post(
            "/kit/v1/files", headers=kit.headers, files={"file": ("a.txt", b"a" * 27_000_000)}
        )
        assert over.status_code == 413


class TestLists:
    async def test_the_models_are_what_the_plan_includes(
        self, kit: Kit, kit_for: Callable[..., Awaitable[Kit]]
    ) -> None:
        names = [model.id async for model in kit.openai.models.list()]
        assert names == [
            "eulen",
            "eulen-deep-research",
            "eulen-council",
            "eulen-writer",
            "eulen-flashcards",
            "eulen-quiz",
        ]
        assert [model.id async for model in kit.anthropic.models.list()] == names
        assert (await kit.anthropic.models.retrieve("eulen")).display_name == "Eulen"
        plus = await kit_for(Tier.PLUS, token="plus-owner")
        included = [model.id async for model in plus.openai.models.list()]
        assert "eulen" in included and "eulen-council" not in included
        with pytest.raises(openai.PermissionDeniedError):
            await plus.openai.models.retrieve("eulen-council")

    async def test_the_skills_are_listed_in_either_language(self, kit: Kit) -> None:
        english = (await kit.http.get("/kit/v1/skills", headers=kit.headers)).json()["data"]
        arabic = (
            await kit.http.get("/kit/v1/skills", headers=kit.headers | {"accept-language": "ar-JO"})
        ).json()["data"]
        assert [skill["id"] for skill in english] == [skill["id"] for skill in arabic]
        assert english[0]["name"] != arabic[0]["name"]

    async def test_tokens_are_counted_without_asking(self, kit: Kit) -> None:
        counted = await kit.anthropic.messages.count_tokens(
            model="eulen-deep-research", messages=[{"role": "user", "content": QUESTION}]
        )
        assert counted.input_tokens > 0
        assert await _rows(kit) == []


async def test_what_was_asked_is_recorded_without_a_word_of_it(kit: Kit) -> None:
    await kit.openai.responses.create(model="eulen", input=QUESTION)
    [row] = await _rows(kit)
    assert (row.experience, row.status) == ("eulen", KitRequestStatus.SUCCEEDED)
    assert row.reference and row.finished_at is not None
    async with kit.runtime.database.session() as session:
        kept = list(await session.scalars(select(Message.content)))
    assert sorted(kept) == sorted([QUESTION, ANSWER])
    assert QUESTION not in repr(vars(row))
