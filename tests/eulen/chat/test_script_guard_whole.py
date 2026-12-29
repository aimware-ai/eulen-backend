"""The check on text a call returned whole: a take, a note, a report, a structured answer (§32.154).

No database. `Guard` is what Council, Deep Research, Writer, the cards, a task's result, the
weekly recap, the compaction summary and the work record put their text through; a title and a
follow-up question use `strays` alone. What is held here is what every one of them relies on:
which text counts as stray, what the rewriting call is sent and under which purpose, the bound on
how many are made for one answer, and that a rewrite which fails or no longer fits leaves the
text as it was written.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from eulen.accounts.ledger import Purpose
from eulen.accounts.reasoning import ReasoningLevels
from eulen.chat import script_guard
from eulen.chat.script_guard import Guard
from eulen.inference.client import Completion, InferenceRequest, ProviderError, Usage
from eulen.inference.wire import Message

LEVELS = ReasoningLevels(levels=("none", "low", "high", "max"), default="high", internal="low")

QUESTION = "ما الفرق بين الانقسام المتساوي والمنصف؟"
SLIP = "لا يوجد دليل على ذلك إطلاقًا،所以她 لا يمكنني تأكيده. الجملة التالية سليمة."
"""A text with one Chinese word in its first sentence, as the served model wrote it."""

REPAIRED = "لا يوجد دليل على ذلك إطلاقًا، لذلك لا يمكنني تأكيده. الجملة التالية سليمة."


class Provider:
    """Stands in for a surface's metered call: answers from `answers` in order and keeps the
    requests it was sent. An exception among the answers is raised instead."""

    def __init__(self, *answers: str | Exception) -> None:
        self.answers = list(answers)
        self.sent: list[InferenceRequest] = []

    async def __call__(self, request: InferenceRequest) -> Completion:
        self.sent.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Completion(
            message=Message.assistant(answer),
            usage=Usage(input_tokens=1, cached_input_tokens=0, output_tokens=1),
            finish_reason="stop",
            provider_request_id=None,
        )


def guard(
    provider: Provider,
    *,
    given: str = "",
    person: str = QUESTION,
    purpose: Purpose = Purpose.COUNCIL_TAKE,
) -> Guard:
    return Guard(given, purpose, provider, LEVELS, person=person)


class Card(BaseModel):
    prompt: str
    answer: str = Field(max_length=40)


class Cards(BaseModel):
    title: str
    cards: list[Card]
    count: int = 0


# ------------------------------------------------------------------------- what is stray ---


def test_a_run_the_call_was_given_is_not_stray_and_one_it_was_not_is() -> None:
    given = "The withering step (回潮) comes before the second fixing."

    assert not script_guard.strays("It calls this 回潮.", person="", given=given)
    assert script_guard.strays("It calls this 所以.", person="", given=given)
    assert not script_guard.strays("No Chinese at all.", person="", given=given)


def test_work_whose_person_wrote_chinese_is_not_checked() -> None:
    assert not script_guard.strays("答案是四十二。", person="用中文回答 6×7", given="")


def test_earlier_answers_count_only_for_a_call_that_summarises_them() -> None:
    """A title or a summary names what the conversation holds, its answers included; any other
    call's own earlier answers are not what it was given."""
    messages = (
        Message.system("Reply in the language the person writes in."),
        Message.user("How do I greet someone in Mandarin?"),
        Message.assistant("Say 你好."),
        Message.user("Give this conversation a short title."),
    )

    assert "你好" not in script_guard.shown(messages)
    assert "你好" in script_guard.shown(messages, answers=True)
    assert script_guard.asked(messages) == (
        "How do I greet someone in Mandarin?\nGive this conversation a short title."
    )


# --------------------------------------------------------------------------- a whole text ---


async def test_a_text_with_a_slip_is_written_again_and_the_rest_is_kept() -> None:
    provider = Provider("لذلك لا يمكنني تأكيده.")

    assert await guard(provider).text(SLIP) == REPAIRED
    assert not script_guard.HAN.search(REPAIRED)


async def test_the_rewriting_call_carries_the_purpose_of_the_call_it_repairs() -> None:
    """So it is recorded, priced and paid for as that call was: a Council take's as a take."""
    provider = Provider("لذلك لا يمكنني تأكيده.")

    await guard(provider, purpose=Purpose.COUNCIL_TAKE).text(SLIP)

    [request] = provider.sent
    system, user = request.messages
    assert request.purpose is Purpose.COUNCIL_TAKE
    assert request.effort == LEVELS.internal
    assert request.max_output_tokens == script_guard.REWRITE_OUTPUT_TOKENS
    assert system.content == script_guard.REWRITE_INSTRUCTION
    assert user.content == (
        f"[[QUESTION]]\n{QUESTION}\n[[END QUESTION]]\n"
        "[[TEXT BEFORE]]\nلا يوجد دليل على ذلك إطلاقًا،\n[[END TEXT BEFORE]]\n"
        "[[PASSAGE]]\n所以她 لا يمكنني تأكيده.\n[[END PASSAGE]]"
    )


