"""§32.45's answer relevancy: how completely an answer answers the question that was asked.

**What it measures.** The judge restates the user's input as the question it stands for
(`normalise`), then grades the answer against that question three times on five levels —
complete, mostly, partial, slight, none — and the score is the mean of the three grades' values
(`COVERAGE_GRADES`). The levels are `evaluator_brief.md` §2's scale put into words a judge can
apply: "1.0 = squarely and completely answers the question asked", "~0.5 = partially answers it",
"0.0 = does not address the question at all".

**Why the measure changed (2026-10-24).** Until then this module repaired `ragas`'s own metric,
which generates questions from the answer and takes their mean cosine against the user's
question. On the 2026-10-22 answers it agreed with the blind Arabic rater at 0.60, under the 0.70
minimum, while the judge's two passes agreed with each other at 0.90 — a systematic gap, not
noise. The cause was measured (`eval/gold/v2/validation/relevancy/rater-check-result.md`): a
question generated from a partial answer is about the same subject as the user's question, so
the cosine scored partial answers 0.69 to 0.99, and `ragas`'s all-noncommittal gate zeroed
others unstably (ar-089 scored 0.929 in one pass and 0.0 in the next). On a held-out set its
rank correlation with the rater was 0.26–0.29. It measured whether an answer was on topic, not
whether it answered.

**How the grade earned its place.** Three pre-registered rounds, each committed before its first
run (`eval/gold/v2/validation/relevancy/`):

1. A coverage grade multiplied by the cosine, and then the grade alone at the brief's values. Both
   failed their criteria: the grade ordered answers well (Spearman 0.84–0.90), but on the
   development set it scored partial answers lower than the raters did.
2. A rater check: a fresh rater scoring relevancy alone agreed with both development raters at
   0.875, so their scale was not an artefact of scoring four metrics at once.
3. The values of `mostly`, `partial` and `slight` fitted once, on the development set alone, to
   the mean of its three raters, then tested where the fit never looked. Agreement was 0.80–0.825
   on 40 held-out answers and 0.79–0.83 on 24 answers scored by a further blind rater, with
   Spearman 0.86–0.89 and 18–19 of 40 held-out answers in the middle band. Every criterion held
   (`fitted-grades-result.md`).

**The middle band is part of the evidence, not a by-product.** A scale can be pushed until more
answers land in whichever band the rater uses most; agreement rises while the ability to say
"partly answers" disappears. That is the shape of a metric optimised against its own validation,
and it is why the criteria required the middle band and the rank correlation to hold as well as
agreement — and why the fit could not see the sets it was tested on.

**The normalisation cannot leak the answer, by construction.** It sees the user's query and
nothing else, so it cannot carry the answer's content into what the answer is graded against.
On an input that is already a question it is close to an identity.

**No embedding model.** The grade reads text and nothing else, so the judge is the judge model
alone; `tier2.build_judge` builds no embedder and the recorded configuration names none
(founder decision, 2026-10-24, superseding the 2026-10-03 `bge-m3` pin the cosine needed). The
cosine's calibration history stays in `eval/gold/v2/validation/relevancy/README.md`.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Final, Literal, cast

from pydantic import BaseModel, Field
from ragas.llms.base import InstructorBaseRagasLLM
from ragas.metrics.collections.base import BaseMetric
from ragas.metrics.result import MetricResult

NORMALISE_INSTRUCTION: Final = (
    "Express the following user query as the natural question it is asking."
    "\n\n"
    "Keep the same language. Keep every specific entity, place, period and qualifier exactly "
    "as given. Do not add or remove subject matter and do not answer it — only change the "
    "form so that a query written as a title or a bare phrase reads as the question it stands "
    "for. If the query is already a question, return it unchanged."
    "\n\n"
    "Query: {query}"
)
"""How a query that is not a question is put into the form the grade assumes.

Deliberately forbids adding or removing subject matter: the value of this step is entirely
in changing *form*, and a rewrite that enriched the query would be scoring the answer
against something the student never asked.
"""

COVERAGE_INSTRUCTION: Final = (
    "Judge how completely the answer responds to the question."
    "\n\n"
    "complete: it squarely and completely answers the question that was asked."
    "\n"
    "mostly: it answers the main point but leaves a lesser part unanswered, or adds a little "
    "material the question did not ask for."
    "\n"
    "partial: it answers only part of the question, or answers it amid much material the "
    "question did not ask for."
    "\n"
    "slight: it touches the subject but mostly does not answer, for example it mostly asks the "
    "user what they want or mostly lists sources."
    "\n"
    "none: it declines (for example, says the material does not cover this) or does not "
    "address the question at all."
    "\n\n"
    "Judge only whether the question is answered, not whether the answer is true or what "
    "source it rests on."
    "\n\n"
    "Question: {question}"
    "\n\n"
    "Answer: {answer}"
)
"""What the grade asks, on the brief's scale (`evaluator_brief.md` §2).

