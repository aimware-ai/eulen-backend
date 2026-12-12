"""Whether what an answer says on a citation's strength is what the cited passage says (§10.12,
§10.13, §32.45).

**The one property of a citation no code in Eulen checks.** §10.12 proves a quotation is in the
passage it names and the page is the passage's own; `findings` says outright that "whether the
rest of the sentence is a fair reading is not something a comparison of strings can show". A
sentence can quote a passage exactly and still claim more than it says — a correlation reported
as a cause, "some participants" as "participants", a figure the passage never states — and every
check in the product passes it. Tier 2's faithfulness cannot see it either: it asks whether a
claim is supported by *any* retrieved passage, so a claim borrowed from passage 1 and cited to
passage 2 scores as faithful. This module asks the narrower question, once per citation.

**The unit is one verified citation and the sentence that carries it.** Only citations that
verified are judged — one that did not is already an integrity failure (`evidence`), and judging
its support would score a fabrication twice. Each is put to the judge as the sentence, the words
it quotes and the passage as the model read it, and the judge is told to weigh only what the
sentence attributes to this passage.

**Three verdicts, and the third is a way out.** `supported`, `unsupported`, or `unknown` where the
judge cannot read the sentence or the passage well enough to decide: a judge with no way to say
it cannot tell guesses, and a guess counted as a verdict is noise counted as signal. An unknown
is reported and left out of the mean, never scored as either side.

**Each citation is judged `TRIALS` times.** One sampling decides nothing — `relevancy` found a
single verdict swinging one answer between 0.929 and 0.0 — so a citation's score is the share of
its decisive trials that found it supported, and `citation_alignment_all_trials` is the share of
citations supported in every trial: the consistency a student relies on, which a mean of
majorities would hide.

**Clustered by answer.** Several citations of one answer are not independent draws, so the
standard error is the cluster-robust one over answers (`statistics`).

**Proportionate to what a citation risks.** A citation whose sentence states a figure — a dose, an
effect size, a year — is the kind whose misreading costs a student most and that a reader is
least likely to catch, so it is reported as its own stratum beside the whole.

**Arabic is refused until this judge is validated on Arabic** (§32.45's obligation, applied to a
new judgment). `tier2`'s validation measured *its* four metrics; it says nothing about this one.
`require_validated` refuses an Arabic run until `AGREEMENT_FILE` records an agreement of at least
`tier2.MINIMUM_AGREEMENT` for this judge model and this `INSTRUMENT`, which
`tools.citation_alignment` measures against a blind second rater. English proceeds, for the
reason Tier 2's English does.

**Reported, not gated.** No floor has been measured or decided for this metric. The first
measured run is the evidence a floor would be set from, and setting one is the founders' call.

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
from tools.evaluation import evidence, statistics
from tools.evaluation import gold as gold_set
from tools.evaluation.tier2 import JUDGE_MAX_TOKENS, MINIMUM_AGREEMENT, Sample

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

INSTRUMENT: Final = hashlib.sha256(
    json.dumps([ALIGNMENT_INSTRUCTION, TRIALS], sort_keys=True).encode("utf-8")
).hexdigest()[:16]
"""Which judgment this is: a digest of everything that decides a verdict. A validation records it
and `require_validated` compares it, so an agreement measured on another wording never opens
Arabic for this one — derived, so a change to the instruction cannot forget to change it."""

AGREEMENT_FILE: Final = "citation_alignment_agreement.json"
"""Beside the gold set it was measured on, as `tier2.AGREEMENT_FILE` is, and for its reason."""

METRIC: Final = "citation_alignment"
ALL_TRIALS: Final = "citation_alignment_all_trials"
FIGURES: Final = "citation_alignment_figures"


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


class AlignmentJudge:
    """Puts one citation to the judge model `TRIALS` times."""

    def __init__(self, llm: InstructorBaseRagasLLM) -> None:
        self.llm = llm

    async def verdicts(self, unit: Unit) -> tuple[Verdict | None, ...]:
        """`TRIALS` verdicts on `unit`. A failed call costs its trial, never the run, and is
        counted (`Judged.verdicts`), as `tier2.score_one` tolerates and counts one."""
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
                    extra={"evaluation_metric": METRIC, "evaluation_pair": unit.pair_id},
                )
                given.append(None)
                continue
            given.append(answer.verdict)
        return tuple(given)


def build_judge(*, client: Any, model: str) -> AlignmentJudge:
    """The judge over Eulen's own provider client, built as `tier2.build_judge` builds its own."""
    from ragas.llms import llm_factory

    return AlignmentJudge(
        llm_factory(model, provider="openai", client=client, max_tokens=JUDGE_MAX_TOKENS)
    )


