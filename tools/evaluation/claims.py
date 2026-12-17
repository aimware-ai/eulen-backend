"""Whether what an answer says is what the passages it cites say (§10.12, §10.13, §32.45).

**The property of an answer no code in Eulen checks.** §10.12 proves a quotation is in the passage
it names and the page is the passage's own; `findings` says outright that "whether the rest of the
sentence is a fair reading is not something a comparison of strings can show". A sentence can quote
a passage exactly and still claim more than it says — a correlation reported as a cause, "some
participants" as "participants", a figure the passage never states — and every check in the
product passes it. Tier 2's faithfulness cannot see it either: it accepts a claim *any* retrieved
passage supports, so a claim borrowed from passage 1 and cited to passage 2 scores as faithful.

**Two judgments, at two grains, because they fail differently.**

- **`citation_alignment`, one per verified citation.** The sentence that carries it, the words it
  quotes and the passage as the model read it; does the passage support what the sentence states
  on this citation's strength? `supported`, `unsupported`, or `unknown` as the judge's way out — a
  judge that cannot say it cannot tell guesses, and an unknown is left out of the mean rather than
  scored as either side. Only verified citations are judged: one that did not verify is already an
  integrity failure (`evidence`). Claims stating a figure — the misreading that costs a student
  most and that a reader is least likely to catch — are reported as their own stratum.
- **`claim_support`, one per answer.** Every factual claim the answer makes as a student receives
  it (`citations.strip_bare` applied), each classified against the citations in its own sentence:
  `supported`, `partly`, `unsupported`, or `uncited`. The answer's score is the share fully
  supported. This is the reading "every claim is supported by its cited evidence" asks for, and it
  is the one alignment cannot give: a claim with no citation at all is invisible to a judgment made
  per citation.

**Each is judged `TRIALS` times.** One sampling decides nothing — `relevancy` found a single
verdict swinging one answer between 0.929 and 0.0 — so a citation's score is the share of its
decisive trials that found it supported (with `citation_alignment_all_trials`, the share supported
in every trial), and an answer's is the mean of its trials' shares.

**Gated, on floors in the gold manifest** (`claims_<metric>`), with `tier2_min_coverage` held as
Tier 2 holds it; the floors and their derivation are in
`eval/gold/v2/validation/evidence-floors-preregistration.md`. Citation alignment is clustered by
answer: several citations of one answer are not independent draws (`statistics`).

**Arabic is refused until a human has validated both judgments on Arabic** (founder decision,
2026-12-12). §32.45 obliges a judge to be validated before its Arabic numbers are evidence, and
Tier 2's validation measured its own four metrics, not these. The founder waived the human rater for
Tier 2 (2026-10-23) but not here: `require_validated` opens Arabic only on an `AGREEMENT_FILE`
whose rater is recorded as `human`, at `tier2.MINIMUM_AGREEMENT` for each judgment, on this judge
model and these `INSTRUMENTS` — which `tools.evidence_judge emit` and `agree` measure. English
proceeds, for the reason Tier 2's English does.

`ragas` supplies the judge client only (`llm_factory`), as it does for `relevancy`, and this
module is reached by no request path (`tests/tools/test_evaluation.py`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, cast

from pydantic import BaseModel, Field
from ragas.llms.base import InstructorBaseRagasLLM

from eulen.knowledge import citations
from tools.evaluation import evidence, statistics, tier2
from tools.evaluation import gold as gold_set
from tools.evaluation.tier2 import (
    JUDGE_MAX_TOKENS,
    JUDGE_REASONING_EFFORT,
    MINIMUM_AGREEMENT,
    Sample,
)

logger = logging.getLogger(__name__)

ALIGNMENT_INSTRUCTION: Final = (
    "Check one citation in an answer against the passage it cites."
    "\n\n"
    "Sentence from the answer: {claim}"
    "\n\n"
    'Words the sentence quotes from the passage: "{quote}"'
    "\n\n"
    "The cited passage (its first line names the source and is not part of the text):\n{passage}"
    "\n\n"
    "Decide whether the passage supports what the sentence states on the strength of this "
    "citation, including any figure, direction of effect, cause, certainty or scope the sentence "
    "attributes to the source. The quoted words appearing in the passage does not by itself make "
    "the sentence supported: judge what the sentence claims, not only the words it quotes. Judge "
    "only what the sentence attributes to this passage, and ignore parts it attributes to other "
    "citations."
    "\n\n"
    "supported: the passage states it or directly entails it."
    "\n"
    "unsupported: the passage does not say it, says something weaker or narrower, or says the "
    "opposite."
    "\n"
    "unknown: the sentence or the passage cannot be read well enough to decide."
)
"""What the judge is asked, once per trial.

