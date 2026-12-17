"""What an answer's evidence actually is, checked in code — Tier 1's audit of the answers (§10.12,
§10.13).

**Tier 1 scores retrieval; Tier 2 asks a judge about answers; nothing checked answers in code.**
§10.12's guarantee runs at the moment an answer is released, and Tier 2 then judges the answers a
generation pass recorded. Between the two, nothing re-established that the recorded answers keep
the guarantee — that every quotation they cite is in the passage it names and no number points
at a passage that was not there — or measured them against the gold set's own ground truth. Both
are questions code can answer exactly, so neither belongs to a judge (`EULEN_UX_BLUEPRINT.md`
§6.2; the deterministic grader wherever one exists).

**The product's checks, not a copy of them.** Each answer is verified by `citations.verify` — the
function that verifies a student's answer — against the passages *as the model read them*, which
`gold_answers` records label line and all (`passages.rendered`). A second parser here would be a
second definition of "verified", and the one that drifted would be the one nobody tested.

What it measures, per language (§22.1):

- `citation_integrity` — **gated, at 1.0.** A released quotation not in its passage, a page it
  is not on, a number naming no passage, a marker nothing can read: §10.12's guarantee failing
  after release.
- `unverifiable_attributions` — numbers no verified quotation carries, which the product strips
  before release (`citations.strip_bare`); a record that still holds them predates that rule.
- `reference_retrieved` — retrieval that never put the gold supporting quote in front of the
  model.
- `reference_cited` — of those, an answer that had the ground-truth evidence and did not rest a
  verified citation on it: the omission a judge reading only the answer cannot see.

**Two are gated.** Integrity's floor is not a choice: §10.12 says a failing citation never
reaches a student; a released answer that holds one is that sentence being false, so the gate is
every citation verified and the breach names the answers. `reference_cited` is held to
`evidence_reference_cited` in the gold manifest — whether an answer that was given the passage
the question is about cited *that* passage rather than resting on another — and its breach names
every answer that did not, so a reader can open each one. The derivation of that floor is in
`eval/gold/v2/validation/evidence-floors-preregistration.md`. The other two are reported with
their standard errors (`statistics`): `reference_retrieved` is retrieval's measure, which Tier 1
already gates as recall, and `unverifiable_attributions` is a count of what the product strips.

**Zero inference, so it runs with Tier 1 on every merge.** The audit reads a committed file and
calls nothing, which is the property that lets a check gate merges at all (§32.45).
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from eulen.knowledge import citations
from eulen.knowledge import text as text_tools
from eulen.knowledge.passages import Passage
from tools.evaluation import gold as gold_set
from tools.evaluation import statistics
from tools.evaluation.tier2 import Sample

CITATION_INTEGRITY: Final = "citation_integrity"
REFERENCE_RETRIEVED: Final = "reference_retrieved"
REFERENCE_CITED: Final = "reference_cited"
FLOOR_PREFIX: Final = "evidence_"
"""The manifest key of an audited measure's floor is this prefix and its name, beside Tier 1's."""

_LABEL: Final = re.compile(r"\A\((?P<index>\d+)\) (?P<disclosure>.*?) — (?P<where>[^\n]*)\n")
"""The line `passages.rendered` puts above a passage: `(2) course material — Title, p. 14`."""

_PAGE: Final = re.compile(r", p\. (?P<page>\d+)\Z")

_CITATION_OPENING: Final = re.compile(r"\[\s*\d")
"""The opening of a numeric bracket. `strip_bare` removes whole markers and nothing else, so the
openings it removes are the markers it removes."""


class EvidenceRecordError(ValueError):
    """A recorded context does not say which passage it is. The audit cannot attribute a citation
    to it, so the record is refused rather than guessed at."""


def passages_seen(contexts: Sequence[str]) -> tuple[Passage, ...]:
    """The numbered passages one answer was written from, rebuilt from the recorded contexts.

    A context `gold_answers` recorded carries the label line the model read above the passage;
    one recorded before it did (the 2026-10-21 generation and earlier) is passage text alone and
    is numbered by its position, which is how it was cited. A label whose number is not its
    position is refused: it would attribute every citation in the answer to the wrong passage.
    """
    passages: list[Passage] = []
    for position, context in enumerate(contexts, start=1):
        label = _LABEL.match(context)
        title, page, disclosure, body = "", None, "", context
        if label is not None:
            if int(label.group("index")) != position:
                raise EvidenceRecordError(
                    f"context {position} is labelled passage {label.group('index')}"
                )
            disclosure = label.group("disclosure")
            where = label.group("where")
            found = _PAGE.search(where)
            if found is not None:
                page = int(found.group("page"))
                where = where[: found.start()]
            title, body = where, context[label.end() :]
        passages.append(
            Passage(
                chunk_id=uuid.uuid5(uuid.NAMESPACE_URL, f"eulen-evidence:{position}:{body}"),
                document_id=uuid.uuid5(uuid.NAMESPACE_URL, f"eulen-evidence-document:{title}"),
                document_title=title,
                text=body,
                disclosure=disclosure,
                score=0.0,
                page=page,
            )
        )
    return tuple(passages)


@dataclass(frozen=True, slots=True)
class AnswerAudit:
    """One recorded answer, its citations verified and its evidence measured against the gold."""

    pair_id: str
    language: str
    verdicts: Counter[str]
    """How many of the answer's citations ended in each `citations.Verdict`."""

    unverifiable_attributions: int
    reference_retrieved: bool
    reference_cited: bool

    @property
    def citations(self) -> int:
        return sum(self.verdicts.values())

    @property
    def violations(self) -> int:
        return self.citations - self.verdicts[citations.Verdict.VERIFIED.value]


