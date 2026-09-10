"""§32.45's Arabic-calibrated answer relevancy.

**The scoring itself is `ragas`'s and is not re-tested here** — what is asserted is the two
things this module changes about the inputs `ragas` is given, because each of them was a
measured defect and each would be silent if it regressed: a prompt that stopped demanding
the answer's own language, or a normalisation that started inventing subject matter, would
both keep producing plausible numbers.
"""

from __future__ import annotations

from typing import Any

import pytest
from ragas.metrics.collections.answer_relevancy.util import AnswerRelevancePrompt

from eulen.knowledge.evaluation import relevancy


class _Llm:
    """A judge that returns whatever it is told to, recording what it was asked."""

    def __init__(self, question: str = "سؤال", *, fails: bool = False) -> None:
        self.question = question
        self.fails = fails
        self.prompts: list[str] = []

    async def agenerate(self, prompt: str, model: Any) -> Any:
        self.prompts.append(prompt)
        if self.fails:
            raise RuntimeError("the judge is unreachable")
        return model(question=self.question)


def _metric(llm: _Llm) -> relevancy.CalibratedAnswerRelevancy:
    metric = relevancy.CalibratedAnswerRelevancy.__new__(relevancy.CalibratedAnswerRelevancy)
    metric.llm = llm  # type: ignore[assignment]
    metric.prompt = relevancy.ArabicAwareRelevancePrompt()
    return metric


class TestPrompt:
    def test_the_generation_instruction_demands_the_answers_own_language(self) -> None:
        """Stock `ragas` instructs and exemplifies only in English, so an Arabic answer
        produced an English question that was then compared cross-lingually."""
        assert "SAME LANGUAGE" in relevancy.RELEVANCY_INSTRUCTION
        assert "Arabic" in relevancy.RELEVANCY_INSTRUCTION

    def test_the_generation_instruction_forbids_a_generic_question(self) -> None:
        """The largest measured cause: "what is the objective of the mentioned study?"
        carries none of the subject, so cosine collapsed however relevant the answer was."""
        assert "SPECIFIC" in relevancy.RELEVANCY_INSTRUCTION
        assert "What is this study about?" in relevancy.RELEVANCY_INSTRUCTION

    def test_the_generation_instruction_forbids_source_framing(self) -> None:
        """Questions arrived wrapped in "according to the study" and once a stray `[1]`,
        diluting the embedding with boilerplate the user's question never had."""
        assert "according to the study" in relevancy.RELEVANCY_INSTRUCTION
        assert "[1]" in relevancy.RELEVANCY_INSTRUCTION

    def test_it_replaces_the_stock_instruction_rather_than_appending_to_it(self) -> None:
        assert relevancy.ArabicAwareRelevancePrompt.instruction != AnswerRelevancePrompt.instruction
        assert relevancy.ArabicAwareRelevancePrompt().examples == AnswerRelevancePrompt().examples

    def test_the_metric_uses_the_calibrated_prompt(self) -> None:
        assert isinstance(_metric(_Llm()).prompt, relevancy.ArabicAwareRelevancePrompt)


class TestNormalise:
    async def test_the_query_is_restated_as_a_question(self) -> None:
        llm = _Llm(question="ما هو أثر التعلم النشط على التحصيل؟")

        assert await _metric(llm).normalise("أثر التعلم النشط على التحصيل") == (
            "ما هو أثر التعلم النشط على التحصيل؟"
        )

    async def test_it_sees_the_query_and_never_the_answer(self) -> None:
        """**The property that keeps this from being circular.** If the rewrite could see
        the answer it could smuggle the answer's own words into the text the answer is
        scored against, and the metric would be grading itself."""
        llm = _Llm()

        await _metric(llm).normalise("عنوان الدراسة")

        assert len(llm.prompts) == 1
        assert "عنوان الدراسة" in llm.prompts[0]

    async def test_the_instruction_forbids_changing_the_subject_matter(self) -> None:
        """Only the *form* may change. A rewrite that enriched the query would score the
        answer against something the student never asked."""
        assert "Do not add or remove subject matter" in relevancy.NORMALISE_INSTRUCTION
        assert "already a question, return it unchanged" in relevancy.NORMALISE_INSTRUCTION

    async def test_a_failed_rewrite_falls_back_to_the_query(self) -> None:
        """Degrades to exactly what `ragas` ships rather than costing a judgment: the
        rewrite is an optimisation, not a requirement."""
        llm = _Llm(fails=True)

        assert await _metric(llm).normalise("عنوان الدراسة") == "عنوان الدراسة"

    async def test_an_empty_rewrite_falls_back_to_the_query(self) -> None:
        llm = _Llm(question="   ")

        assert await _metric(llm).normalise("عنوان الدراسة") == "عنوان الدراسة"

    async def test_an_empty_user_input_is_refused(self) -> None:
        with pytest.raises(ValueError, match="user_input"):
            await _metric(_Llm()).ascore("", "إجابة")