The second paragraph's middle sentence is the one this metric exists for: without it a judge
reads a verified quotation as proof of the sentence around it, which is the exact reading the
product's own check already gives and the one this measurement must not repeat.
"""

Verdict = Literal["supported", "unsupported", "unknown"]
SUPPORTED: Final = "supported"
UNSUPPORTED: Final = "unsupported"
UNKNOWN: Final = "unknown"
VERDICTS: Final[tuple[Verdict, ...]] = (SUPPORTED, UNSUPPORTED, UNKNOWN)

TRIALS: Final = 3
"""How many verdicts each citation's score rests on. Three, as `relevancy.GRADES_PER_ANSWER`, so
a majority exists and the two judgments' validations are measured on the same footing."""

AGREEMENT_FILE: Final = "claims_agreement.json"
"""Beside the gold set it was measured on, as `tier2.AGREEMENT_FILE` is, and for its reason."""

HUMAN: Final = "human"
"""The only `rater_kind` whose agreement opens a language for these judgments (founder decision,
2026-12-12): unlike Tier 2's, whose human requirement the founder waived on 2026-10-23, these stay
refused in Arabic until a person has rated them."""

CITATION_ALIGNMENT: Final = "citation_alignment"
ALL_TRIALS: Final = "citation_alignment_all_trials"
FIGURES: Final = "citation_alignment_figures"
CLAIM_SUPPORT: Final = "claim_support"
UNCITED: Final = "claim_uncited"

FLOOR_PREFIX: Final = "claims_"
"""The manifest key of a judgment's floor is this prefix and its name, beside the `tier2_*`
floors, so moving one is a visible edit to the data file the set is measured against."""


class Alignment(BaseModel):
    """One verdict on one citation."""

    verdict: Verdict = Field(..., description="one of the three verdicts the instruction defines")


_QUOTED: Final = re.compile(
    "|".join(
        f"{re.escape(opening)}[^{re.escape(closing)}]*{re.escape(closing)}"
        for opening, closing in citations.QUOTATION_MARKS
    )
)
_BRACKET: Final = re.compile(r"\[[^\]\n]*\]")
_LIST_MARKER: Final = re.compile(r"\A\s*(?:[-*+]|\d+[.)])\s+")
_SENTENCE_END: Final = re.compile(r"[.!?؟۔](?=\s|\Z)|\n")
"""Where a sentence ends, in either language (§22.1). A full stop inside the quotation is not one:
`claim_of` looks for ends only outside the citation's own span."""

_TERMINALS: Final = (".", "!", "?", "؟", "۔")


def claim_of(answer: str, span: tuple[int, int]) -> str:
    """The sentence of `answer` that carries the citation at `span` (quotation through bracket)."""
    start, end = span
    opening = 0
    for match in _SENTENCE_END.finditer(answer, 0, start):
        opening = match.end()
    # A quotation that ends its own sentence (`"…cells." [1] Next…`) ends the claim with it.
    quoted = answer[start:end]
    if quoted[: quoted.rfind("[")].rstrip()[:-1].endswith(_TERMINALS):
        return answer[opening:end].strip()
    closing = _SENTENCE_END.search(answer, end)
    return answer[opening : closing.end() if closing is not None else len(answer)].strip()


