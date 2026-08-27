"""Tier 2 — the LLM judge, nightly and per release candidate, gating releases only
(§10.13, §32.45, §18.9 Group D).

**It answers the question Tier 1 cannot: whether the *answer* is grounded in what was
retrieved.** Tier 1 scores retrieval as retrieval — did the right passage come back, and in
what position. Nothing in it can tell whether the sentence a student reads is faithful to
the passage beneath it, and that is the failure `EULEN_UX_BLUEPRINT.md` §6.2 is actually
about.

**Four `ragas` metrics, and each is here for a different failure:**

| Metric | The failure it catches |
|---|---|
| Faithfulness | The answer states something the retrieved passages do not support |
| Answer relevancy | The answer is well-grounded and answers a different question |
| Context precision (with reference) | The right passage came back buried under irrelevant ones |
| Context recall | Retrieval missed material the reference answer needed |

**It runs on a schedule and before a release, never per pull request** (§32.45). That split
is the whole design: putting a recurring inference bill and minutes of latency on the
busiest path a team touches is how an evaluation harness gets disabled six weeks after it
ships. Tier 1 gates merges at zero marginal cost; this gates releases.

**Tier 2's spend is §18.9 Group D, and it is tracked as `activity`, not as a `purpose`.**
§9.4's `purpose` enum is closed and classifies request-path calls; a development experiment
is not one, which is why §32.72 puts Group D on a **second, independent dimension** of the
same cost-ledger stream — `activity = retrieval_eval_tier2` here, its own value for each of
the seven other Group D activities. **[DECIDED — founder, 2026-08-27]**

**That dimension is implemented in Phase 12, not here, and the split is deliberate.** Phase
12 owns the ledger surface and is the first phase from which all eight Group D activities
are visible at once; a dimension added by the phase that needs one member is a dimension
shaped by one member. The plan assigns it explicitly — scope, acceptance criteria, migration
requirements, ledger integration and tests — rather than leaving it to whichever phase
notices.

**Until then this module reports its own run size** — samples, metrics, model, and the
resulting `judge_calls` — in the run report, so a run that happens before the dimension
exists is still attributable afterwards. Note what Phase 12 must do that this cannot: the
judge's calls are made by `ragas` rather than through Eulen's metered path, so measuring
their tokens means wrapping the provider client to accumulate the returned `usage` blocks.
A count of calls is not a count of tokens, and the register wants the second.

**The Arabic judge is validated before any Arabic number is treated as evidence.** §32.45
carries this as a standing obligation: "judging Arabic answers with an English-tuned judge
model is not obviously sound. Before any Arabic Tier-2 number is treated as meaningful, the
judge configuration is validated against a human-scored sample and its agreement rate
reported." `ArabicJudgeUnvalidatedError` is that obligation with teeth — the Arabic half of
a run is refused, not footnoted, until `judge_agreement.json` records a real rate. An
unvalidated Arabic judge produces numbers that look like evidence and are not.

**`ragas` is a development dependency and reaches no request path.** It brings the
langchain family transitively, which §27 excludes from the *application*; nothing under
`eulen/` outside this module imports it, and `tests/eulen/knowledge/test_evaluation.py`
holds that boundary against the source tree.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

from eulen.knowledge.evaluation import gold as gold_set

logger = logging.getLogger(__name__)

AGREEMENT_FILE: Final = "judge_agreement.json"
"""Where a gold-set version records its judge validation (§32.45).

Beside the pairs rather than in configuration, because an agreement rate is only meaningful
for the *set it was measured on*: moving to a larger or differently-sourced set invalidates
it, and a file that travels with the set is a file that has to be re-earned when the set
changes.
"""

MINIMUM_AGREEMENT: Final = 0.7
"""The agreement rate beneath which an Arabic Tier-2 number is not evidence.

§32.45 requires the rate be *validated and published* and fixes no threshold, so this is
delegated engineering stated in one place. Seven in ten is the floor at which a judge and a
human are describing the same thing rather than correlating by chance on a binary-ish
scale; beneath it the honest report is "the judge is not calibrated for this language",
which is a finding rather than a score.
"""

FAITHFULNESS: Final = "faithfulness"
ANSWER_RELEVANCY: Final = "answer_relevancy"
CONTEXT_PRECISION: Final = "context_precision"
CONTEXT_RECALL: Final = "context_recall"
METRICS: Final[tuple[str, ...]] = (
    FAITHFULNESS,
    ANSWER_RELEVANCY,
    CONTEXT_PRECISION,
    CONTEXT_RECALL,
)


class ArabicJudgeUnvalidatedError(RuntimeError):
    """An Arabic Tier-2 run was requested without a recorded judge agreement rate.

    §32.45's obligation, refused rather than warned about. A warning next to a number is a
    number somebody quotes; an error is a number that does not exist until the validation
    does.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        super().__init__(
            f"No {AGREEMENT_FILE} in {directory}. §32.45 requires the Arabic judge "
            "configuration be validated against a human-scored sample and its agreement "
            "rate published before any Arabic Tier-2 number is treated as evidence. Run "
            "the validation, record the rate, and try again — or run English only."
        )