def audit_answer(sample: Sample) -> AnswerAudit:
    """Verify one answer's citations and locate the gold evidence among its passages.

    The gold supporting quote is a verbatim span of the pair's relevant chunk (§10.13), so it is
    found by the same comparison the citation check uses (`text.contains`), never by similarity.
    """
    passages = passages_seen(sample.retrieved_contexts)
    chunks = {passage.chunk_id: (passage.text, passage.page) for passage in passages}
    verification = citations.verify(sample.answer, passages, chunks)
    holding = {
        position
        for position, passage in enumerate(passages, start=1)
        if text_tools.contains(passage.text, sample.reference) >= 0
    }
    released = citations.strip_bare(sample.answer, passages)
    return AnswerAudit(
        pair_id=sample.pair_id,
        language=sample.language,
        verdicts=Counter(citation.verdict.value for citation in verification.citations),
        unverifiable_attributions=len(_CITATION_OPENING.findall(sample.answer))
        - len(_CITATION_OPENING.findall(released)),
        reference_retrieved=bool(holding),
        reference_cited=any(
            citation.verified and citation.index in holding for citation in verification.citations
        ),
    )


@dataclass(frozen=True, slots=True)
class Report:
    """Every audited answer, summarised per language."""

    audits: tuple[AnswerAudit, ...]

    def _language(self, language: str) -> tuple[AnswerAudit, ...]:
        return tuple(audit for audit in self.audits if audit.language == language)

    def failures(self, thresholds: Mapping[str, float]) -> tuple[str, ...]:
        """Each answer whose released citations do not all verify, and each language whose
        answers cited the gold passage too rarely when they had it, naming the answers."""
        breaches: list[str] = []
        floor = thresholds.get(f"{FLOOR_PREFIX}{REFERENCE_CITED}")
        if floor is None:
            breaches.append(f"no {FLOOR_PREFIX}{REFERENCE_CITED} floor is configured")
        for language in gold_set.LANGUAGES:
            retrieved = [audit for audit in self._language(language) if audit.reference_retrieved]
            if floor is not None and retrieved:
                missed = [audit.pair_id for audit in retrieved if not audit.reference_cited]
                rate = 1 - len(missed) / len(retrieved)
                if rate < floor:
                    breaches.append(
                        f"{language}.{REFERENCE_CITED} {rate:.4f} < {floor:.4f}: "
                        f"{len(missed)} of {len(retrieved)} answers given the gold passage did "
                        f"not cite it ({', '.join(missed)})"
                    )
            failing = [audit for audit in self._language(language) if audit.violations]
            if failing:
                named = ", ".join(
                    f"{audit.pair_id} ({audit.violations} of {audit.citations})"
                    for audit in failing
                )
                breaches.append(
                    f"{language}.{CITATION_INTEGRITY}: released citations that do not verify "
                    f"in {named}"
                )
        return tuple(breaches)

    def as_json(self) -> dict[str, Any]:
        per_language: dict[str, Any] = {}
        for language in gold_set.LANGUAGES:
            audits = self._language(language)
            integrity: list[float] = []
            answers: list[str] = []
            verdicts: Counter[str] = Counter()
            for audit in audits:
                verdicts.update(audit.verdicts)
                for verdict, count in audit.verdicts.items():
                    passed = 1.0 if verdict == citations.Verdict.VERIFIED.value else 0.0
                    integrity.extend([passed] * count)
                    answers.extend([audit.pair_id] * count)
            retrieved = [audit for audit in audits if audit.reference_retrieved]
            measures = {
                CITATION_INTEGRITY: statistics.estimate(integrity, answers),
                REFERENCE_RETRIEVED: statistics.estimate(
                    [float(audit.reference_retrieved) for audit in audits]
                ),
                REFERENCE_CITED: statistics.estimate(
                    [float(audit.reference_cited) for audit in retrieved]
                ),
            }
            per_language[language] = {
                "answers": len(audits),
                "citations": len(integrity),
                "verdicts": dict(sorted(verdicts.items())),
                "unverifiable_attributions": sum(a.unverifiable_attributions for a in audits),
                "reference_not_cited": [a.pair_id for a in retrieved if not a.reference_cited],
                "answers_with_unverifiable_attributions": sum(
                    1 for audit in audits if audit.unverifiable_attributions
                ),
                **{
                    name: None if measured is None else measured.as_json()
                    for name, measured in measures.items()
                },
            }
        return {"per_language": per_language}


def audit(samples: Sequence[Sample]) -> Report:
    """Audit every recorded answer."""
    return Report(audits=tuple(audit_answer(sample) for sample in samples))


__all__ = [
    "CITATION_INTEGRITY",
    "FLOOR_PREFIX",
    "REFERENCE_CITED",
    "REFERENCE_RETRIEVED",
    "AnswerAudit",
    "EvidenceRecordError",
    "Report",
    "audit",
    "audit_answer",
    "passages_seen",
]