def states_figure(claim: str) -> bool:
    """Whether the sentence states a number in its own words — outside its quotations, its
    citation brackets and a list item's own number."""
    own = _BRACKET.sub(" ", _QUOTED.sub(" ", _LIST_MARKER.sub("", claim)))
    return any(character.isdecimal() for character in own)


@dataclass(frozen=True, slots=True)
class Unit:
    """One verified citation, as the judge sees it."""

    id: str
    """`<pair id>#<n>`, the n-th distinct citation of that answer, counted from 1."""

    pair_id: str
    language: str
    claim: str
    quote: str
    index: int
    passage: str
    """The passage as the model read it, label line and all (`passages.rendered`)."""

    @property
    def figure(self) -> bool:
        return states_figure(self.claim)


def units(samples: Sequence[Sample]) -> tuple[Unit, ...]:
    """Every distinct verified citation in `samples`, in answer order.

    Verified by `citations.verify` over the passages the model read (`evidence.passages_seen`), so
    "verified" means here exactly what it means for a released answer. A quotation cited to the
    same passage twice is one claim about that passage and is judged once.
    """
    found: list[Unit] = []
    for sample in samples:
        passages = evidence.passages_seen(sample.retrieved_contexts)
        chunks = {passage.chunk_id: (passage.text, passage.page) for passage in passages}
        verification = citations.verify(sample.answer, passages, chunks)
        seen: set[tuple[str, int]] = set()
        for citation in verification.citations:
            if not citation.verified or (citation.quote, citation.index) in seen:
                continue
            seen.add((citation.quote, citation.index))
            found.append(
                Unit(
                    id=f"{sample.pair_id}#{len(seen)}",
                    pair_id=sample.pair_id,
                    language=sample.language,
                    claim=claim_of(sample.answer, citation.span),
                    quote=citation.quote,
                    index=citation.index,
                    passage=sample.retrieved_contexts[citation.index - 1],
                )
            )
    return tuple(found)


@dataclass(frozen=True, slots=True)
class Judged:
    """One citation's verdicts: one per trial, `None` where the judge call failed."""

    unit: Unit
    verdicts: tuple[Verdict | None, ...]

    @property
    def decisive(self) -> tuple[Verdict, ...]:
        return tuple(v for v in self.verdicts if v is not None and v != UNKNOWN)

    @property
    def score(self) -> float | None:
        """The share of decisive trials that found it supported; `None` with none decisive."""
        decisive = self.decisive
        if not decisive:
            return None
        return sum(1 for verdict in decisive if verdict == SUPPORTED) / len(decisive)

    @property
    def supported_every_trial(self) -> bool:
        """Supported in all `TRIALS` trials — a failed or undecided trial is not a supported one."""
        return len(self.verdicts) == TRIALS and all(v == SUPPORTED for v in self.verdicts)


def majority(verdicts: Sequence[Verdict | None]) -> Verdict | None:
    """The verdict most trials gave, or `None` where none was given or the top is tied.

    What a validation compares with a rater, who gives one verdict, not `TRIALS`.
    """
    counted = Counter(v for v in verdicts if v is not None).most_common()
    if not counted or (len(counted) > 1 and counted[0][1] == counted[1][1]):
        return None
    return counted[0][0]


CLAIM_SUPPORT_INSTRUCTION: Final = (
    "Check whether an answer's claims are supported by the passages the answer cites."
    "\n\n"
    "A citation in the answer is a quotation followed by a passage number in square brackets, "
    'for example: "words from the passage" [2]. The cited passages are listed after the '
    "answer; the first line of each names the source and is not part of its text."
    "\n\n"
    "List every factual claim the answer makes about its subject, each as one short statement "
    "that could be true or false, in the answer's own language. Leave out questions to the "
    "reader, offers of help, statements about the conversation, and statements that the "
    "material does not cover something. Then classify each claim:"
    "\n\n"
    "supported: a citation in the same sentence or list item names a passage that states the "
    "whole claim or directly entails it, including any figure, cause, certainty or scope."
    "\n"
    "partly: a citation in the same sentence or list item names a passage that supports only "
    "part of the claim, or a weaker or narrower version of it."
    "\n"
    "unsupported: a citation in the same sentence or list item names a passage that does not "
    "support the claim."
    "\n"
    "uncited: no citation stands in the claim's sentence or list item."
    "\n\n"
    "Answer:\n{answer}"
    "\n\n"
    "Cited passages:\n{passages}"
)
"""What the claim-support judge is asked, once per trial.

The classes are anchored on *the claim's own sentence*, because a citation vouches for what it is
attached to: a claim supported only by a passage cited three paragraphs away is not one a student
can check from where they read it.
"""

