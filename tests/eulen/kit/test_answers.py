"""Every experience, asked for by each protocol's own client and answered by the real application
(§16.7): in both languages, whole, failing before its first word, failing in the middle, stopped and
cut short.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any, Final

import anthropic
import openai
import pytest
from sqlalchemy import select

from eulen.accounts.ledger import Purpose
from eulen.chat.models import Generation, GenerationStatus
from eulen.kit.models import KitRequest, KitRequestStatus
from tests.eulen.agent.conftest import answer, tool_call
from tests.eulen.kit.conftest import Kit, add_paper

QUESTIONS: Final = {"en": "How does a cell divide?", "ar": "كيف تنقسم الخلية؟"}
LANGUAGES: Final = pytest.mark.parametrize("language", ["en", "ar"])
WORDS: Final = {
    "en": ("Mitosis is how ", "one cell becomes two."),
    "ar": ("الانقسام الخيطي هو ", "انقسام خلية إلى خليتين."),
}

CITED: Final = 'Mitosis "separates the chromosomes" [1].'


def script_research(kit: Kit, report: str) -> None:
    """One run's script. Its one search is used up, so each run needs its own."""
    kit.model.answers.clear()
    kit.model.say(
        Purpose.DEEP_RESEARCH_PLAN.value,
        answer(json.dumps({"angles": ["what mitosis separates", "how the nuclei form"]})),
    )
    kit.model.say(
        Purpose.DEEP_RESEARCH_ROUND.value,
        tool_call("mitosis chromosomes nuclei"),
        answer("Found a textbook passage on mitosis."),
    )
    kit.model.say(Purpose.DEEP_RESEARCH_SYNTHESIS.value, answer(report))


def script_council(kit: Kit, said: str) -> None:
    kit.model.say(Purpose.COUNCIL_TAKE.value, answer("One take."))
    kit.model.say(Purpose.COUNCIL_REVIEW.value, answer("A review."))
    kit.model.say(Purpose.COUNCIL_SYNTHESIS.value, answer(said))


def script_draft(kit: Kit, heading: str, text: str) -> None:
    blocks = [
        {"type": "heading", "level": 1, "text": heading},
        {"type": "paragraph", "runs": [{"text": text}]},
    ]
    kit.model.say(Purpose.AGENT_TASK.value, answer(json.dumps({"blocks": blocks})))


def script_cards(kit: Kit, kind: str) -> None:
    card: dict[str, Any] = {
        "kind": "flashcard" if kind == "flashcards" else "multiple_choice",
        "prompt": "What does a cell divide into?",
        "answer": "Two cells",
        "explanation": "It is in the notes.",
        "quote": "one cell becomes two",
    }
    if kind == "quiz":
        card["choices"] = ["Two cells", "Three cells", "Four cells"]
    kit.model.say(
        Purpose.AGENT_TASK.value, answer(json.dumps({"title": "Division", "cards": [card]}))
    )


async def request_of(kit: Kit) -> KitRequest:
    """The one request the key has made."""
    async with kit.runtime.database.session() as session:
        row = (await session.scalars(select(KitRequest))).one()
        session.expunge(row)
    return row


async def through_chat(kit: Kit, model: str, content: str, **extra: Any) -> Any:
    async with kit.openai.chat.completions.stream(
        model=model,
        messages=[{"role": "user", "content": content}],
        stream_options={"include_usage": True},
        **extra,
    ) as stream:
        async for _ in stream:
            pass
        try:
            return await stream.get_final_completion()
        except openai.LengthFinishReasonError as cut:
            return cut.completion  # how this client hands over an answer that was cut short


async def through_responses(kit: Kit, model: str, content: str, **extra: Any) -> Any:
    """The response its last event carries: the client's own `get_final_response` knows one that
    completed and no other ending."""
    async with kit.openai.responses.stream(model=model, input=content, **extra) as stream:
        ended = [event async for event in stream][-1]
    assert ended.type in ("response.completed", "response.incomplete", "response.failed")
    return ended.response


async def through_messages(kit: Kit, model: str, content: str, **extra: Any) -> Any:
    async with kit.anthropic.messages.stream(
        model=model,
        max_tokens=extra.pop("max_tokens", 4000),
        messages=[{"role": "user", "content": content}],
        **extra,
    ) as stream:
        async for _ in stream:
            pass
        return await stream.get_final_message()


async def texts(
    kit: Kit, model: str, content: str, script: Callable[[], None] = lambda: None
) -> list[str]:
    """The same question through all three surfaces, `script`ed anew for each."""
    script()
    chat = await through_chat(kit, model, content)
    assert chat.choices[0].finish_reason == "stop"
    assert chat.usage.completion_tokens > 0
    script()
    response = await through_responses(kit, model, content)
    assert response.status == "completed"
    script()
    message = await through_messages(kit, model, content)
    assert message.stop_reason == "end_turn"
    return [
        chat.choices[0].message.content,
        response.output_text,
        "".join(block.text for block in message.content if block.type == "text"),
    ]


