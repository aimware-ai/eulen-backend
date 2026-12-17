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

**Phase 12 implemented it, and `MeasuredClient` below is the half this module owed.** The
judge's calls are made by `ragas` rather than through Eulen's metered path, so measuring
their tokens means wrapping the provider client to accumulate the returned `usage` blocks —
a count of calls is not a count of tokens, and the register wants the second. The wrapper
records what the provider itself reported, which is what makes the figure a measurement
rather than an estimate. The run report still carries the same total, so a run against an
unconfigured stream is attributable afterwards.

**The Arabic judge is validated before any Arabic number is treated as evidence.** §32.45
carries this as a standing obligation: "judging Arabic answers with an English-tuned judge
model is not obviously sound. Before any Arabic Tier-2 number is treated as meaningful, the
judge configuration is validated against a human-scored sample and its agreement rate
reported." `ArabicJudgeUnvalidatedError` is that obligation with teeth — the Arabic half of
a run is refused, not footnoted, until `judge_agreement.json` records a real rate. An
unvalidated Arabic judge produces numbers that look like evidence and are not.

**`ragas` is a development dependency and reaches no request path.** It brings the
langchain family transitively, which §27 excludes from the *application*; the offline judge
under `tools/evaluation/` is the only thing that imports it, and `tests/tools/test_evaluation.py`
holds that boundary against the source tree.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from tools.evaluation import gold as gold_set
from tools.evaluation import statistics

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

JUDGE_MAX_TOKENS: Final = 8192
"""The completion ceiling every judge call is given.

**Not a tuning knob — the default is too small for this job.** Faithfulness decomposes an
answer into claims and returns a verdict per claim, so its structured output grows with the
answer; on a realistic Arabic answer the adapter's default ceiling truncated the response
and `instructor` raised `IncompleteOutputException`. `score_one` catches that and returns
`None`, so the failure was silent: the metric simply vanished from the report while the run
still looked successful, which is the shape of a number nobody notices is missing.

Generous rather than exact, because the cost of being slightly too high is a few unused
tokens and the cost of being too low is a metric that disappears without saying so.
"""

JUDGE_REASONING_EFFORT: Final = "none"
"""The reasoning level every judge call is sent: thinking off.

**Sent, never left to the route.** The served model reasons when a request names no level, and
its reasoning is counted against `JUDGE_MAX_TOKENS`. Run 49949083744 (2026-12-17) lost 75 of
106 English faithfulness scores and 73 claim-support judgments to `IncompleteOutputException`
that way, and run 49022406516 (2026-12-12) lost faithfulness on 83 of 106. A probe on en-003
through this module's judge measured it: with no level sent the two faithfulness calls spent
3,722 and 4,150 of their completion tokens reasoning and the claim-support call spent all
8,192, returning nothing; with `none` they answered in 511, 1,872 and 530 tokens with no
reasoning. `none` is what `tools.deepseek_probe` already sends its own judge.

Part of the judge's identity: a validation records it beside `judge_model`, and a recorded
agreement measured at another level is refused (`require_validated_judge`), because the same
model reasoning and not reasoning are two different judges.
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

CONTEXT_METRICS: Final = frozenset({FAITHFULNESS, CONTEXT_PRECISION, CONTEXT_RECALL})
"""The metrics that read the retrieved passages, and so cannot be asked about a turn with none.

`ragas` refuses such a sample outright ("retrieved_contexts cannot be empty") before any judge
call is made. It is a property of the sample, known before the judge runs, which is what lets
coverage separate a turn that retrieved nothing from a judge call that failed.
"""

MINIMUM_COVERAGE: Final = "tier2_min_coverage"
"""The manifest key for the smallest share of a metric's eligible samples that must be scored.

**[DECIDED — founder, 2026-10-19]:** 0.90, held per language and per metric, and read from the
gold set's manifest beside the other `tier2_*` floors so that lowering it is a visible edit to a
data file. §10.13 and §32.45 fix no number; without one a mean over the survivors of a mostly
failed run passed the gate, because a floor on a mean says nothing about how many samples it is
the mean of.
"""

MINIMUM_RETRIEVAL: Final = "tier2_min_retrieval"
"""The manifest key for the smallest share of a language's samples that must have retrieved.

