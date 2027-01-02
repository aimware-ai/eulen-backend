"""Every stream the Kit writes, read by the protocols' own clients (§16.7).

The clients are the judges here: what a test asserts is what `openai` and `anthropic` made of the
stream, never the bytes alone, because a field the client needs and the stream lacks is exactly the
defect that reading the bytes would pass.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any, Final

import anthropic
import httpx2
import openai
import pytest

from eulen.kit import chat_completions, messages, responses
from eulen.kit.counting import Meter
from eulen.kit.envelopes import fault
from eulen.kit.events import (
    Answer,
    Ending,
    Event,
    Failed,
    Finished,
    Passage,
    Quiet,
    Source,
    Thought,
)

ID: Final = uuid.UUID("0190aaaa-0000-7000-8000-000000000001")
REFERENCE: Final = "ref-1"
PAPER: Final = Source(
    id="c1", title="Cell division", quote="one cell becomes two", url="https://doi.org/10.1/x"
)
NOTES: Final = Source(
    id="c2",
    title="notes.pdf",
    quote="انقسام الخلية",
    file_id="file-1",
    file=1,
    page=3,
)
BOOK: Final = Source(id="c3", title="A book", quote="a quotation")

ENGLISH: Final = ("Mitosis is how ", "one cell becomes two 🧬.")
ARABIC: Final = ("الانقسام الخيطي هو ", "انقسام الخلية إلى خليتين.")
TEXTS: Final = pytest.mark.parametrize("words", [ENGLISH, ARABIC], ids=["en", "ar"])


async def _each(events: Sequence[Event], meter: Meter) -> AsyncIterator[Event]:
    """`events` as `runners.Work.each` gives them: each counted as it goes by."""
    for event in events:
        meter.take(event)
        yield event


def _answering(stream: Callable[[], AsyncIterator[str]]) -> httpx2.AsyncClient:
    async def respond(_request: httpx2.Request) -> httpx2.Response:
        async def content() -> AsyncIterator[bytes]:
            async for frame in stream():
                yield frame.encode()

        return httpx2.Response(
            200, content=content(), headers={"content-type": "text/event-stream"}
        )

    return httpx2.AsyncClient(transport=httpx2.MockTransport(respond))


def _openai(stream: Callable[[], AsyncIterator[str]]) -> openai.AsyncOpenAI:
    return openai.AsyncOpenAI(
        api_key="k", base_url="http://kit/kit/v1", http_client=_answering(stream), max_retries=0
    )


def _anthropic(stream: Callable[[], AsyncIterator[str]]) -> anthropic.AsyncAnthropic:
    return anthropic.AsyncAnthropic(
        api_key="k", base_url="http://kit/kit", http_client=_answering(stream), max_retries=0
    )


def _chat(events: Sequence[Event]) -> Callable[[], AsyncIterator[str]]:
    meter = Meter(7)
    return lambda: chat_completions.stream(
        _each(events, meter),
        identifier="chatcmpl-1",
        created=1,
        model="eulen",
        meter=meter,
        include_usage=True,
        reference=REFERENCE,
    )


def _responses(events: Sequence[Event]) -> Callable[[], AsyncIterator[str]]:
    header = responses.Header(id=ID, created=1, model="eulen")
    meter = Meter(7)
    return lambda: responses.stream(_each(events, meter), header, meter=meter, clock=lambda: 2)


def _messages(events: Sequence[Event], *, show: bool = True) -> Callable[[], AsyncIterator[str]]:
    meter = Meter(7, thought=show)
    return lambda: messages.stream(
        _each(events, meter),
        identifier="msg_1",
        model="eulen",
        meter=meter,
        show_thought=show,
        documents={1: 0},
        reference=REFERENCE,
    )


def _answer(words: Sequence[str], ending: Ending = Ending.COMPLETE) -> list[Event]:
    return [
        Quiet(),
        Thought("First, "),
        Quiet(),
        Thought("the phases."),
        *(Passage(word) for word in words),
        Finished(ending),
    ]


CITED: Final[list[Event]] = [
    Thought("Looking."),
    Passage('It is how 🧬 "one cell becomes two" [1]', (PAPER,), 3),
    Passage(", «انقسام الخلية» [2, p. 3]", (NOTES,), 9),
    Passage(', and "a quotation" [3]', (BOOK,), 3),
    Passage(".\n\nSources"),
    Finished(),
]


class TestChatCompletions:
    async def _final(self, events: Sequence[Event]) -> Any:
        async with _openai(_chat(events)).chat.completions.stream(
            model="eulen",
            messages=[{"role": "user", "content": "?"}],
            stream_options={"include_usage": True},
        ) as stream:
            return await stream.get_final_completion()

    @TEXTS
    async def test_a_whole_answer(self, words: Sequence[str]) -> None:
        final = await self._final(_answer(words))

        assert final.choices[0].message.content == "".join(words)
        assert final.choices[0].finish_reason == "stop"
        assert final.choices[0].message.reasoning_content == "First, the phases."
        assert final.usage.prompt_tokens == 7
        assert final.usage.total_tokens == 7 + final.usage.completion_tokens
        assert final.usage.completion_tokens_details.reasoning_tokens > 0

    @pytest.mark.parametrize("ending", [Ending.CUT_SHORT, Ending.STOPPED])
    async def test_an_answer_that_did_not_finish_says_so(self, ending: Ending) -> None:
        # The client's own helper raises on `length` where it would parse; the raw stream says it.
        stream = await _openai(_chat(_answer(ENGLISH, ending))).chat.completions.create(
            model="eulen", messages=[{"role": "user", "content": "?"}], stream=True
        )
        reasons = [chunk.choices[0].finish_reason async for chunk in stream if chunk.choices]
        assert reasons[-1] == "length"
        assert set(reasons[:-1]) == {None}

    async def test_sources_are_annotations_at_their_markers(self) -> None:
        chunks = [
            chunk
            async for chunk in await _openai(_chat(CITED)).chat.completions.create(
                model="eulen", messages=[{"role": "user", "content": "?"}], stream=True
            )
        ]
        text = "".join(chunk.choices[0].delta.content or "" for chunk in chunks if chunk.choices)
        noted = [
            item["url_citation"]
            for chunk in chunks
            if chunk.choices
            for item in getattr(chunk.choices[0].delta, "annotations", None) or ()
        ]
        assert [item["url"] for item in noted] == [PAPER.url]
        assert text[noted[0]["start_index"] : noted[0]["end_index"]] == "[1]"

    @pytest.mark.parametrize("before", [[], [Thought("Hm.")], [Passage("Half an ")]])
    async def test_a_failure_raises_in_the_client(self, before: list[Event]) -> None:
        with pytest.raises(openai.APIError) as raised:
            await self._final([*before, Failed(fault("provider_unavailable"))])
        assert raised.value.code == "unavailable"
        assert "Nothing was charged" in raised.value.message


class TestResponses:
    async def _all(self, events: Sequence[Event]) -> tuple[list[Any], Any]:
        async with _openai(_responses(events)).responses.stream(model="eulen", input="?") as stream:
            seen = [event async for event in stream]
            final = (
                await stream.get_final_response() if seen[-1].type == "response.completed" else None
            )
            return seen, final

    @TEXTS
    async def test_a_whole_answer(self, words: Sequence[str]) -> None:
        seen, final = await self._all(_answer(words))

        assert [event.type for event in seen] == [
            "response.created",
            "response.in_progress",
            "response.output_item.added",
            "response.reasoning_summary_part.added",
            "response.reasoning_summary_text.delta",
            "response.reasoning_summary_text.delta",
            "response.reasoning_summary_text.done",
            "response.reasoning_summary_part.done",
            "response.output_item.done",
            "response.output_item.added",
            "response.content_part.added",
            "response.output_text.delta",
            "response.output_text.delta",
            "response.output_text.done",
            "response.content_part.done",
            "response.output_item.done",
            "response.completed",
        ]
        assert [event.sequence_number for event in seen] == list(range(len(seen)))
        assert final.output_text == "".join(words)
        assert final.output[0].summary[0].text == "First, the phases."
        assert final.status == "completed"
        assert final.usage.total_tokens == 7 + final.usage.output_tokens

    async def test_sources_are_annotations(self) -> None:
        _, final = await self._all(CITED)

        noted = final.output[-1].content[0].annotations
        assert [item.type for item in noted] == ["url_citation", "file_citation"]
        web, file = noted
        assert final.output_text[web.start_index : web.end_index] == "[1]"
        assert (file.file_id, file.filename) == ("file-1", "notes.pdf")
        assert final.output_text[file.index :].startswith("[2, p. 3]")

    @pytest.mark.parametrize(
        ("ending", "status", "reason"),
        [
            (Ending.CUT_SHORT, "incomplete", "max_output_tokens"),
            (Ending.STOPPED, "cancelled", None),
        ],
    )
    async def test_an_answer_that_did_not_finish_says_so(
        self, ending: Ending, status: str, reason: str | None
    ) -> None:
        seen, _ = await self._all(_answer(ENGLISH, ending))

        last = seen[-1]
        assert last.type == "response.incomplete"
        assert last.response.status == status
        assert last.response.output_text == "".join(ENGLISH)
        details = last.response.incomplete_details
        assert (details.reason if details else None) == reason

    @pytest.mark.parametrize("before", [[], [Thought("Hm.")], [Passage("Half an ")]])
    async def test_a_failure_ends_the_response(self, before: list[Event]) -> None:
        seen, _ = await self._all([*before, Failed(fault("provider_unavailable"))])

        last = seen[-1]
        assert last.type == "response.failed"
        assert last.response.status == "failed"
        assert last.response.error.code == "server_error"
        assert "Nothing was charged" in last.response.error.message

    def test_a_response_read_back_is_the_one_that_was_streamed(self) -> None:
        answer = Answer()
        for event in CITED:
            answer.take(event)
        meter = Meter(7)
        for event in CITED:
            meter.take(event)
        header = responses.Header(id=ID, created=1, model="eulen")

        read = responses.whole(header, answer, meter.usage, 2)

        assert openai.types.responses.Response.model_validate(read).output_text == answer.text
        assert read["output"][-1]["content"][0]["annotations"]


class TestMessages:
    async def _final(self, events: Sequence[Event], *, show: bool = True) -> Any:
        async with _anthropic(_messages(events, show=show)).messages.stream(
            model="eulen", max_tokens=100, messages=[{"role": "user", "content": "?"}]
        ) as stream:
            return await stream.get_final_message()

    @TEXTS
    async def test_a_whole_answer(self, words: Sequence[str]) -> None:
        final = await self._final(_answer(words))

        thinking, text = final.content
        assert thinking.thinking == "First, the phases."
        assert thinking.signature
        assert text.text == "".join(words)
        assert final.stop_reason == "end_turn"
        assert final.usage.input_tokens == 7
        assert final.usage.output_tokens > 0

    async def test_thinking_is_not_sent_to_a_caller_who_did_not_ask(self) -> None:
        final = await self._final(_answer(ENGLISH), show=False)

        assert [block.type for block in final.content] == ["text"]

    async def test_each_cited_passage_is_a_block_with_its_citation(self) -> None:
        final = await self._final(CITED)

        _, web, page, rest = final.content
        assert web.citations[0].type == "web_search_result_location"
        assert web.citations[0].url == PAPER.url
        assert page.citations[0].type == "page_location"
        assert (page.citations[0].document_index, page.citations[0].start_page_number) == (0, 3)
        assert not rest.citations
        assert rest.text == ', and "a quotation" [3].\n\nSources'

    @pytest.mark.parametrize("ending", [Ending.CUT_SHORT, Ending.STOPPED])
    async def test_an_answer_that_did_not_finish_says_so(self, ending: Ending) -> None:
        final = await self._final(_answer(ENGLISH, ending))
        assert final.stop_reason == "max_tokens"

    @pytest.mark.parametrize("before", [[], [Thought("Hm.")], [Passage("Half an ")]])
    async def test_a_failure_raises_in_the_client(self, before: list[Event]) -> None:
        with pytest.raises(anthropic.APIStatusError) as raised:
            await self._final([*before, Failed(fault("provider_unavailable"))])
        assert "Nothing was charged" in str(raised.value)

    def test_an_answer_not_streamed_has_the_same_blocks(self) -> None:
        answer = Answer()
        meter = Meter(7)
        for event in CITED:
            answer.take(event)
            meter.take(event)

        read = messages.whole(
            "msg_1", "eulen", answer, meter.usage, show_thought=True, documents={1: 0}
        )

        found = anthropic.types.Message.model_validate(read)
        assert [block.type for block in found.content] == ["thinking", "text", "text", "text"]