class TestEveryExperience:
    @LANGUAGES
    async def test_eulen(self, kit: Kit, language: str) -> None:
        kit.model.words = WORDS[language]
        found = await texts(kit, "eulen", QUESTIONS[language])
        assert found == ["".join(WORDS[language])] * 3

    @LANGUAGES
    async def test_deep_research(self, kit: Kit, language: str) -> None:
        await add_paper(kit)
        chat, response, message = await texts(
            kit, "eulen-deep-research", QUESTIONS[language], lambda: script_research(kit, CITED)
        )
        assert chat == response == message
        assert chat.startswith(CITED)
        assert "[1] Introduction to Cell Biology\nhttps://doi.org/10.1000/cells" in chat

    async def test_research_says_what_it_is_doing_and_ties_its_sources(self, kit: Kit) -> None:
        await add_paper(kit)
        script_research(kit, CITED)
        response = await through_responses(kit, "eulen-deep-research", QUESTIONS["ar"])
        thought, said = response.output
        assert "كتابة التقرير" in thought.summary[0].text
        [noted] = said.content[0].annotations
        assert noted.url == "https://doi.org/10.1000/cells"
        assert said.content[0].text[noted.start_index : noted.end_index] == "[1]"
        script_research(kit, CITED)
        message = await through_messages(
            kit, "eulen-deep-research", QUESTIONS["en"], thinking={"type": "adaptive"}
        )
        assert "Writing the report" in message.content[0].thinking
        [cited] = [c for block in message.content[1:] for c in block.citations or ()]
        assert cited.cited_text == "separates the chromosomes"

    async def test_an_answer_that_looked_something_up_ties_its_sources(self, kit: Kit) -> None:
        """Held until its quotations are checked, then sent with each one tied to its source."""
        await add_paper(kit)
        kit.model.looks_up, kit.model.words = True, ('Mitosis "separates ', 'the chromosomes" [1].')
        question = "How does mitosis separate the chromosomes of a nucleus?"
        chat = await through_chat(kit, "eulen", question)
        said = chat.choices[0].message.content
        assert said.startswith(CITED) and said.count(CITED) == 1
        assert "https://doi.org/10.1000/cells" in said
        plain = await kit.openai.chat.completions.create(
            model="eulen", messages=[{"role": "user", "content": question}]
        )
        assert plain.choices[0].message.content == said
        [noted] = plain.choices[0].message.annotations or []
        assert noted.url_citation.title == "Introduction to Cell Biology"

    @LANGUAGES
    async def test_council(self, kit: Kit, language: str) -> None:
        said = "".join(WORDS[language])
        script_council(kit, said)
        assert await texts(kit, "eulen-council", QUESTIONS[language]) == [said] * 3

    @LANGUAGES
    async def test_writer(self, kit: Kit, language: str) -> None:
        heading, text = WORDS[language]
        script_draft(kit, heading.strip(), text)
        found = await texts(kit, "eulen-writer", QUESTIONS[language])
        assert found == [f"# {heading.strip()}\n\n{text}"] * 3

    @pytest.mark.parametrize("kind", ["flashcards", "quiz"])
    async def test_cards(self, kit: Kit, kind: str) -> None:
        script_cards(kit, kind)
        found = await texts(kit, f"eulen-{kind}", "Notes: one cell becomes two when it divides.")
        for said in found:
            made = json.loads(said)
            assert made["kind"] == kind
            [card] = made["cards"]
            assert card["answer"] == "Two cells"
            assert card["source"]["quote"] == "one cell becomes two"

    async def test_an_answer_that_is_not_streamed(self, kit: Kit) -> None:
        chat = await kit.openai.chat.completions.create(
            model="eulen", messages=[{"role": "user", "content": QUESTIONS["en"]}]
        )
        assert chat.choices[0].message.content == "".join(WORDS["en"])
        response = await kit.openai.responses.create(model="eulen", input=QUESTIONS["en"])
        assert response.output_text == "".join(WORDS["en"])
        message = await kit.anthropic.messages.create(
            model="eulen",
            max_tokens=100,
            messages=[{"role": "user", "content": QUESTIONS["en"]}],
        )
        assert [block.text for block in message.content if block.type == "text"] == [
            "".join(WORDS["en"])
        ]
        script_draft(kit, "Cells", "They divide.")
        chat = await kit.openai.chat.completions.create(
            model="eulen-writer", messages=[{"role": "user", "content": "Write about cells"}]
        )
        assert chat.choices[0].message.content == "# Cells\n\nThey divide."


