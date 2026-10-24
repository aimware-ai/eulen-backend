"""§32.45's answer relevancy: a graded judgment of how completely an answer answers.

What is asserted is what each part of the grade does, because each would be silent if it
regressed: a grade asked against the bare title rather than its question, a value moved off the
brief's anchors, or a normalisation that started inventing subject matter would all keep
producing plausible numbers.
"""

from __future__ import annotations

from typing import Any

import pytest

from eulen.knowledge.evaluation import relevancy


class _Llm:
    """A judge that answers from a script, recording what it was asked."""

    def __init__(
        self,
        question: str = "سؤال",
        grades: tuple[relevancy.Grade, ...] = ("complete",),
        *,
        fails: bool = False,
    ) -> None:
        self.question = question
        self.grades = list(grades)
        self.fails = fails
        self.prompts: list[str] = []

    async def agenerate(self, prompt: str, model: Any) -> Any:
        self.prompts.append(prompt)
        if model is relevancy.Coverage:
            grade = self.grades.pop(0) if len(self.grades) > 1 else self.grades[0]
            return model(coverage=grade)
        if self.fails:
            raise RuntimeError("the judge is unreachable")
        return model(question=self.question)


def _metric(llm: _Llm) -> relevancy.CalibratedAnswerRelevancy:
    metric = relevancy.CalibratedAnswerRelevancy.__new__(relevancy.CalibratedAnswerRelevancy)
    metric.llm = llm  # type: ignore[assignment]
    return metric


class TestGrade:
    async def test_the_score_is_the_mean_of_its_grades_values(self) -> None:
        llm = _Llm(grades=("complete", "partial", "slight"))

        result = await _metric(llm).ascore("عنوان الدراسة", "إجابة")

        values = relevancy.COVERAGE_GRADES
        assert result.value == pytest.approx(
            (values["complete"] + values["partial"] + values["slight"]) / 3
        )

    async def test_every_answer_is_graded_the_same_number_of_times(self) -> None:
        """One verdict let a single sampling decide the score — how `ragas`'s noncommittal gate
        swung ar-089 between 0.929 and 0.0 (2026-10-22)."""
        llm = _Llm()

        await _metric(llm).ascore("عنوان الدراسة", "إجابة")

        graded = [prompt for prompt in llm.prompts if "how completely" in prompt]
        assert len(graded) == relevancy.GRADES_PER_ANSWER == 3

    async def test_the_answer_is_graded_against_the_question_the_title_stands_for(self) -> None:
        """A title is not a question; graded against it, every answer looks partial."""
        llm = _Llm(question="ما أثر التعلم النشط على التحصيل؟")

        await _metric(llm).ascore("أثر التعلم النشط", "إجابة عن الأثر")

        graded = [prompt for prompt in llm.prompts if "how completely" in prompt]
        assert all("Question: ما أثر التعلم النشط على التحصيل؟" in prompt for prompt in graded)
        assert all("Answer: إجابة عن الأثر" in prompt for prompt in graded)

    def test_the_ends_keep_the_brief_s_anchors_and_the_middle_keeps_its_order(self) -> None:
        """The fit moved only the middle three, and could not reorder them: a `slight` answer
        must never outscore a `partial` one."""
        values = relevancy.COVERAGE_GRADES
        assert values["complete"] == 1.0
        assert values["none"] == 0.0
        assert values["none"] < values["slight"] <= values["partial"] <= values["mostly"] < 1.0

    def test_the_values_are_the_ones_the_pre_registered_fit_produced(self) -> None:
        """Pinned so a change to the instrument is a deliberate one that re-validates it
        (`eval/gold/v2/validation/relevancy/fitted_grades/fit.json`)."""
        assert relevancy.COVERAGE_GRADES == {
            "complete": 1.0,
            "mostly": 0.8,
            "partial": 0.65,
            "slight": 0.5,
            "none": 0.0,
        }

    def test_the_grade_leaves_truth_and_support_to_faithfulness(self) -> None:
        """Counting an unsupported claim here as well would score one defect twice."""
        assert "not whether the answer is true" in relevancy.COVERAGE_INSTRUCTION

    def test_a_decline_is_the_lowest_grade(self) -> None:
        """The brief: "an answer that declines … is **low relevancy**, because it does not
        address the question"."""
        none = next(
            line for line in relevancy.COVERAGE_INSTRUCTION.splitlines() if line.startswith("none")
        )
        assert "declines" in none

    async def test_an_empty_answer_is_refused(self) -> None:
        with pytest.raises(ValueError, match="response"):
            await _metric(_Llm()).ascore("عنوان الدراسة", "")

    async def test_an_empty_user_input_is_refused(self) -> None:
        with pytest.raises(ValueError, match="user_input"):
            await _metric(_Llm()).ascore("", "إجابة")

    def test_the_judge_is_validated_as_ragas_validates_its_own_metrics(self) -> None:
        """`BaseMetric` refuses a judge `instructor` cannot drive, so this metric fails where
        the other three do rather than at its first call."""
        with pytest.raises(ValueError, match="InstructorLLM"):
            relevancy.CalibratedAnswerRelevancy(llm=object())  # type: ignore[arg-type]


class TestNormalise:
    async def test_the_query_is_restated_as_a_question(self) -> None:
        llm = _Llm(question="ما هو أثر التعلم النشط على التحصيل؟")

        assert await _metric(llm).normalise("أثر التعلم النشط على التحصيل") == (
            "ما هو أثر التعلم النشط على التحصيل؟"
        )

    async def test_it_sees_the_query_and_never_the_answer(self) -> None:
        """**The property that keeps this from being circular.** If the rewrite could see
        the answer it could smuggle the answer's own words into the text the answer is
        graded against, and the metric would be grading itself."""
        llm = _Llm()

        await _metric(llm).normalise("عنوان الدراسة")

        assert len(llm.prompts) == 1
        assert "عنوان الدراسة" in llm.prompts[0]

    async def test_the_instruction_forbids_changing_the_subject_matter(self) -> None:
        """Only the *form* may change. A rewrite that enriched the query would grade the
        answer against something the student never asked."""
        assert "Do not add or remove subject matter" in relevancy.NORMALISE_INSTRUCTION
        assert "already a question, return it unchanged" in relevancy.NORMALISE_INSTRUCTION

    async def test_a_failed_rewrite_falls_back_to_the_query(self) -> None:
        """Degrades to the query as the student wrote it rather than costing a judgment: the
        rewrite is an optimisation, not a requirement."""
        llm = _Llm(fails=True)

        assert await _metric(llm).normalise("عنوان الدراسة") == "عنوان الدراسة"

    async def test_an_empty_rewrite_falls_back_to_the_query(self) -> None:
        llm = _Llm(question="   ")

        assert await _metric(llm).normalise("عنوان الدراسة") == "عنوان الدراسة"