class JudgeNotCalibratedError(RuntimeError):
    """The recorded agreement rate is below `MINIMUM_AGREEMENT`."""

    def __init__(self, language: str, rate: float) -> None:
        self.language = language
        self.rate = rate
        super().__init__(
            f"The judge's recorded agreement with human scoring on {language} is "
            f"{rate:.2f}, below the {MINIMUM_AGREEMENT:.2f} floor. Its scores are not "
            "evidence about this language until the configuration is corrected."
        )


@dataclass(frozen=True, slots=True)
class Sample:
    """One answered question, as the judge sees it.

    `retrieved_contexts` is what actually went into region B — the passage text, not the
    chunk ids — because faithfulness is a claim about the words the model could see. Sending
    the labelled *relevant* chunks instead would score the retrieval Eulen should have done
    rather than the one it did.
    """

    pair_id: str
    language: str
    question: str
    answer: str
    retrieved_contexts: tuple[str, ...]
    reference: str
    """The supporting quote from the gold set — the span a correct answer rests on.

    §10.13's gold set labels a quote rather than a full reference answer, and that is what
    context precision and recall need: both ask whether the retrieved material contains what
    the reference required, and a quote is a reference stated at exactly the granularity the
    corpus is chunked at.
    """


@dataclass(frozen=True, slots=True)
class LanguageScores:
    """One language's judged means."""

    samples: int
    scores: dict[str, float] = field(default_factory=dict)

    def as_json(self) -> dict[str, object]:
        return {
            "samples": self.samples,
            **{name: round(value, 4) for name, value in sorted(self.scores.items())},
        }


@dataclass(frozen=True, slots=True)
class Report:
    """A complete Tier-2 run (§10.13, §18.9 Group D)."""

    version: str
    at: datetime
    judge_model: str
    per_language: dict[str, LanguageScores]
    agreement: dict[str, float] = field(default_factory=dict)

    @property
    def sample_count(self) -> int:
        """The run's size — the honest statement of what it cost (§18.9 Group D).

        Samples times four metrics is the number of judge calls this run made, which is
        what the spend is proportional to. See this module's docstring for why the figure
        is reported here rather than tagged into §25.2's per-call stream.
        """
        return sum(scores.samples for scores in self.per_language.values())

    def failures(self, thresholds: dict[str, float]) -> tuple[str, ...]:
        """Which thresholds this run did not meet, per language (§22.1)."""
        breaches: list[str] = []
        for language, scores in sorted(self.per_language.items()):
            for metric, value in sorted(scores.scores.items()):
                floor = thresholds.get(f"tier2_{metric}")
                if floor is not None and value < floor:
                    breaches.append(f"{language}.{metric} {value:.4f} < {floor:.4f}")
        return tuple(breaches)

    def as_json(self) -> dict[str, object]:
        return {
            "version": self.version,
            "at": self.at.isoformat(),
            "judge_model": self.judge_model,
            "judge_calls": self.sample_count * len(METRICS),
            "agreement": {
                language: round(rate, 4) for language, rate in sorted(self.agreement.items())
            },
            "per_language": {
                language: scores.as_json() for language, scores in sorted(self.per_language.items())
            },
        }


def read_agreement(directory: Path) -> dict[str, float]:
    """The judge's recorded agreement with human scoring, per language (§32.45).

    An empty mapping where the file is absent, so the *caller* decides what that means:
    English proceeds — it is the language the judges are tuned on and §32.45's obligation is
    specifically about Arabic — and Arabic refuses.
    """
    path = directory / AGREEMENT_FILE
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {str(language): float(rate) for language, rate in raw.get("agreement", {}).items()}


def require_validated_judge(directory: Path, languages: Sequence[str]) -> dict[str, float]:
    """Refuse to score a language whose judge has not been validated (§32.45).

    English is exempt and Arabic is not, and the asymmetry is the obligation's own: the
    judge prompts and the models behind them are tuned and published in English, so an
    English score is evidence by default and an Arabic one is a claim that has to be earned.
    """
    agreement = read_agreement(directory)
    for language in languages:
        if language == gold_set.ENGLISH:
            continue
        rate = agreement.get(language)
        if rate is None:
            raise ArabicJudgeUnvalidatedError(directory)
        if rate < MINIMUM_AGREEMENT:
            raise JudgeNotCalibratedError(language, rate)
    return agreement