It sees the question as `normalise` restated it, so a title is graded as the question it stands
for. Truth and support are left out on purpose: they are faithfulness's, and a relevancy grade
that also weighed them would count one defect twice.
"""

Grade = Literal["complete", "mostly", "partial", "slight", "none"]

COVERAGE_GRADES: Final[dict[Grade, float]] = {
    "complete": 1.0,
    "mostly": 0.8,
    "partial": 0.65,
    "slight": 0.5,
    "none": 0.0,
}
"""What each grade is worth. The ends are the brief's anchors: "1.0 = squarely and completely
answers the question asked", "0.0 = does not address the question at all". The middle three were
fitted once, on the development set alone, to the mean of its three raters
(`eval/gold/v2/validation/relevancy/fitted-grades-preregistration.md`, 2026-10-24). A change to
any of them is a change to the instrument, and `tools.judge_validation` re-validates it."""

GRADES_PER_ANSWER: Final = 3
"""How many grades an answer's score averages. One verdict per answer let a single sampling
decide the score, which is how `ragas`'s noncommittal gate swung ar-089 between 0.929 and 0.0;
three is the count every validation of this grade was measured with."""

INSTRUMENT: Final = hashlib.sha256(
    json.dumps(
        [NORMALISE_INSTRUCTION, COVERAGE_INSTRUCTION, COVERAGE_GRADES, GRADES_PER_ANSWER],
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
).hexdigest()[:16]
"""Which grade this is: a digest of everything that decides a relevancy score.

`judge_agreement.json` records it and `tier2.require_validated_judge` compares it, so a rate
measured on another instrument — the cosine metric before 2026-10-24, or this grade with a value
or an instruction since changed — never opens Arabic Tier 2. Derived rather than numbered, so a
change to the grade cannot forget to change its identity."""


class Coverage(BaseModel):
    """How completely an answer responds to its question."""

    coverage: Grade = Field(
        ..., description="one of the five grades, as the instruction defines them"
    )


class NormalisedQuery(BaseModel):
    """The user's query restated as a question, and nothing else."""

    question: str = Field(..., description="The user's input expressed as a natural question")


class CalibratedAnswerRelevancy(BaseMetric):
    """Answer relevancy as a graded judgment, on `ragas`'s metric base.

    `BaseMetric` rather than a hand-rolled class: it is the base `ragas`'s own metrics share, so
    this one validates its judge, scores and batches exactly as the other three Tier 2 metrics do.
    """

    llm: InstructorBaseRagasLLM

    def __init__(
        self, llm: InstructorBaseRagasLLM, name: str = "answer_relevancy", **kwargs: Any
    ) -> None:
        # Set before `super().__init__`, which validates the judge it finds on the instance.
        self.llm = llm
        super().__init__(name=name, **kwargs)

    async def normalise(self, user_input: str) -> str:
        """The user's query in question form, or the query unchanged if that fails.

        **Degrades rather than raises.** A normalisation that fails leaves the query as the
        student wrote it, which the grade can still read; refusing the sample would cost a
        judgment over a rewrite that is an optimisation, not a requirement.
        """
        try:
            rewritten = cast(
                "NormalisedQuery",
                await self.llm.agenerate(
                    NORMALISE_INSTRUCTION.format(query=user_input), NormalisedQuery
                ),
            )
        except Exception:
            return user_input
        return rewritten.question.strip() or user_input

    async def ascore(  # type: ignore[override]
        self, user_input: str, response: str
    ) -> MetricResult:
        """The mean value of `GRADES_PER_ANSWER` grades of `response` against `user_input`.

        The named signature is `ragas`'s own `AnswerRelevancy.ascore`, narrower than the
        `**kwargs` its base declares, so the call sites stay checkable; the ignore records that
        the looser base is what is deviated from.
        """
        if not user_input:
            raise ValueError("user_input cannot be empty")
        if not response:
            raise ValueError("response cannot be empty")
        grades = await self.grades(await self.normalise(user_input), response)
        return MetricResult(value=sum(COVERAGE_GRADES[grade] for grade in grades) / len(grades))

    async def grades(self, question: str, response: str) -> list[Grade]:
        """`GRADES_PER_ANSWER` grades of how completely `response` answers `question`."""
        graded: list[Grade] = []
        for _ in range(GRADES_PER_ANSWER):
            coverage = cast(
                "Coverage",
                await self.llm.agenerate(
                    COVERAGE_INSTRUCTION.format(question=question, answer=response), Coverage
                ),
            )
            graded.append(coverage.coverage)
        return graded


__all__ = [
    "COVERAGE_GRADES",
    "COVERAGE_INSTRUCTION",
    "GRADES_PER_ANSWER",
    "INSTRUMENT",
    "NORMALISE_INSTRUCTION",
    "CalibratedAnswerRelevancy",
    "Coverage",
    "Grade",
    "NormalisedQuery",
]