**[DECIDED — founder, 2026-10-20]:** a floor on the share of turns whose retrieval put at least
one passage in region B, held per language and read from the gold set's manifest beside the
other `tier2_*` floors. Every gold pair is answerable from the corpus, so a turn that retrieved
nothing is a retrieval miss; the context metrics leave it out of their denominator (`ragas`
refuses it), which let their means rise as retrieval got worse. Tier 1 gates the same property
on the lexical arm alone, and cannot see the turn path — assembly, the descent, live sources —
that this reads. The number is derived from fresh generations, not from the 2026-09-09 one,
which predates the relevance floor's rework; `v2`'s `answers.jsonl` is the regeneration, and
`eval/launch/tier2_retrieval_share.json` records both.
"""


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


class JudgeConfigurationChangedError(RuntimeError):
    """The judge being run is not the configuration its recorded agreement was measured on.

    A rate describes a judge model, the reasoning level it was sent (`JUDGE_REASONING_EFFORT`)
    and the relevancy grade it ran (`relevancy.INSTRUMENT`), so a change to any of them leaves
    the recorded rate describing a judge that is no longer the one running — and the gate open
    on a validation of something else. The configuration is checked rather than trusted for that
    reason. Before answer relevancy became a graded judgment (2026-10-24) the grade's place was
    held by the embedding model its cosine read, and B6's change of
    `EMBEDDING_MODEL` was exactly the case this caught; a record from then names no instrument
    and is refused.
    """

    def __init__(
        self, recorded: Mapping[str, str | None], configured: Mapping[str, str | None]
    ) -> None:
        self.recorded = dict(recorded)
        self.configured = dict(configured)
        changed = ", ".join(
            f"{key} {recorded.get(key)!r} is now {value!r}"
            for key, value in sorted(configured.items())
            if recorded.get(key) != value
        )
        super().__init__(
            f"The Arabic judge's recorded agreement was measured on another configuration "
            f"({changed}). Its scores are not evidence about the configured judge until "
            "`tools.judge_validation` has been re-run on it."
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

    def can_be_asked(self, metric: str) -> bool:
        """Whether `metric` can be put to the judge for this sample at all.

        False only for a context metric over a turn that retrieved nothing. Decided from the
        sample and never from what the judge returned, so a provider failure cannot reclassify
        itself as a sample that was never going to be scored.
        """
        return bool(self.retrieved_contexts) or metric not in CONTEXT_METRICS


ANSWERS_FILE: Final = "answers.jsonl"
"""The generation pass's record, one answered `Sample` per line (`tools.gold_answers`)."""