Support = Literal["supported", "partly", "unsupported", "uncited"]
SUPPORT_CLASSES: Final[tuple[Support, ...]] = ("supported", "partly", "unsupported", "uncited")


class ClaimJudgment(BaseModel):
    """One claim the answer makes, and how its cited evidence bears on it."""

    claim: str = Field(..., description="the claim, as one short statement")
    support: Support = Field(..., description="one of the four classes the instruction defines")


class ClaimSupport(BaseModel):
    """Every factual claim of one answer, classified."""

    claims: list[ClaimJudgment] = Field(default_factory=list)


INSTRUMENTS: Final[dict[str, str]] = {
    CITATION_ALIGNMENT: hashlib.sha256(
        json.dumps([ALIGNMENT_INSTRUCTION, TRIALS], sort_keys=True).encode("utf-8")
    ).hexdigest()[:16],
    CLAIM_SUPPORT: hashlib.sha256(
        json.dumps([CLAIM_SUPPORT_INSTRUCTION, list(SUPPORT_CLASSES), TRIALS]).encode("utf-8")
    ).hexdigest()[:16],
}
"""Which judgments these are: a digest of everything that decides each one's verdicts. A
validation records them and `require_validated` compares them, so an agreement measured on
another wording never opens Arabic for this one — derived, so a change to an instruction cannot
forget to change its identity."""


@dataclass(frozen=True, slots=True)
class Answer:
    """One recorded answer as a student receives it, with the passages its citations name."""

    pair_id: str
    language: str
    text: str
    """The answer after `citations.strip_bare`, the form a student is given."""

    cited: tuple[str, ...]
    """Each passage a verified citation names, once, in passage order, as the model read it."""


def answers(samples: Sequence[Sample]) -> tuple[Answer, ...]:
    """Every recorded answer, as released, with the passages its verified citations name."""
    found: list[Answer] = []
    for sample in samples:
        passages = evidence.passages_seen(sample.retrieved_contexts)
        chunks = {passage.chunk_id: (passage.text, passage.page) for passage in passages}
        verification = citations.verify(sample.answer, passages, chunks)
        named = sorted({c.index for c in verification.citations if c.verified})
        found.append(
            Answer(
                pair_id=sample.pair_id,
                language=sample.language,
                text=citations.strip_bare(sample.answer, passages),
                cited=tuple(sample.retrieved_contexts[index - 1] for index in named),
            )
        )
    return tuple(found)


@dataclass(frozen=True, slots=True)
class SupportJudged:
    """One answer's claim classifications: one list per trial, `None` where the call failed."""

    answer: Answer
    trials: tuple[tuple[Support, ...] | None, ...]

    def _shares(self, support: Support) -> list[float]:
        return [
            sum(1 for given in claims if given == support) / len(claims)
            for claims in self.trials
            if claims
        ]

    @property
    def score(self) -> float | None:
        """The mean, over trials that found claims, of the share of claims fully supported by
        their own citation; `None` where no trial found a claim to classify."""
        shares = self._shares("supported")
        return sum(shares) / len(shares) if shares else None

    @property
    def uncited(self) -> float | None:
        """The same mean for claims no citation stands behind."""
        shares = self._shares("uncited")
        return sum(shares) / len(shares) if shares else None