LONG: Final = {
    "eulen-deep-research": Purpose.DEEP_RESEARCH_SYNTHESIS.value,
    "eulen-council": Purpose.COUNCIL_SYNTHESIS.value,
}
SHORT: Final = {
    "eulen-writer": Purpose.AGENT_TASK.value,
    "eulen-flashcards": Purpose.AGENT_TASK.value,
    "eulen-quiz": Purpose.AGENT_TASK.value,
}


class TestAFailure:
    @LANGUAGES
    @pytest.mark.parametrize("experience", ["eulen", *SHORT])
    async def test_before_anything_was_sent_is_an_http_error(
        self, kit: Kit, experience: str, language: str
    ) -> None:
        kit.model.refuses = True
        if experience in SHORT:
            kit.model.fail(SHORT[experience])
        question = QUESTIONS[language]
        for ask in (through_chat, through_responses):
            with pytest.raises(openai.APIStatusError) as refused:
                await ask(kit, experience, question)
            assert refused.value.status_code == 503
            assert refused.value.code == "unavailable"
            assert refused.value.request_id
        with pytest.raises(anthropic.APIStatusError) as failed:
            await through_messages(kit, experience, question)
        assert failed.value.status_code == 503
        assert failed.value.request_id

    @LANGUAGES
    @pytest.mark.parametrize("experience", list(LONG))
    async def test_of_a_long_one_after_its_first_step_is_an_event(
        self, kit: Kit, experience: str, language: str
    ) -> None:
        script_research(kit, "never")
        script_council(kit, "never")
        kit.model.fail(LONG[experience])
        question = QUESTIONS[language]
        with pytest.raises(openai.APIError) as chat:
            await through_chat(kit, experience, question)
        assert chat.value.code == "unavailable"
        response = await through_responses(kit, experience, question)
        assert response.status == "failed"
        with pytest.raises(anthropic.APIStatusError):
            await through_messages(kit, experience, question)

    @LANGUAGES
    async def test_in_the_middle_of_an_answer(self, kit: Kit, language: str) -> None:
        kit.model.words = WORDS[language]
        kit.model.breaks = True
        with pytest.raises(openai.APIError):
            await through_chat(kit, "eulen", QUESTIONS[language])
        response = await through_responses(kit, "eulen", QUESTIONS[language])
        assert response.status == "failed"
        assert response.error.message
        with pytest.raises(anthropic.APIStatusError):
            await through_messages(kit, "eulen", QUESTIONS[language])


class TestAnAnswerThatStopsEarly:
    @LANGUAGES
    async def test_cut_short_by_eulens_own_bound(self, kit: Kit, language: str) -> None:
        kit.model.words, kit.model.finish = WORDS[language], "length"
        chat = await through_chat(kit, "eulen", QUESTIONS[language])
        assert chat.choices[0].finish_reason == "length"
        assert chat.choices[0].message.content == "".join(WORDS[language])
        response = await through_responses(kit, "eulen", QUESTIONS[language])
        assert response.status == "incomplete"
        message = await through_messages(kit, "eulen", QUESTIONS[language])
        assert message.stop_reason == "max_tokens"

    async def test_cut_at_the_length_the_caller_asked_for(self, kit: Kit) -> None:
        kit.model.words = ("One cell ", "becomes two ", "and then four ", "and so on, for ever.")
        chat = await through_chat(kit, "eulen", QUESTIONS["en"], max_completion_tokens=3)
        assert chat.choices[0].finish_reason == "length"
        assert (
            chat.usage.completion_tokens - (chat.usage.completion_tokens_details.reasoning_tokens)
            <= 3
        )
        assert (await request_of(kit)).status == KitRequestStatus.SUCCEEDED
        message = await through_messages(kit, "eulen", QUESTIONS["en"], max_tokens=3)
        assert message.stop_reason == "max_tokens"

    @LANGUAGES
    async def test_stopped(self, kit: Kit, language: str) -> None:
        """Cancelled by its id from elsewhere while it streams."""
        kit.model.words, kit.model.gate = WORDS[language], asyncio.Event()
        asking = asyncio.create_task(through_responses(kit, "eulen", QUESTIONS[language]))
        row = await _running(kit)
        cancelled = await kit.openai.responses.cancel(f"resp_{row.id.hex}")
        assert cancelled.status == "cancelled"
        response = await asking
        assert response.status == "cancelled"
        assert response.output_text == "".join(WORDS[language])


async def _running(kit: Kit) -> KitRequest:
    """The request, once its turn has written something."""
    for _ in range(300):
        async with kit.runtime.database.session() as session:
            streaming = await session.scalar(
                select(Generation.id).where(Generation.status == GenerationStatus.STREAMING)
            )
            row = await session.scalar(select(KitRequest))
        if streaming is not None and row is not None and kit.model.held:
            await asyncio.sleep(0.5)  # the last words are on their way to the stream
            return row
        await asyncio.sleep(0.02)
    raise AssertionError("no turn began")