def read_samples(path: Path) -> tuple[Sample, ...]:
    """Every answered sample in a generation record, in file order.

    One reader for every tool that reads the record — Tier 2, the judge validation, the evidence
    audit and the citation-alignment judge — so they cannot disagree about what a row holds. A
    row missing a field raises `KeyError`, which each caller reports as an unreadable record.
    """
    return tuple(
        Sample(
            pair_id=str(row["pair_id"]),
            language=str(row["language"]),
            question=str(row["question"]),
            answer=str(row["answer"]),
            retrieved_contexts=tuple(str(value) for value in row["retrieved_contexts"]),
            reference=str(row["reference"]),
        )
        for row in (
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    )


@dataclass(frozen=True, slots=True)
class LanguageScores:
    """One language's judged means, each beside the counts it was computed over.

    **`samples` is not the denominator of any mean, and conflating the two was a real
    reporting defect.** A metric is skipped for a sample it cannot be asked about — a turn
    that retrieved nothing — and a sample the judge failed on is unscored. Reporting
    `samples: 106` beside a mean taken over 67 invites exactly the wrong reading of a
    release gate, so the counts each mean was actually computed over travel with it:
    `eligible` is what the metric could be asked about and `scored` is what it answered.
    """

    samples: int
    """Samples offered to the judge for this language — the run's size, not a denominator."""

    scores: dict[str, float] = field(default_factory=dict)
    """Per metric, the mean over its scored samples. Absent for a metric nothing scored."""

    scored: dict[str, int] = field(default_factory=dict)
    """Per metric, how many samples produced a score. The denominator of `scores`."""

    eligible: dict[str, int] = field(default_factory=dict)
    """Per metric, how many samples it could be asked about. The denominator of coverage."""

    values: dict[str, dict[str, float]] = field(default_factory=dict)
    """Per metric, each scored sample's value by pair id — what `scores` is the mean of.

    Kept so a mean travels with its standard error (`statistics.estimate`) and so two runs can
    be compared pair by pair (`statistics.compare`) rather than mean against mean."""

    def eligible_count(self, metric: str) -> int:
        """How many samples `metric` could be asked about.

        A report that does not say is read as every sample offered, the stricter reading: a
        larger denominator can only lower coverage, never excuse a shortfall.
        """
        return self.eligible.get(metric, self.samples)

    def retrieved(self, metrics: Sequence[str]) -> int | None:
        """How many samples retrieved at least one passage, or `None` where the report cannot say.

        Read off the context metrics' `eligible` counts, which `Sample.can_be_asked` defines as
        exactly those samples, so the two cannot disagree. Unlike `eligible_count` there is no
        fallback to `samples`: an unrecorded count read as "all of them" would excuse a
        shortfall, and a gate on retrieval has to be able to refuse a report that omits it.
        """
        counted = [name for name in metrics if name in CONTEXT_METRICS]
        if not counted or any(name not in self.eligible for name in counted):
            return None
        return min(self.eligible[name] for name in counted)

    def as_json(self) -> dict[str, object]:
        """Every metric the run asked about, scored or not.

        Listed from `eligible` as well as `scores`: a metric nothing scored has no mean, and
        keyed on `scores` alone it also had no count, so total scoring loss left no trace in
        the report that named it as a breach.
        """
        names = sorted(self.eligible.keys() | self.scores.keys())
        retrieved = self.retrieved(names)
        return {
            "samples": self.samples,
            **({} if retrieved is None else {"retrieved": retrieved}),
            "eligible": {name: self.eligible_count(name) for name in names},
            "scored": {name: self.scored.get(name, 0) for name in names},
            "unscored": {
                name: self.eligible_count(name) - self.scored.get(name, 0) for name in names
            },
            **{name: round(value, 4) for name, value in sorted(self.scores.items())},
            "uncertainty": {
                name: estimated.as_json()
                for name, values in sorted(self.values.items())
                if (estimated := statistics.estimate(list(values.values()))) is not None
            },
            statistics.PER_SAMPLE: {
                name: {pair: round(value, 4) for pair, value in sorted(values.items())}
                for name, values in sorted(self.values.items())
            },
        }


def _minimum_fraction(
    thresholds: Mapping[str, float], key: str, language: str, breaches: list[str]
) -> float | None:
    """A configured minimum that is a fraction in (0, 1], or `None` after recording why not.

    A missing minimum is a breach, as a missing floor is, and so is one no run could be held
    to — zero, negative, above one, NaN or infinite — because a gate set so that it cannot
    fail reads as a gate that passed.
    """
    value = thresholds.get(key)
    if value is None:
        breaches.append(f"{language} has no configured {key} minimum")
        return None
    if not 0.0 < value <= 1.0:
        breaches.append(f"{language} {key} {value!r} is not a fraction in (0, 1]")
        return None
    return value


@dataclass(frozen=True, slots=True)
class Report:
    """A complete Tier-2 run (§10.13, §18.9 Group D)."""

    version: str
    at: datetime
    judge_model: str
    per_language: dict[str, LanguageScores]
    agreement: dict[str, float] = field(default_factory=dict)
    metrics: tuple[str, ...] = METRICS
    """The metrics this run was configured to score.

    Carried so `failures` can tell "scored badly" apart from "never ran", which are the
    same colour on a report that only lists what it managed to compute.
    """

    @property
    def judge_calls(self) -> int:
        """Metric evaluations this run put to the judge — the honest statement of what it cost
        (§18.9 Group D).

        A sample a metric could not be asked about costs nothing, so the figure counts only
        the eligible ones. See this module's docstring for why it is reported here rather
        than tagged into §25.2's per-call stream.
        """
        return sum(
            scores.eligible_count(metric)
            for scores in self.per_language.values()
            for metric in self.metrics
        )

    def failures(self, thresholds: dict[str, float]) -> tuple[str, ...]:
        """Everything that makes this run not a pass, per language (§22.1, §10.13).

        **Five distinct ways to fail, and silence used to mean only the first.** A metric
        below its floor is the obvious one. The others are absences, and a gate that
        reported them as green is a gate that opens when it stops measuring:

        - a metric the run was configured to score that produced no number at all,
        - a metric with no configured floor,
        - a metric scored over too small a share of the samples it could be asked about, and
        - a language in which too few turns retrieved a passage for the context metrics to
          have anything to say about.

        The second is what made §32.45's "gates releases" untrue in practice: the manifest
        carried no `tier2_*` key, every lookup returned `None`, and `breaches: []` meant
        "nothing was checked" while reading as "everything passed". The third is the same
        shape one level down: a floor on a mean says nothing about how many samples it is
        the mean of, so a run in which nine judge calls in ten failed passed on the tenth.
        `score_one` tolerates an isolated failure by design; `MINIMUM_COVERAGE` is how much
        of that tolerance the gate allows. The fifth is the shape the third leaves open: a turn
        that retrieved nothing is not asked about on the context metrics, so their coverage is
        blind to how many there were, and their means rise as retrieval gets worse.
        `MINIMUM_RETRIEVAL` is that share, counted over every sample of the language. §22.1
        makes the two languages equal, so each is required to carry every metric, at that
        coverage and that retrieval, independently — an English-only pass is not a pass.
        """
        breaches: list[str] = []
        for language in sorted(self.per_language):
            scores = self.per_language[language]
            if scores.samples == 0:
                breaches.append(f"{language} has no samples; §22.1 requires both languages")
                continue
            required = _minimum_fraction(thresholds, MINIMUM_COVERAGE, language, breaches)
            needed = _minimum_fraction(thresholds, MINIMUM_RETRIEVAL, language, breaches)
            retrieved = scores.retrieved(self.metrics)
            if retrieved is None:
                breaches.append(f"{language} does not say how many samples retrieved a passage")
            elif needed is not None and retrieved / scores.samples < needed:
                breaches.append(
                    f"{language} retrieved passages for {retrieved} of {scores.samples} samples "
                    f"({retrieved / scores.samples:.4f}) < {needed:.4f} minimum retrieval"
                )
            for metric in sorted(self.metrics):
                floor = thresholds.get(f"tier2_{metric}")
                if floor is None:
                    breaches.append(f"{language}.{metric} has no configured tier2_{metric} floor")
                    continue
                if metric not in scores.scores:
                    breaches.append(f"{language}.{metric} produced no score")
                    continue
                value = scores.scores[metric]
                if value < floor:
                    breaches.append(f"{language}.{metric} {value:.4f} < {floor:.4f}")
                eligible = scores.eligible_count(metric)
                scored = scores.scored.get(metric, 0)
                coverage = scored / eligible if eligible else 0.0
                if required is not None and coverage < required:
                    breaches.append(
                        f"{language}.{metric} scored {scored} of {eligible} eligible samples "
                        f"({coverage:.4f}) < {required:.4f} minimum coverage"
                    )
        return tuple(breaches)

    def as_json(self) -> dict[str, object]:
        return {
            "version": self.version,
            "at": self.at.isoformat(),
            "judge_model": self.judge_model,
            "judge_reasoning_effort": JUDGE_REASONING_EFFORT,
            "metrics": list(self.metrics),
            "judge_calls": self.judge_calls,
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


def read_validated_configuration(directory: Path) -> dict[str, str | None]:
    """The judge model, its reasoning level and the relevancy grade the recorded agreement was
    measured on."""
    path = directory / AGREEMENT_FILE
    raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return {
        key: raw.get(key)
        for key in ("judge_model", "judge_reasoning_effort", "relevancy_instrument")
    }


def require_validated_judge(
    directory: Path,
    languages: Sequence[str],
    *,
    judge_model: str | None,
) -> dict[str, float]:
    """Refuse to score a language whose judge has not been validated (§32.45).

    English is exempt and Arabic is not, and the asymmetry is the obligation's own: the
    judge prompts and the models behind them are tuned and published in English, so an
    English score is evidence by default and an Arabic one is a claim that has to be earned —
    by the judge being run, not by whichever was run when it was.
    """
    # Imported here, as `build_judge` imports the metric: `relevancy` loads `ragas`, which
    # nothing outside a judged run should pay for.
    from tools.evaluation.relevancy import INSTRUMENT

    agreement = read_agreement(directory)
    for language in languages:
        if language == gold_set.ENGLISH:
            continue
        rate = agreement.get(language)
        if rate is None:
            raise ArabicJudgeUnvalidatedError(directory)
        if rate < MINIMUM_AGREEMENT:
            raise JudgeNotCalibratedError(language, rate)
        recorded = read_validated_configuration(directory)
        configured = {
            "judge_model": judge_model,
            "judge_reasoning_effort": JUDGE_REASONING_EFFORT,
            "relevancy_instrument": INSTRUMENT,
        }
        if recorded != configured:
            raise JudgeConfigurationChangedError(recorded, configured)
    return agreement


@dataclass(slots=True)
class JudgeUsage:
    """What the judge's calls actually cost, as the provider reported them (§18.9 Group D).

    **Reported, not estimated**, which is the specific property Phase 12's own test list
    asks for: "Tier 2's recorded token counts equal the provider's own reported usage for
    the same run, so the figure is a measurement and not an estimate."
    """

    calls: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0

    def add(self, block: Any) -> None:
        """Accumulate one response's `usage` block.

        A missing or unparseable block adds nothing rather than a guess. `cached_tokens`
        is subtracted from `prompt_tokens` because §25.2's `input_tokens` is the **uncached
        remainder** — adding the two would bill the cached portion twice.
        """
        if block is None:
            return
        prompt = int(getattr(block, "prompt_tokens", 0) or 0)
        completion = int(getattr(block, "completion_tokens", 0) or 0)
        details = getattr(block, "prompt_tokens_details", None)
        cached = int(getattr(details, "cached_tokens", 0) or 0) if details is not None else 0
        self.calls += 1
        self.input_tokens += max(prompt - cached, 0)
        self.cached_input_tokens += cached
        self.output_tokens += completion

    def as_json(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "output_tokens": self.output_tokens,
        }


class MeasuredClient:
    """Instruments an `AsyncOpenAI` in place so what `ragas` spends is measured (§32.72).

    **In place rather than as a proxy, and that is not a style preference.** `ragas` hands
    the client to `instructor`, which requires a genuine `OpenAI` or `AsyncOpenAI` and
    rejects anything else by `isinstance` — "Client must be an instance of one of: OpenAI,
    AsyncOpenAI". An earlier forwarding wrapper was refused at `llm_factory`, so the judge
    could not be constructed at all and no Tier-2 run could reach a live provider. Passing
    the same object `instructor` will accept is the whole point of this shape.

    **`client` is what the judge is built on**, and it is the very instance handed in — so
    anything `ragas` reaches for still exists, including whatever a future release reaches
    for, because nothing is being stood in front of it.

    The chat-completions surface is the one instrumented because it is the one the judge
    spends on: all four metrics are LLM calls, and none embeds since answer relevancy became a
    graded judgment (2026-10-24).
    """

    def __init__(self, inner: Any) -> None:
        self.client = inner
        self.usage = JudgeUsage()
        self._instrument(inner.chat.completions)

    def _instrument(self, surface: Any) -> None:
        """Replace one `create` with a coroutine that records the response's `usage`.

        The bound method is captured rather than looked up again, so instrumenting twice
        would stack rather than recurse — and the accumulator is closed over rather than
        read from `self`, because the client outlives the reference the caller keeps.
        """
        original = surface.create
        usage = self.usage

        async def create(*args: Any, **kwargs: Any) -> Any:
            response = await original(*args, **kwargs)
            usage.add(getattr(response, "usage", None))
            return response

        surface.create = create


def build_judge(*, client: Any, model: str) -> dict[str, Any]:
    """The four Tier 2 metrics, over Eulen's own provider client.

    Eulen's client rather than a second one, for the reason `structured.py` gives about
    `instructor`: a second SDK client is a second configuration to keep in step, and the one
    that drifted would be the one nobody tested. It is also what puts the judge on the same
    endpoint the product runs on, which is what makes a Tier-2 number describe *this*
    deployment.

    All four are judgments by `model` and nothing else: answer relevancy needs no embedding
    model since it became a graded judgment (`relevancy.py`, 2026-10-24).
    """
    from ragas.llms import llm_factory
    from ragas.metrics.collections import ContextPrecisionWithReference, ContextRecall, Faithfulness

    from tools.evaluation.relevancy import CalibratedAnswerRelevancy

    judge = llm_factory(
        model,
        provider="openai",
        client=client,
        max_tokens=JUDGE_MAX_TOKENS,
        reasoning_effort=JUDGE_REASONING_EFFORT,
    )
    metrics: dict[str, Any] = {
        FAITHFULNESS: Faithfulness(llm=judge),
        CONTEXT_PRECISION: ContextPrecisionWithReference(llm=judge),
        CONTEXT_RECALL: ContextRecall(llm=judge),
    }
    # `CalibratedAnswerRelevancy` rather than `ragas`'s `AnswerRelevancy`: the stock metric
    # scores whether an answer is on topic, not whether it answers, and agreed with the Arabic
    # rater at 0.60. See `relevancy.py` for what was measured and how the grade was validated.
    metrics[ANSWER_RELEVANCY] = CalibratedAnswerRelevancy(llm=judge)
    return metrics


async def score_one(name: str, metric: Any, sample: Sample) -> float | None:
    """One metric over one sample, or `None` where the judge could not answer.

    Each metric's `ascore` takes exactly the arguments it needs, which is why this is a
    branch rather than a uniform call: `ragas`'s collections API is explicit about what each
    metric reads, and passing a uniform bag would mean passing arguments a metric ignores —
    which is how a metric silently scores something other than what its name says.

    A judge failure costs one sample's contribution to one metric, never the run. A nightly
    evaluation that aborted on the first provider hiccup would produce no number at all,
    which is strictly worse than a number over slightly fewer samples — as long as the
    counts are reported, which `LanguageScores` does, and the shortfall is bounded, which
    `MINIMUM_COVERAGE` does.

    **A score that is not a finite number is not a score.** `ragas` returns NaN from
    `Faithfulness` when it extracts no statements from an answer; averaged in, it makes the
    mean NaN, which is false against every floor and so passed the gate.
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
    return float(value) if isinstance(value, int | float) and math.isfinite(value) else None


async def judge(
    samples: Sequence[Sample],
    *,
    metrics: dict[str, Any],
    version: str,
    judge_model: str,
    agreement: dict[str, float],
) -> Report:
    """Score every sample each metric can be asked about, reported per language (§10.13).

    A metric is never put a sample it cannot answer (`Sample.can_be_asked`), and `eligible`
    records how many it was put, which is what makes the gap between that and `scored` a
    measure of judge failures and nothing else.
    """
    per_language: dict[str, LanguageScores] = {}
    for language in gold_set.LANGUAGES:
        subset = [sample for sample in samples if sample.language == language]
        if not subset:
            per_language[language] = LanguageScores(samples=0)
            continue
        totals: dict[str, dict[str, float]] = {name: {} for name in metrics}
        eligible = dict.fromkeys(metrics, 0)
        for sample in subset:
            for name, metric in metrics.items():
                if not sample.can_be_asked(name):
                    continue
                eligible[name] += 1
                value = await score_one(name, metric, sample)
                if value is not None:
                    totals[name][sample.pair_id] = value
        per_language[language] = LanguageScores(
            samples=len(subset),
            scores={
                name: sum(values.values()) / len(values)
                for name, values in totals.items()
                if values
            },
            scored={name: len(values) for name, values in totals.items()},
            eligible=eligible,
            values=totals,
        )
    return Report(
        metrics=tuple(sorted(metrics)),
        version=version,
        at=datetime.now(UTC),
        judge_model=judge_model,
        per_language=per_language,
        agreement=agreement,
    )


__all__ = [
    "AGREEMENT_FILE",
    "ANSWERS_FILE",
    "ANSWER_RELEVANCY",
    "CONTEXT_PRECISION",
    "CONTEXT_RECALL",
    "FAITHFULNESS",
    "JUDGE_MAX_TOKENS",
    "JUDGE_REASONING_EFFORT",
    "METRICS",
    "MINIMUM_AGREEMENT",
    "MINIMUM_COVERAGE",
    "MINIMUM_RETRIEVAL",
    "ArabicJudgeUnvalidatedError",
    "JudgeConfigurationChangedError",
    "JudgeNotCalibratedError",
    "JudgeUsage",
    "LanguageScores",
    "MeasuredClient",
    "Report",
    "Sample",
    "build_judge",
    "judge",
    "read_agreement",
    "read_samples",
    "read_validated_configuration",
    "require_validated_judge",
    "score_one",
]