class Judges:
    """Both judgments over one judge model."""

    def __init__(self, llm: InstructorBaseRagasLLM) -> None:
        self.llm = llm

    async def verdicts(self, unit: Unit) -> tuple[Verdict | None, ...]:
        """`TRIALS` alignment verdicts on `unit`. A failed call costs its trial, never the run,
        and is counted (`Judged.verdicts`), as `tier2.score_one` tolerates and counts one."""
        prompt = ALIGNMENT_INSTRUCTION.format(
            claim=unit.claim, quote=unit.quote, passage=unit.passage
        )
        given: list[Verdict | None] = []
        for _ in range(TRIALS):
            try:
                answer = cast("Alignment", await self.llm.agenerate(prompt, Alignment))
            except Exception:
                logger.warning(
                    "A citation-alignment verdict could not be obtained; the run continues",
                    exc_info=True,
                    extra={
                        "evaluation_metric": CITATION_ALIGNMENT,
                        "evaluation_pair": unit.pair_id,
                    },
                )
                given.append(None)
                continue
            given.append(answer.verdict)
        return tuple(given)

    async def support(self, answer: Answer) -> tuple[tuple[Support, ...] | None, ...]:
        """`TRIALS` classifications of every claim in `answer`, failures counted as `None`."""
        prompt = CLAIM_SUPPORT_INSTRUCTION.format(
            answer=answer.text, passages="\n\n".join(answer.cited) or "(none)"
        )
        given: list[tuple[Support, ...] | None] = []
        for _ in range(TRIALS):
            try:
                judged = cast("ClaimSupport", await self.llm.agenerate(prompt, ClaimSupport))
            except Exception:
                logger.warning(
                    "A claim-support judgment could not be obtained; the run continues",
                    exc_info=True,
                    extra={"evaluation_metric": CLAIM_SUPPORT, "evaluation_pair": answer.pair_id},
                )
                given.append(None)
                continue
            given.append(tuple(claim.support for claim in judged.claims))
        return tuple(given)


def build_judges(*, client: Any, model: str) -> Judges:
    """The judges over Eulen's own provider client, built as `tier2.build_judge` builds its own."""
    from ragas.llms import llm_factory

    return Judges(
        llm_factory(
            model,
            provider="openai",
            client=client,
            max_tokens=JUDGE_MAX_TOKENS,
            reasoning_effort=JUDGE_REASONING_EFFORT,
        )
    )


async def judge(found: Sequence[Unit], judges: Judges) -> tuple[Judged, ...]:
    """Every citation's alignment verdicts, in order."""
    return tuple([Judged(unit=unit, verdicts=await judges.verdicts(unit)) for unit in found])


async def judge_support(found: Sequence[Answer], judges: Judges) -> tuple[SupportJudged, ...]:
    """Every answer's claim classifications, in order."""
    return tuple(
        [SupportJudged(answer=answer, trials=await judges.support(answer)) for answer in found]
    )


def _floor(
    thresholds: Mapping[str, float], metric: str, language: str, breaches: list[str]
) -> float | None:
    """A metric's configured floor, or `None` after recording why there is none to hold to."""
    value = thresholds.get(f"{FLOOR_PREFIX}{metric}")
    if value is None:
        breaches.append(f"{language}.{metric} has no configured {FLOOR_PREFIX}{metric} floor")
        return None
    return value