async def judge(found: Sequence[Unit], alignment: AlignmentJudge) -> tuple[Judged, ...]:
    """Every unit's verdicts, in order."""
    return tuple([Judged(unit=unit, verdicts=await alignment.verdicts(unit)) for unit in found])


@dataclass(frozen=True, slots=True)
class Report:
    """A citation-alignment run, per language (§22.1)."""

    version: str
    judge_model: str
    judged: tuple[Judged, ...]
    agreement: Mapping[str, float]

    def as_json(self) -> dict[str, Any]:
        per_language: dict[str, Any] = {}
        for language in gold_set.LANGUAGES:
            subset = [entry for entry in self.judged if entry.unit.language == language]
            if not subset:
                continue
            scored = [entry for entry in subset if entry.score is not None]
            figures = [entry for entry in scored if entry.unit.figure]
            measured = {
                METRIC: statistics.estimate(
                    [cast("float", e.score) for e in scored], [e.unit.pair_id for e in scored]
                ),
                FIGURES: statistics.estimate(
                    [cast("float", e.score) for e in figures], [e.unit.pair_id for e in figures]
                ),
                ALL_TRIALS: statistics.estimate(
                    [float(e.supported_every_trial) for e in subset],
                    [e.unit.pair_id for e in subset],
                ),
            }
            per_language[language] = {
                "citations": len(subset),
                "answers": len({entry.unit.pair_id for entry in subset}),
                "scored": len(scored),
                "undecided": len(subset) - len(scored),
                "coverage": round(len(scored) / len(subset), 4),
                "verdicts": dict(
                    sorted(
                        Counter(
                            "failed" if verdict is None else verdict
                            for entry in subset
                            for verdict in entry.verdicts
                        ).items()
                    )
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
                    for entry in scored
                    if cast("float", entry.score) < 0.5
                ],
                statistics.PER_SAMPLE: {
                    METRIC: {e.unit.id: round(cast("float", e.score), 4) for e in scored},
                    ALL_TRIALS: {e.unit.id: float(e.supported_every_trial) for e in subset},
                },
                statistics.CLUSTERS: {entry.unit.id: entry.unit.pair_id for entry in subset},
            }
        return {
            "version": self.version,
            "judge_model": self.judge_model,
            "instrument": INSTRUMENT,
            "trials": TRIALS,
            "agreement": dict(sorted(self.agreement.items())),
            "floor": None,
            "per_language": per_language,
        }


class AlignmentNotValidatedError(RuntimeError):
    """A language other than English was asked for before this judge was validated on it."""


def require_validated(
    directory: Path, languages: Sequence[str], *, judge_model: str | None
) -> dict[str, float]:
    """Refuse a language whose citation-alignment judge has no valid agreement (§32.45).

    Valid means recorded in `AGREEMENT_FILE`, at least `MINIMUM_AGREEMENT`, and measured on the
    judge model being run with this `INSTRUMENT`. English is exempt, as in `tier2`.
    """
    path = directory / AGREEMENT_FILE
    raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    agreement = {str(k): float(v) for k, v in raw.get("agreement", {}).items()}
    for language in languages:
        if language == gold_set.ENGLISH:
            continue
        rate = agreement.get(language)
        if rate is None:
            raise AlignmentNotValidatedError(
                f"No {language} agreement in {path}. §32.45 requires a judge be validated "
                "against a second rater before its scores in this language are evidence: run "
                "`tools.citation_alignment emit` and `agree`, or judge English only."
            )
        if rate < MINIMUM_AGREEMENT:
            raise AlignmentNotValidatedError(
                f"The recorded {language} agreement {rate:.4f} is below {MINIMUM_AGREEMENT}."
            )
        recorded = (raw.get("judge_model"), raw.get("instrument"))
        if recorded != (judge_model, INSTRUMENT):
            raise AlignmentNotValidatedError(
                f"The {language} agreement was measured on {recorded}, not on "
                f"{(judge_model, INSTRUMENT)}; re-run the validation on this judge."
            )
    return agreement


__all__ = [
    "AGREEMENT_FILE",
    "ALIGNMENT_INSTRUCTION",
    "ALL_TRIALS",
    "FIGURES",
    "INSTRUMENT",
    "METRIC",
    "SUPPORTED",
    "TRIALS",
    "UNKNOWN",
    "UNSUPPORTED",
    "VERDICTS",
    "Alignment",
    "AlignmentJudge",
    "AlignmentNotValidatedError",
    "Judged",
    "Report",
    "Unit",
    "Verdict",
    "build_judge",
    "claim_of",
    "judge",
    "majority",
    "require_validated",
    "states_figure",
    "units",
]