def build_judge(*, client: Any, model: str, embedding_model: str | None) -> dict[str, Any]:
    """The four `ragas` metrics, over Eulen's own provider client.

    Eulen's client rather than a second one, for the reason `structured.py` gives about
    `instructor`: a second SDK client is a second configuration to keep in step, and the one
    that drifted would be the one nobody tested. It is also what puts the judge on the same
    endpoint the product runs on, which is what makes a Tier-2 number describe *this*
    deployment.

    Answer relevancy needs an embedding model and the other three do not, so it is omitted
    rather than faked when none is configured — a relevancy score computed against an absent
    embedder would be a number with nothing behind it.
    """
    from ragas.embeddings.base import embedding_factory
    from ragas.llms import llm_factory
    from ragas.metrics.collections import (
        AnswerRelevancy,
        ContextPrecisionWithReference,
        ContextRecall,
        Faithfulness,
    )

    judge = llm_factory(model, provider="openai", client=client)
    metrics: dict[str, Any] = {
        FAITHFULNESS: Faithfulness(llm=judge),
        CONTEXT_PRECISION: ContextPrecisionWithReference(llm=judge),
        CONTEXT_RECALL: ContextRecall(llm=judge),
    }
    if embedding_model is not None:
        # `embedding_factory` is a compatibility shim: it returns the modern
        # `BaseRagasEmbedding` for a `provider`/`client` call and the legacy interface for
        # the older argument shapes, so its declared type is the union of both. The metric
        # takes only the modern one, and the cast records that this call site asks for it —
        # rather than relaxing the type checker for the whole module over one shim.
        embeddings = cast(
            "Any", embedding_factory(provider="openai", model=embedding_model, client=client)
        )
        metrics[ANSWER_RELEVANCY] = AnswerRelevancy(llm=judge, embeddings=embeddings)
    return metrics


async def _score_one(name: str, metric: Any, sample: Sample) -> float | None:
    """One metric over one sample, or `None` where the judge could not answer.

    Each metric's `ascore` takes exactly the arguments it needs, which is why this is a
    branch rather than a uniform call: `ragas`'s collections API is explicit about what each
    metric reads, and passing a uniform bag would mean passing arguments a metric ignores —
    which is how a metric silently scores something other than what its name says.

    A judge failure costs one sample's contribution to one metric, never the run. A nightly
    evaluation that aborted on the first provider hiccup would produce no number at all,
    which is strictly worse than a number over slightly fewer samples — as long as the
    sample count is reported, which `LanguageScores` does.
    """
    try:
        if name == FAITHFULNESS:
            result = await metric.ascore(
                user_input=sample.question,
                response=sample.answer,
                retrieved_contexts=list(sample.retrieved_contexts),
            )
        elif name == ANSWER_RELEVANCY:
            result = await metric.ascore(user_input=sample.question, response=sample.answer)
        elif name == CONTEXT_PRECISION:
            result = await metric.ascore(
                user_input=sample.question,
                reference=sample.reference,
                retrieved_contexts=list(sample.retrieved_contexts),
            )
        else:
            result = await metric.ascore(
                user_input=sample.question,
                retrieved_contexts=list(sample.retrieved_contexts),
                reference=sample.reference,
            )
    except Exception:
        logger.warning(
            "A Tier-2 metric could not be scored; the run continues",
            exc_info=True,
            extra={"evaluation_metric": name, "evaluation_pair": sample.pair_id},
        )
        return None
    value = getattr(result, "value", result)
    return float(value) if isinstance(value, int | float) else None


async def judge(
    samples: Sequence[Sample],
    *,
    metrics: dict[str, Any],
    version: str,
    judge_model: str,
    agreement: dict[str, float],
) -> Report:
    """Score every sample with every configured metric, reported per language (§10.13)."""
    per_language: dict[str, LanguageScores] = {}
    for language in gold_set.LANGUAGES:
        subset = [sample for sample in samples if sample.language == language]
        if not subset:
            per_language[language] = LanguageScores(samples=0)
            continue
        totals: dict[str, list[float]] = {name: [] for name in metrics}
        for sample in subset:
            for name, metric in metrics.items():
                value = await _score_one(name, metric, sample)
                if value is not None:
                    totals[name].append(value)
        per_language[language] = LanguageScores(
            samples=len(subset),
            scores={name: sum(values) / len(values) for name, values in totals.items() if values},
        )
    return Report(
        version=version,
        at=datetime.now(UTC),
        judge_model=judge_model,
        per_language=per_language,
        agreement=agreement,
    )


__all__ = [
    "AGREEMENT_FILE",
    "ANSWER_RELEVANCY",
    "CONTEXT_PRECISION",
    "CONTEXT_RECALL",
    "FAITHFULNESS",
    "METRICS",
    "MINIMUM_AGREEMENT",
    "ArabicJudgeUnvalidatedError",
    "JudgeNotCalibratedError",
    "LanguageScores",
    "Report",
    "Sample",
    "build_judge",
    "judge",
    "read_agreement",
    "require_validated_judge",
]