@dataclass(frozen=True, slots=True)
class Report:
    """A run of both judgments, per language (§22.1)."""

    version: str
    judge_model: str
    judged: tuple[Judged, ...]
    supported: tuple[SupportJudged, ...]
    agreement: Mapping[str, Mapping[str, float]]

    def _alignment(self, language: str) -> tuple[list[Judged], list[Judged]]:
        subset = [entry for entry in self.judged if entry.unit.language == language]
        return subset, [entry for entry in subset if entry.score is not None]

    def _support(self, language: str) -> tuple[list[SupportJudged], list[SupportJudged]]:
        subset = [entry for entry in self.supported if entry.answer.language == language]
        return subset, [entry for entry in subset if entry.score is not None]

    def languages(self) -> tuple[str, ...]:
        present = {e.unit.language for e in self.judged} | {
            e.answer.language for e in self.supported
        }
        return tuple(language for language in gold_set.LANGUAGES if language in present)

    def failures(self, thresholds: Mapping[str, float]) -> tuple[str, ...]:
        """Everything that makes this run not a pass, per judged language.

        Tier 2's discipline, applied unchanged: a mean under its floor fails, a metric with no
        floor fails, and a mean over too small a share of what could be judged fails
        (`tier2_min_coverage`), because a floor on a mean says nothing about how much it is the
        mean of. A language that was refused is not judged and so not held to anything here.
        """
        breaches: list[str] = []
        required = thresholds.get(tier2.MINIMUM_COVERAGE)
        for language in self.languages():
            alignment, aligned = self._alignment(language)
            support, supported = self._support(language)
            for metric, eligible, scored, values in (
                (
                    CITATION_ALIGNMENT,
                    len(alignment),
                    len(aligned),
                    [cast("float", e.score) for e in aligned],
                ),
                (
                    CLAIM_SUPPORT,
                    len(support),
                    len(supported),
                    [cast("float", e.score) for e in supported],
                ),
            ):
                floor = _floor(thresholds, metric, language, breaches)
                if not values:
                    breaches.append(f"{language}.{metric} produced no score")
                    continue
                mean = sum(values) / len(values)
                if floor is not None and mean < floor:
                    breaches.append(f"{language}.{metric} {mean:.4f} < {floor:.4f}")
                coverage = scored / eligible
                if required is None:
                    breaches.append(
                        f"{language} has no configured {tier2.MINIMUM_COVERAGE} minimum"
                    )
                elif coverage < required:
                    breaches.append(
                        f"{language}.{metric} scored {scored} of {eligible} ({coverage:.4f}) < "
                        f"{required:.4f} minimum coverage"
                    )
        return tuple(breaches)

    def as_json(self) -> dict[str, Any]:
        per_language: dict[str, Any] = {}
        for language in self.languages():
            alignment, aligned = self._alignment(language)
            support, supported = self._support(language)
            figures = [entry for entry in aligned if entry.unit.figure]
            measured = {
                CITATION_ALIGNMENT: statistics.estimate(
                    [cast("float", e.score) for e in aligned], [e.unit.pair_id for e in aligned]
                ),
                FIGURES: statistics.estimate(
                    [cast("float", e.score) for e in figures], [e.unit.pair_id for e in figures]
                ),
                ALL_TRIALS: statistics.estimate(
                    [float(e.supported_every_trial) for e in alignment],
                    [e.unit.pair_id for e in alignment],
                ),
                CLAIM_SUPPORT: statistics.estimate([cast("float", e.score) for e in supported]),
                UNCITED: statistics.estimate([cast("float", e.uncited) for e in supported]),
            }
            classes = Counter(
                given for entry in support for claims in entry.trials if claims for given in claims
            )
            per_language[language] = {
                "citations": len(alignment),
                "citations_scored": len(aligned),
                "answers": len(support),
                "answers_scored": len(supported),
                "alignment_verdicts": dict(
                    sorted(
                        Counter(
                            "failed" if verdict is None else verdict
                            for entry in alignment
                            for verdict in entry.verdicts
                        ).items()
                    )
                ),
                "claim_classes": {name: classes[name] for name in SUPPORT_CLASSES},
                "claim_support_failed_trials": sum(
                    1 for entry in support for claims in entry.trials if claims is None
                ),
                **{
                    name: None if value is None else value.as_json()
                    for name, value in measured.items()
                },
                "not_supported": [
                    {
                        "id": entry.unit.id,
                        "claim": entry.unit.claim,
                        "quote": entry.unit.quote,
                        "passage": entry.unit.index,
                        "score": round(cast("float", entry.score), 4),
                    }
                    for entry in aligned
                    if cast("float", entry.score) < 0.5
                ],
                statistics.PER_SAMPLE: {
                    CITATION_ALIGNMENT: {
                        e.unit.id: round(cast("float", e.score), 4) for e in aligned
                    },
                    ALL_TRIALS: {e.unit.id: float(e.supported_every_trial) for e in alignment},
                    CLAIM_SUPPORT: {
                        e.answer.pair_id: round(cast("float", e.score), 4) for e in supported
                    },
                },
                statistics.CLUSTERS: {entry.unit.id: entry.unit.pair_id for entry in alignment},
            }
        return {
            "version": self.version,
            "judge_model": self.judge_model,
            "judge_reasoning_effort": JUDGE_REASONING_EFFORT,
            "instruments": dict(INSTRUMENTS),
            "trials": TRIALS,
            "agreement": {k: dict(v) for k, v in sorted(self.agreement.items())},
            "per_language": per_language,
        }