async def test_a_term_quoted_from_a_source_passes_and_no_call_is_made() -> None:
    provider = Provider()
    text = "The paper calls the step 回潮, a rehumidification."

    assert await guard(provider, given="…the 回潮 step…").text(text) == text
    assert provider.sent == []


async def test_a_text_for_a_person_who_wrote_chinese_is_left_alone() -> None:
    provider = Provider()

    assert await guard(provider, person="请解释熵").text("熵是无序的度量。") == "熵是无序的度量。"
    assert provider.sent == []


async def test_work_on_material_that_is_itself_chinese_is_left_as_written() -> None:
    """A set of cards made from a Chinese lesson, a draft from a Chinese paper: nobody typed a
    request in Chinese, and the answer is in it because the material is."""
    lesson = (
        "第一课 你好。我叫王明、我是学生。今天我们学习问候语、早上好、晚上好、再见、谢谢、不客气。"
        "请跟老师一起读课文。"
    )
    provider = Provider()
    written = "这一课的第一个问候语是什么"

    assert await guard(provider, given=lesson, person="").text(written) == written
    assert provider.sent == []


async def test_a_rewriting_call_that_fails_leaves_the_text_as_written() -> None:
    """The work the text belongs to goes on: a Council is not failed for a repair."""
    provider = Provider(ProviderError("the provider is unavailable"))

    assert await guard(provider).text(SLIP) == SLIP
    assert len(provider.sent) == 1


async def test_chinese_the_call_keeps_is_there_on_purpose_and_stands() -> None:
    provider = Provider("所以她 لا يمكنني تأكيده.")

    assert await guard(provider).text(SLIP) == SLIP


async def test_a_text_wholly_in_chinese_is_sent_whole_with_the_question() -> None:
    """The recorded Deep Research note: nearly all of it Chinese. With nothing before it, the
    question is what tells the call which language to write."""
    provider = Provider("The study found a 12% rise.")

    assert await guard(provider, person="What did the study find?").text("研究发现增长了12%。") == (
        "The study found a 12% rise."
    )
    [request] = provider.sent
    assert "[[QUESTION]]\nWhat did the study find?\n" in request.messages[1].content
    assert "[[TEXT BEFORE]]\n\n[[END TEXT BEFORE]]" in request.messages[1].content


# -------------------------------------------------------------------- a structured answer ---


async def test_each_text_of_a_structured_answer_is_checked_and_the_rest_is_untouched() -> None:
    answer = Cards(
        title="Cell division",
        cards=[
            Card(prompt="What divides?", answer="The nucleus"),
            Card(prompt="What 是 mitosis?", answer="A division"),
        ],
        count=2,
    )
    provider = Provider("is mitosis?")

    repaired = await guard(provider, person="").value(answer)

    assert repaired == Cards(
        title="Cell division",
        cards=[
            Card(prompt="What divides?", answer="The nucleus"),
            Card(prompt="What is mitosis?", answer="A division"),
        ],
        count=2,
    )
    # The texts written before the field are what the call is given to carry on from.
    [request] = provider.sent
    assert "[[TEXT BEFORE]]\nCell division\nWhat divides?\nThe nucleus\nWhat \n[[END" in (
        request.messages[1].content
    )


async def test_a_structured_answer_with_nothing_stray_is_returned_as_it_is() -> None:
    answer = Cards(title="细胞", cards=[Card(prompt="What is 细胞?", answer="A cell")])
    provider = Provider()

    assert (
        await guard(provider, given="The word 细胞 means cell.", person="").value(answer) is answer
    )
    assert provider.sent == []


async def test_a_rewrite_the_schema_refuses_leaves_the_answer_as_it_was() -> None:
    answer = Cards(title="Cells", cards=[Card(prompt="What divides?", answer="The 所以 nucleus")])
    provider = Provider("x" * 41)

    assert await guard(provider, person="").value(answer) is answer


async def test_one_answer_gets_no_more_than_the_bounded_number_of_calls() -> None:
    """A set with a slip in every card gets its first few written again and keeps the rest: one
    answer is never worth as many calls as it has fields."""
    answer = Cards(
        title="Cells",
        cards=[Card(prompt=f"What 是 number {n}?", answer="A part") for n in range(10)],
    )
    provider = Provider(*(f"is number {n}?" for n in range(10)))

    repaired = await guard(provider, person="").value(answer)

    assert len(provider.sent) == script_guard.MAX_REWRITES
    prompts = [card.prompt for card in repaired.cards]
    assert prompts[: script_guard.MAX_REWRITES] == [
        f"What is number {n}?" for n in range(script_guard.MAX_REWRITES)
    ]
    assert all("是" in prompt for prompt in prompts[script_guard.MAX_REWRITES :])