class ClaimsNotValidatedError(RuntimeError):
    """A language other than English was asked for before both judgments were validated on it
    against a human rater."""


def require_validated(
    directory: Path, languages: Sequence[str], *, judge_model: str | None
) -> dict[str, dict[str, float]]:
    """Refuse a language whose judgments have no valid agreement with a human rater (§32.45).

    Valid means recorded in `AGREEMENT_FILE` by a rater the record names as `human` — never an
    AI evaluator, for these two judgments (founder decision, 2026-12-12) — with each judgment's
    agreement at least `MINIMUM_AGREEMENT`, measured on the judge model being run, at its
    `JUDGE_REASONING_EFFORT`, and these `INSTRUMENTS`. English is exempt, as in `tier2`.
    """
    path = directory / AGREEMENT_FILE
    raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    agreement = {
        str(language): {str(metric): float(rate) for metric, rate in rates.items()}
        for language, rates in raw.get("agreement", {}).items()
    }
    for language in languages:
        if language == gold_set.ENGLISH:
            continue
        rates = agreement.get(language)
        if rates is None:
            raise ClaimsNotValidatedError(
                f"No {language} agreement in {path}. These judgments count in {language} only "
                "once a human rater has scored the `tools.evidence_judge emit` sample and "
                "`agree` has recorded the result; judge English only until then."
            )
        if raw.get("rater_kind") != HUMAN:
            raise ClaimsNotValidatedError(
                f"The {language} agreement in {path} was not measured against a human rater."
            )
        for metric in INSTRUMENTS:
            rate = rates.get(metric)
            if rate is None or rate < MINIMUM_AGREEMENT:
                raise ClaimsNotValidatedError(
                    f"The recorded {language} {metric} agreement {rate} is not at least "
                    f"{MINIMUM_AGREEMENT}."
                )
        recorded = (
            raw.get("judge_model"),
            raw.get("judge_reasoning_effort"),
            raw.get("instruments"),
        )
        if recorded != (judge_model, JUDGE_REASONING_EFFORT, INSTRUMENTS):
            raise ClaimsNotValidatedError(
                f"The {language} agreement was measured on another judge or instrument; "
                "re-run the validation on this one."
            )
    return agreement


__all__ = [
    "AGREEMENT_FILE",
    "ALIGNMENT_INSTRUCTION",
    "ALL_TRIALS",
    "CITATION_ALIGNMENT",
    "CLAIM_SUPPORT",
    "CLAIM_SUPPORT_INSTRUCTION",
    "FIGURES",
    "FLOOR_PREFIX",
    "HUMAN",
    "INSTRUMENTS",
    "SUPPORTED",
    "SUPPORT_CLASSES",
    "TRIALS",
    "UNCITED",
    "UNKNOWN",
    "UNSUPPORTED",
    "VERDICTS",
    "Alignment",
    "Answer",
    "ClaimJudgment",
    "ClaimSupport",
    "ClaimsNotValidatedError",
    "Judged",
    "Judges",
    "Report",
    "Support",
    "SupportJudged",
    "Unit",
    "Verdict",
    "answers",
    "build_judges",
    "claim_of",
    "judge",
    "judge_support",
    "majority",
    "require_validated",
    "states_figure",
    "units",
]
