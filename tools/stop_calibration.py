"""§12.3 / §32.47: calibrating Deep Research's stop threshold, per language, on real corpora.

```
uv run python -m tools.stop_calibration --out eval/launch/stop_calibration.json
uv run python -m tools.stop_calibration --check
```

**Why this is a command and not a number somebody once chose.** §12.3 calls the stop
condition's threshold an "unvalidated default" and requires it to be calibrated on Eulen's own
corpora, separately per language. This is that measurement, and `--check` is what keeps it
true: it re-derives the whole record from the committed corpora and the current stop condition,
and fails if the record, the code or a default has moved without the others.

## Two scenarios, because one of them cannot see the signal that matters

The stop condition's consistency term asks whether **two or more independent sources** agree
on what the question asked. A scenario where a query has exactly one answering document can
never exercise it: no run ever reads two sources that agree, so the stop rates it reports are
a floor. Two scenarios are therefore replayed, and a threshold has to satisfy the tolerance on
**both**:

- **Single answer** (`eval/gold/v2`) — 211 title-as-query pairs, each with one relevant
  document. The hardest ordering there is, and the safety case: the run reads the documents
  most like the query, best first, with the one that answers it arriving last.
- **Multi-source** (`eval/stop/v1`) — 22 hand-curated queries, each answered by two or three
  of the gold corpus's real documents, complementary rather than overlapping. Here the run has
  read enough when it has read `min_sources` **distinct sources that answer part of the
  question** — what the consistency term means by "several sources agree" — which the
  single-answer scenario cannot express. Which documents those are is judged over the **whole**
  corpus (`tools/stop_annotation.py`) rather than assumed from the curation, because the corpus
  is dense and a run that read a genuinely relevant document the curation happened not to list
  must not be counted as having read nothing. The judge's verdicts and every disagreement with
  the curation are committed beside the queries (`eval/stop/v1/labels.json`).

## What is measured

The failure that matters is the **premature stop**: a run that decides it has read enough
*before it has read the sources that answer the question*, and writes its report without them.
The opposite failure — reading on after enough — costs credits, and every run is bounded by its
ceilings regardless; this one costs the student the answer. A run **stops prematurely** if the
stop condition is satisfied in a batch before the one the last answering document arrived in.

Each scenario's runs are built from real documents:

- the **query** is a pair's title (single answer) or a curated query (multi-source);
- the run reads documents in batches of one or two (a narrow search and a broad one), up to the
  batch ceiling;
- the **answering document(s)** first appear in the last batch of the run's reading, swept over
  every position, so a run that stops before it did read is counted whichever batch it was due;
- the rest are the query's **nearest neighbours in the corpus**, best match first. A stand-in
  retriever, deliberately simple and integer-valued (idf-weighted term overlap), so the record
  is identical on every platform; it is not the production ranker and does not claim to rank
  like it.

**The criterion** (founder decision, 2026-10-13): the smallest threshold, on a grid of 0.05, at
which at most 1 run in 400 stops prematurely — on both scenarios. The weights stay the formula's
(0.4 / 0.3 / 0.3) and the minimum sources and batches stay as configured; nothing else is tuned
to fit a language.

## The semantic arm, and why it is reported rather than adopted

An embedding-based signal is replayed over the same runs so that "semantic stopping is better"
is a measurement rather than an assumption: it scores each source by the cosine between the
query's embedding and the source's (the deployment's embedding model, `BAAI/bge-m3`, from the
committed `eval/stop/v1/vectors.json`), and stops when the mean of the run's best `min_sources`
similarities crosses a threshold. It is *not* wired into the product. The measurement is what
decides that: see `semantic` in the record.

## What this does not measure

- **Report quality.** Nothing here writes a report or judges one; a run that stopped in time is
  credited with having read the answer, not with having used it well.
- **A real run's reading order.** Both scenarios simulate it. The neighbours are read
  best-match first — the hardest order for a signal to survive — and the answering documents
  arrive last.
- **Latency and cost directly.** No provider call is made. A round is one provider call, so the
  latency a threshold changes is the call count it changes, and the record reports rounds and
  the evidence tokens read; the cost figures price those tokens at the catalogued rate and
  exclude the fixed prompt every round also carries, so they are a floor.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from eulen.accounts.pricing import catalog as pricing
from eulen.agent.stopcondition import Evidence, StopWeights, new_statistics
from eulen.knowledge.evaluation import gold as gold_set
from tools import stop_embeddings

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
EVIDENCE_PATH: Final = REPOSITORY_ROOT / "eval" / "launch" / "stop_calibration.json"
STOP_DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "stop" / "v1"
STOP_CASES_FILE: Final = "cases.jsonl"
STOP_VECTORS_FILE: Final = "vectors.json"
STOP_LABELS_FILE: Final = "labels.json"
STOP_ADJUDICATIONS_FILE: Final = "adjudications.json"
STOP_CLAUSES_FILE: Final = "clauses.json"
ECONOMICS_ENV: Final = REPOSITORY_ROOT / "eval" / "economics" / "calibration.env"
"""The committed serving configuration the token cost is priced from."""

EXIT_OK: Final = 0
EXIT_DRIFT: Final = 1
EXIT_UNRUNNABLE: Final = 2

THRESHOLD_GRID: Final = tuple(round(0.5 + 0.05 * step, 2) for step in range(10))
"""0.50 to 0.95: every value a threshold could sensibly take, at the precision it is written to."""

SEMANTIC_GRID: Final = tuple(round(0.30 + 0.05 * step, 2) for step in range(13))
"""The semantic arm's grid. A different scale from the lexical threshold's — the mean cosine of
a run's best sources sits where term overlap does not — so it is swept rather than translated."""

NEIGHBOURS: Final = 11
"""How many other documents a run can read: the batch ceiling's worth at two to a batch, less
the relevant one."""

BATCH_SIZES: Final = (1, 2)
PREMATURE_TOLERANCE_DENOMINATOR: Final = 400
"""At most one premature stop in this many runs (0.25%)."""

_PRICE_INSTANT: Final = datetime(2026, 10, 13, tzinfo=UTC)
"""The instant every rate is read at, so a price change never silently reprices the record."""

RESOLVABLE_RUNS: Final = PREMATURE_TOLERANCE_DENOMINATOR
"""How many runs a scenario needs before its premature rate is a rate rather than a count.

The tolerance is a rate — at most 1 run in 400 — so a scenario with fewer runs than this cannot
contain even one allowed premature stop. Such a scenario is still **enforced**: a run that stops
early on it is real evidence that something is wrong, and letting it pass because the sample is
small is how a defect survives. What the record does instead is mark the scenario `resolvable`
false and carry the Wilson upper bound beside its rate, so a reader can see that a zero there
bounds the rate at a few per cent and is not a demonstration of 0.25%."""

_TERM_SIGNAL: Final = (
    "§12.3's formula as written: coverage is the share of the question's own terms the evidence "
    "uses, with the consistency and saturation terms beside it"
)

_SEMANTIC_SIGNAL: Final = (
    "mean cosine between the question's embedding and the run's best `min_sources` sources, "
    "with the same minimum-sources and minimum-batches gates"
)

_HYBRID_SIGNAL: Final = (
    "§12.3's formula with its coverage term replaced by the same mean cosine; the consistency "
    "and saturation terms are read from the production statistic rather than reimplemented"
)

_CHARACTERS_PER_TOKEN: Final = 4
"""Tokens estimated from characters — the convention §18 uses for text with no provider count.
Every token figure in the record is derived from it and says so."""

_WORD_MINIMUM: Final = 3


def _terms(text: str) -> frozenset[str]:
    """The stand-in retriever's terms: words of three or more characters, case-folded."""
    word: list[str] = []
    found: set[str] = set()
    for character in text.casefold():
        if character.isalpha():
            word.append(character)
            continue
        if len(word) >= _WORD_MINIMUM:
            found.add("".join(word))
        word = []
    if len(word) >= _WORD_MINIMUM:
        found.add("".join(word))
    return frozenset(found)


@dataclass(frozen=True, slots=True)
class Document:
    id: str
    title: str
    chunks: tuple[str, ...]

    def evidence(self) -> list[Evidence]:
        return [Evidence(self.id, f"{self.title}. {chunk}") for chunk in self.chunks]


@dataclass(frozen=True, slots=True)
class Case:
    """One simulated run: what it reads, per batch, and when the answer is complete."""

    query: str
    batches: tuple[tuple[Document, ...], ...]
    arrival: int
    """The 1-based batch the **answer is complete** in: the batch the only relevant document is
    first read in for a single-answer case, and the batch the **last** relevant document is
    read in for a multi-source one. A run that stops before it did not read everything the
    question needs."""


@dataclass(frozen=True, slots=True)
class SourceLabel:
    """One curated document, and the part of the query it answers."""

    document: str
    answers: str


@dataclass(frozen=True, slots=True)
class CuratedCase:
    """One hand-curated multi-source query (`eval/stop/v1/cases.jsonl`)."""

    id: str
    language: str
    query: str
    sources: tuple[SourceLabel, ...]

    def document_ids(self) -> tuple[str, ...]:
        return tuple(source.document for source in self.sources)


def load_cases(directory: Path) -> tuple[gold_set.GoldSet, tuple[CuratedCase, ...]]:
    """The curated multi-source set, checked against the corpus it draws from.

    Loud on a defect, like `gold_set.validate`: a case naming a document that does not exist,
    or carrying a language the corpus does not hold, would otherwise be measured against
    nothing and quietly shrink the set.
    """
    gold = gold_set.load(gold_set.default_directory(REPOSITORY_ROOT))
    known = {document.id: document for document in gold.documents}
    cases: list[CuratedCase] = []
    for row in _rows(directory / STOP_CASES_FILE):
        sources = tuple(
            SourceLabel(document=str(item["document"]), answers=str(item["answers"]))
            for item in row["sources"]
        )
        case = CuratedCase(
            id=str(row["id"]),
            language=str(row["language"]),
            query=str(row["query"]),
            sources=sources,
        )
        if not sources:
            raise ValueError(f"stop case {case.id} labels no source")
        if len({source.document for source in sources}) != len(sources):
            raise ValueError(f"stop case {case.id} names one document twice")
        unknown = [source.document for source in sources if source.document not in known]
        if unknown:
            raise ValueError(f"stop case {case.id} names unknown documents: {unknown}")
        mismatched = [
            source.document
            for source in sources
            if known[source.document].language != case.language
        ]
        if mismatched:
            raise ValueError(f"stop case {case.id} mixes languages in {mismatched}")
        cases.append(case)
    if not cases:
        raise ValueError(f"no stop cases under {directory}")
    return gold, tuple(cases)


def load_labels(directory: Path) -> dict[str, Any]:
    """The committed labels document, or an empty one when the evidence is absent.

    The labels are the whole corpus judged against each query, so a document the curation did
    not list but which genuinely answers the query is not treated as unread
    (`tools/stop_annotation.py`, `eval/stop/v1/labels.json`).
    """
    path = directory / STOP_LABELS_FILE
    if not path.exists():
        return {"cases": {}}
    stored: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return stored


def load_clauses(directory: Path) -> dict[str, Any]:
    """The committed per-clause answer sets, or an empty one when the evidence is absent.

    Read here rather than through `tools.stop_clauses`, which imports this module, so the two do
    not depend on each other's import order (`tools/stop_clauses.py rate`).
    """
    path = directory / STOP_CLAUSES_FILE
    if not path.exists():
        return {"cases": {}}
    stored: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return stored


def load_adjudications(directory: Path) -> dict[str, Any]:
    """The committed adjudication of the judge's verdicts, or an empty one when absent."""
    path = directory / STOP_ADJUDICATIONS_FILE
    if not path.exists():
        return {"cases": {}}
    stored: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return stored


def relevant_of(
    annotation: dict[str, Any], adjudications: dict[str, Any] | None = None
) -> dict[str, list[str]]:
    """The reference relevant document ids per case.

    The judge's verdicts are proposals; the adjudication decides. A document is relevant when
    the judge said so or the curation listed it, less anything the adjudication struck — so a
    source the judge missed still counts, and one it credited wrongly does not
    (`eval/stop/v1/adjudications.json`).
    """
    decided = (adjudications or {}).get("cases", {})
    labels: dict[str, list[str]] = {}
    for case_id, block in annotation.get("cases", {}).items():
        relevant = {str(identifier) for identifier in block.get("relevant", [])}
        relevant |= {str(identifier) for identifier in block.get("curated", [])}
        decision = decided.get(case_id, {})
        relevant |= {str(item["document"]) for item in decision.get("added", [])}
        relevant -= {str(item["document"]) for item in decision.get("removed", [])}
        labels[case_id] = sorted(relevant)
    return labels


def _rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"the stop calibration is missing {path}")
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _sha256(path: Path) -> str:
    """The file's content digest, line endings normalised: the repository stores LF and a
    Windows checkout may hold CRLF, and the same corpus must give the same record."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def documents_of(gold: gold_set.GoldSet, language: str) -> dict[str, Document]:
    return {
        document.id: Document(
            id=document.id,
            title=document.title,
            chunks=tuple(chunk.text for chunk in document.chunks),
        )
        for document in sorted(gold.documents, key=lambda item: item.id)
        if document.language == language
    }


def ranked(query: str, documents: dict[str, Document]) -> list[str]:
    """Every document's id, most like `query` first: idf-weighted term overlap, integer-valued.

    Ties break on the document id, so the order is a function of the corpus alone.
    """
    frequency: Counter[str] = Counter()
    terms_of: dict[str, frozenset[str]] = {}
    for document in documents.values():
        terms_of[document.id] = _terms(document.title + " " + " ".join(document.chunks))
        frequency.update(terms_of[document.id])
    total = len(documents)
    wanted = _terms(query)
    scored = sorted(
        (
            (-sum((total * 1_000_000) // frequency[term] for term in wanted & terms), identifier)
            for identifier, terms in terms_of.items()
        ),
    )
    return [identifier for _, identifier in scored]


def neighbours(
    query: str, documents: dict[str, Document], exclude: Collection[str]
) -> list[Document]:
    """The documents most like `query` that are not in `exclude`, best first."""
    return [
        documents[identifier]
        for identifier in ranked(query, documents)
        if identifier not in exclude
    ][:NEIGHBOURS]


def cases_for(gold: gold_set.GoldSet, language: str, ceiling: int) -> list[Case]:
    documents = documents_of(gold, language)
    cases: list[Case] = []
    for pair in sorted(gold.by_language(language), key=lambda item: item.id):
        relevant_id = pair.relevant_chunk_ids[0].rsplit("-c", 1)[0]
        others = neighbours(pair.query, documents, {relevant_id})
        for size in BATCH_SIZES:
            for arrival in range(1, ceiling + 1):
                sequence = list(others)
                sequence.insert(min((arrival - 1) * size, len(sequence)), documents[relevant_id])
                batches = tuple(
                    tuple(sequence[index * size : (index + 1) * size]) for index in range(ceiling)
                )
                cases.append(Case(query=pair.query, batches=batches, arrival=arrival))
    return cases


def _first_complete_batch(
    batches: Sequence[Sequence[Document]], clause_sets: Sequence[frozenset[str]]
) -> int | None:
    """The batch every clause is first covered in, or None if the run never covers them all.

    Coverage is by clause, not by document: whichever document the run read that answers clause
    three has covered clause three. Judging the run on whether one *particular* document arrived
    would require it to know that document exists, which no stopping rule can.
    """
    seen: set[str] = set()
    for number, batch in enumerate(batches, start=1):
        seen.update(document.id for document in batch)
        if all(seen & members for members in clause_sets):
            return number
    return None


def multi_source_cases_for(
    gold: gold_set.GoldSet,
    curated: Sequence[CuratedCase],
    clauses: Mapping[str, Any],
    language: str,
    ceiling: int,
) -> list[Case]:
    """The curated set's runs, judged on clause coverage.

    Each case's question is a set of clauses (`eval/stop/v1/clauses.json`), each satisfied by a
    set of documents. A run has read enough when it has covered **every** clause; it is premature
    when it stops with one uncovered. Which document covered a clause does not matter, so a run
    that read a source the curation never listed is not punished for it.

    The order is built by placing one document per clause after `depth` batches of documents that
    satisfy no clause, and `arrival` is then *derived* — the batch the last clause is covered in,
    which is earlier than the last placed document whenever a carrier answers more than one
    clause. So the sweep variable is how deep the answering documents sit, not a position that
    assumes a document the run cannot know about.
    """
    documents = documents_of(gold, language)
    cases: list[Case] = []
    for case in curated:
        if case.language != language:
            continue
        block = clauses.get("cases", {}).get(case.id)
        if not block:
            continue
        clause_sets = [frozenset(entry["satisfied_by"]) for entry in block["clauses"]]
        clause_sets = [members for members in clause_sets if members]
        if not clause_sets:
            continue
        order = {
            identifier: position
            for position, identifier in enumerate(ranked(case.query, documents))
        }
        carriers: list[Document] = []
        used: set[str] = set()
        for members in clause_sets:
            options = sorted(
                (identifier for identifier in members if identifier not in used),
                key=lambda identifier: -order.get(identifier, len(order)),
            )
            if not options:
                continue
            carriers.append(documents[options[0]])
            used.add(options[0])
        if not carriers:
            continue
        answering = set().union(*clause_sets)
        distractors = [
            documents[identifier]
            for identifier in sorted(block["neighbourhood"], key=lambda item: order.get(item, 0))
            if identifier in documents and identifier not in answering
        ]
        others = distractors or neighbours(case.query, documents, answering)
        for size in BATCH_SIZES:
            for depth in range(ceiling):
                pool = iter(others)
                flat: list[Document] = [next(pool, others[0]) for _ in range(depth * size)]
                flat.extend(carriers)
                while len(flat) < ceiling * size:
                    flat.append(next(pool, others[-1]))
                batches = tuple(
                    tuple(flat[index * size : (index + 1) * size]) for index in range(ceiling)
                )
                arrival = _first_complete_batch(batches, clause_sets)
                if arrival is None:
                    continue
                cases.append(Case(query=case.query, batches=batches, arrival=arrival))
    return cases


MIN_SOURCES_CHECKED: Final = (2, 3, 4, 5)
"""The minimum-sources values the record shows the chosen threshold holds under."""


@dataclass(frozen=True, slots=True)
class Reading:
    """What the production statistics read off one run after one batch."""

    confidence: float
    eligible: tuple[bool, ...]
    """For each value of `MIN_SOURCES_CHECKED`: whether the run has read enough distinct sources
    and searched enough batches to be judged at all -- `RunTermStatistics.satisfied` with the
    threshold taken out of the question."""


def readings(case: Case, language: str, base: StopWeights) -> list[Reading]:
    """A run replayed once through `RunTermStatistics`, with a reading after each batch.

    One replay serves every threshold: whether a run is satisfied at a threshold is whether it
    is eligible and its confidence reaches it, and both come from the production object.
    """
    statistics = new_statistics(case.query, language=language)
    open_weights = [
        replace(base, threshold=0.0, min_sources=minimum) for minimum in MIN_SOURCES_CHECKED
    ]
    taken: list[Reading] = []
    for batch in case.batches:
        statistics.observe_batch(
            [item for document in batch for item in document.evidence()], searched=True
        )
        taken.append(
            Reading(
                confidence=statistics.confidence(base),
                eligible=tuple(statistics.satisfied(weights) for weights in open_weights),
            )
        )
    return taken


def stopped_at(run: list[Reading], threshold: float, minimum: int) -> int | None:
    """The 1-based batch the stop condition is first satisfied in, or `None`."""
    column = MIN_SOURCES_CHECKED.index(minimum)
    for number, reading in enumerate(run, start=1):
        if reading.eligible[column] and reading.confidence >= threshold:
            return number
    return None


def premature_count(
    runs: list[tuple[Case, list[Reading]]], threshold: float, minimum: int
) -> tuple[int, int]:
    """`(premature, stopped)` over the runs at one threshold and minimum."""
    premature = stopped = 0
    for case, run in runs:
        at = stopped_at(run, threshold, minimum)
        if at is None:
            continue
        stopped += 1
        if at < case.arrival:
            premature += 1
    return premature, stopped


def sweep(runs: list[tuple[Case, list[Reading]]], minimum: int) -> list[dict[str, Any]]:
    """Every grid threshold's premature and stop counts over the runs."""
    rows: list[dict[str, Any]] = []
    for threshold in THRESHOLD_GRID:
        premature, stopped = premature_count(runs, threshold, minimum)
        rows.append(
            {
                "threshold": threshold,
                "premature": premature,
                "stopped": stopped,
                "runs": len(runs),
                "premature_rate": round(premature / len(runs), 4),
                "stop_rate": round(stopped / len(runs), 4),
            }
        )
    return rows


def choose(rows: list[dict[str, Any]]) -> float | None:
    """The smallest threshold at which at most 1 run in 400 stops prematurely."""
    for row in rows:
        if row["premature"] * PREMATURE_TOLERANCE_DENOMINATOR <= row["runs"]:
            return float(row["threshold"])
    return None


def choose_combined(*row_sets: list[dict[str, Any]]) -> float | None:
    """The smallest grid threshold meeting the tolerance on **every** scenario.

    Every scenario is enforced, including one too small to hold even an allowed premature stop:
    a few runs that stop early still say something, even when they cannot measure a rate.
    `RESOLVABLE_RUNS` marks which scenarios the rate is resolved on, and the record carries the
    Wilson bound for every one, so a reader can see which figures are rates and which are counts.
    """
    considered = [rows for rows in row_sets if rows]
    by_threshold = [{row["threshold"]: row for row in rows} for rows in considered]
    for threshold in THRESHOLD_GRID:
        if not all(threshold in grid for grid in by_threshold):
            continue
        if all(_meets(grid[threshold]) for grid in by_threshold):
            return float(threshold)
    return None


def wilson_upper(premature: int, runs: int, z: float = 1.96) -> float:
    """The upper end of the 95% Wilson interval on a premature-stop rate.

    Carried beside every rate: a scenario with ninety runs cannot distinguish a target of 0.25%
    from several per cent, and reporting the bound is how the record says so instead of implying
    a precision it does not have.
    """
    if runs <= 0:
        return 0.0
    observed = premature / runs
    denominator = 1 + z * z / runs
    centre = (observed + z * z / (2 * runs)) / denominator
    half = z * math.sqrt(observed * (1 - observed) / runs + z * z / (4 * runs * runs)) / denominator
    return round(min(1.0, centre + half), 4)


def _meets(row: dict[str, Any]) -> bool:
    premature = int(row["premature"])
    return premature * PREMATURE_TOLERANCE_DENOMINATOR <= int(row["runs"])


def _document_vectors(vectors: dict[str, Any]) -> dict[str, list[float]]:
    """One unit vector per document: the mean of its passages' vectors, re-normalised.

    A source is a document (`Evidence.source`), so the semantic arm compares the question with
    a *source*; pooling the passages is how the two agree on what a source is.
    """
    pooled: dict[str, list[float]] = {}
    counts: Counter[str] = Counter()
    for key, payload in vectors.items():
        if not key.startswith("doc:"):
            continue
        _, document_id, _passage = key.split(":", 2)
        vector = stop_embeddings.dequantise(int(payload["scale"]), str(payload["vector"]))
        running = pooled.setdefault(document_id, [0.0] * len(vector))
        for index, value in enumerate(vector):
            running[index] += value
        counts[document_id] += 1
    return {
        document_id: _unit([value / counts[document_id] for value in vector])
        for document_id, vector in pooled.items()
    }


def _unit(vector: list[float]) -> list[float]:
    norm = sum(component * component for component in vector) ** 0.5
    return [component / norm for component in vector] if norm else vector


def _cosine(left: list[float], right: list[float]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True))


def _sweep_confidences(
    runs: list[tuple[Case, list[float]]], grid: Sequence[float] = SEMANTIC_GRID
) -> list[dict[str, Any]]:
    """A sweep over runs whose confidence is already computed per batch.

    One shape serves every arm that does not go through the production statistic — the semantic
    one and the hybrid — so their sweeps are comparable rather than each written slightly apart.
    """
    rows: list[dict[str, Any]] = []
    for threshold in grid:
        premature = stopped = 0
        for case, confidences in runs:
            at = next(
                (number for number, value in enumerate(confidences, start=1) if value >= threshold),
                None,
            )
            if at is None:
                continue
            stopped += 1
            if at < case.arrival:
                premature += 1
        rows.append(
            {
                "threshold": threshold,
                "premature": premature,
                "stopped": stopped,
                "runs": len(runs),
                "premature_rate": round(premature / len(runs), 4) if runs else 0.0,
                "stop_rate": round(stopped / len(runs), 4) if runs else 0.0,
            }
        )
    return rows


def semantic_rows(
    cases: Sequence[Case],
    similarities: Mapping[str, Mapping[str, float]],
    base: StopWeights,
) -> list[dict[str, Any]]:
    """The semantic arm's sweep over the same runs.

    The signal is a single term: after each batch, the mean cosine between the question and
    the run's best `min_sources` sources. It is deliberately given its best form — one clean,
    monotonically rising number rather than a three-term formula — so that "semantic stopping
    is better" can be answered by the measurement rather than by the shape of the arm.
    """
    runs: list[tuple[Case, list[float]]] = []
    for case in cases:
        found = similarities.get(case.query)
        if found is None:
            continue
        seen: list[float] = []
        confidences: list[float] = []
        for number, batch in enumerate(case.batches, start=1):
            seen.extend(found[document.id] for document in batch)
            if number < base.min_batches or len(seen) < base.min_sources:
                confidences.append(0.0)
                continue
            best = sorted(seen, reverse=True)[: base.min_sources]
            confidences.append(sum(best) / len(best))
        runs.append((case, confidences))
    return _sweep_confidences(runs)


def efficiency_from_confidences(
    runs: Sequence[tuple[Case, list[float]]], threshold: float | None, ceiling: int
) -> dict[str, Any]:
    """What the calibrated arm's runs cost, in rounds and in the context the model re-reads.

    The same measure as `efficiency`, taken from an arm whose confidence is computed per batch
    rather than through the production statistic — the arm the thresholds are actually set on.
    `None` means no stop, so every run reaches the ceiling.
    """
    rounds: list[int] = []
    read: list[int] = []
    accumulated: list[int] = []
    for case, confidences in runs:
        at = (
            ceiling
            if threshold is None
            else next(
                (number for number, value in enumerate(confidences, start=1) if value >= threshold),
                ceiling,
            )
        )
        per_batch = [
            sum(_document_tokens(document) for document in batch) for batch in case.batches
        ]
        rounds.append(at)
        read.append(sum(per_batch[:at]))
        accumulated.append(sum(sum(per_batch[:index]) for index in range(1, at + 1)))
    return {
        "runs": len(runs),
        "rounds_ceiling": ceiling,
        "rounds_mean": round(_mean(rounds), 3),
        "rounds_saved_mean": round(ceiling - _mean(rounds), 3),
        "evidence_tokens_mean": round(_mean(read), 3),
        "context_tokens_mean": round(_mean(accumulated), 3),
    }


def _document_tokens(document: Document) -> int:
    return sum(len(item.text) for item in document.evidence()) // _CHARACTERS_PER_TOKEN


def efficiency(
    runs: list[tuple[Case, list[Reading]]], threshold: float | None, minimum: int, ceiling: int
) -> dict[str, Any]:
    """What stopping at `threshold` costs, against the run that never stops early.

    Rounds are counted, not estimated: a round is one provider call, so the latency a threshold
    changes is the call count it changes. The token figures are the evidence read, and the
    context is that evidence accumulated across the rounds the model re-reads it in; both are
    derived from the corpus. The cost prices the context at the catalogued input rate and
    **excludes the fixed prompt, instructions and tool schemas every round also carries**, so
    it is a floor, and the saving it shows is a floor too.
    """
    rounds: list[int] = []
    evidence: list[float] = []
    context: list[float] = []
    for case, run in runs:
        at = (stopped_at(run, threshold, minimum) if threshold is not None else None) or ceiling
        per_batch = [_document_tokens(document) for batch in case.batches for document in batch]
        per_round = [
            sum(
                _document_tokens(document)
                for batch in case.batches[index : index + 1]
                for document in batch
            )
            for index in range(ceiling)
        ]
        rounds.append(at)
        evidence.append(float(sum(per_batch[: max(at, 1)])))
        context.append(float(sum(sum(per_round[:number]) for number in range(1, at + 1))))
    return {
        "runs": len(runs),
        "rounds_mean": _mean(rounds),
        "rounds_ceiling": ceiling,
        "rounds_saved_mean": round(ceiling - _mean(rounds), 3),
        "evidence_tokens_mean": _mean(evidence),
        "context_tokens_mean": _mean(context),
    }


def _mean(values: Sequence[float] | Sequence[int]) -> float:
    return round(sum(values) / len(values), 3) if values else 0.0


def build_evidence(directory: Path, stop_directory: Path = STOP_DIRECTORY) -> dict[str, Any]:
    """The whole record, derived from the corpora and the current stop condition."""
    gold = gold_set.load(directory)
    _, curated = load_cases(stop_directory)
    settings = load_settings(Environment.LOCAL)
    ceiling = settings.deep_research_batch_ceiling
    rate = _input_rate(_serving_configuration())
    stored = stop_embeddings.load(stop_directory / STOP_VECTORS_FILE)
    annotation = load_labels(stop_directory)
    adjudications = load_adjudications(stop_directory)
    clauses = load_clauses(stop_directory)
    labels = relevant_of(annotation, adjudications)
    document_vectors = _document_vectors(stored["vectors"])
    embedded_queries = {
        key.removeprefix("query:"): stop_embeddings.dequantise(
            int(payload["scale"]), str(payload["vector"])
        )
        for key, payload in stored["vectors"].items()
        if key.startswith("query:")
    }
    # Keyed by the question's own text, which is how a `Case` names it.
    query_vectors: dict[str, list[float]] = {
        case.query: embedded_queries[case.id] for case in curated if case.id in embedded_queries
    }
    query_vectors.update(
        {
            pair.query: embedded_queries[pair.id]
            for pair in gold.pairs
            if pair.id in embedded_queries
        }
    )
    configured = {
        "en": settings.deep_research_stop_threshold,
        "ar": settings.deep_research_stop_threshold_ar,
    }
    sources = {
        "en": settings.deep_research_stop_min_sources,
        "ar": settings.deep_research_stop_min_sources_ar,
    }
    languages: dict[str, Any] = {}
    for language in gold_set.LANGUAGES:
        if sources[language] not in MIN_SOURCES_CHECKED:
            raise ValueError(f"min sources {sources[language]} is outside {MIN_SOURCES_CHECKED}")
        base = StopWeights(
            coverage=settings.deep_research_stop_weight_coverage,
            consistency=settings.deep_research_stop_weight_consistency,
            saturation=settings.deep_research_stop_weight_saturation,
            threshold=configured[language],
            min_sources=sources[language],
            min_batches=settings.deep_research_stop_min_batches,
        )
        single = _scenario(cases_for(gold, language, ceiling), language, base)
        multi = _scenario(
            multi_source_cases_for(gold, curated, clauses, language, ceiling),
            language,
            base,
        )
        wanted = {document.id for document in documents_of(gold, language).values()}
        single_similarities = similarities_for(
            {
                case.query: query_vectors[case.query]
                for case in single["cases"]
                if case.query in query_vectors
            },
            document_vectors,
            wanted,
        )
        multi_similarities = similarities_for(
            {
                case.query: query_vectors[case.query]
                for case in multi["cases"]
                if case.query in query_vectors
            },
            document_vectors,
            wanted,
        )
        # The calibrated signal is the hybrid: §12.3's formula with its coverage term measured
        # semantically. The term-only and semantic sweeps stay in the record as the comparison
        # that says why (§32.47).
        hybrid_runs = {
            "single_answer": hybrid_confidences(
                single["cases"], language, single_similarities, base
            ),
            "multi_source": hybrid_confidences(multi["cases"], language, multi_similarities, base),
        }
        hybrid = {name: _sweep_confidences(runs) for name, runs in hybrid_runs.items()}
        chosen = choose_combined(hybrid["single_answer"], hybrid["multi_source"])
        languages[language] = {
            "min_sources": sources[language],
            "configured_threshold": configured[language],
            "chosen_threshold": chosen,
            "single_answer": _scenario_record(
                single, len(gold.by_language(language)), base, chosen
            ),
            "multi_source": _scenario_record(
                multi, len([case for case in curated if case.language == language]), base, chosen
            ),
            "arms": {
                "term_only": {
                    "single_answer": _arm_block(
                        single["sweep"], single["cases"], stored, _TERM_SIGNAL
                    ),
                    "multi_source": _arm_block(
                        multi["sweep"], multi["cases"], stored, _TERM_SIGNAL
                    ),
                },
                "semantic": {
                    "single_answer": _arm_block(
                        semantic_rows(single["cases"], single_similarities, base),
                        single["cases"],
                        stored,
                        _SEMANTIC_SIGNAL,
                    ),
                    "multi_source": _arm_block(
                        semantic_rows(multi["cases"], multi_similarities, base),
                        multi["cases"],
                        stored,
                        _SEMANTIC_SIGNAL,
                    ),
                },
                "hybrid": {
                    "single_answer": _arm_block(
                        hybrid["single_answer"], single["cases"], stored, _HYBRID_SIGNAL
                    ),
                    "multi_source": _arm_block(
                        hybrid["multi_source"], multi["cases"], stored, _HYBRID_SIGNAL
                    ),
                },
            },
            "efficiency": {
                "chosen": efficiency_from_confidences(
                    hybrid_runs["single_answer"], chosen, ceiling
                ),
                "chosen_multi_source": efficiency_from_confidences(
                    hybrid_runs["multi_source"], chosen, ceiling
                ),
                "no_stop_ceiling": efficiency_from_confidences(
                    hybrid_runs["single_answer"], None, ceiling
                ),
                "cost_per_million_input_tokens_usd": None if rate is None else str(rate),
                "cost_model": (
                    "context tokens × the catalogued input rate of the committed serving model "
                    "(eval/economics/calibration.env); the fixed prompt every round also carries "
                    "is excluded, so a saving shown here is a floor"
                ),
                "latency_model": (
                    "a round is one provider call: latency changes with the round count, which "
                    "is measured, and the arm that embeds adds one call per round"
                ),
            },
        }
    return {
        "what": (
            "Deep Research's stop threshold, per language, chosen against the premature-stop "
            "rate on simulated runs over the gold set and a curated multi-source set (§12.3, "
            "§32.47). Derived by `tools/stop_calibration.py`; `--check` re-derives it."
        ),
        "gold": {
            "version": gold.manifest.version,
            "corpus_sha256": _sha256(directory / gold_set.CORPUS_FILE),
            "pairs_sha256": _sha256(directory / gold_set.PAIRS_FILE),
            "documents": {
                language: len(documents_of(gold, language)) for language in gold_set.LANGUAGES
            },
        },
        "stop_set": {
            "cases_sha256": _sha256(stop_directory / STOP_CASES_FILE),
            "cases": {
                language: len([case for case in curated if case.language == language])
                for language in gold_set.LANGUAGES
            },
            "sources": {
                language: sum(len(case.sources) for case in curated if case.language == language)
                for language in gold_set.LANGUAGES
            },
        },
        "labels": {
            "sha256": _sha256(stop_directory / STOP_LABELS_FILE)
            if (stop_directory / STOP_LABELS_FILE).exists()
            else None,
            "model": annotation.get("model"),
            "relevant": {
                language: sum(
                    len(labels.get(case.id, ())) for case in curated if case.language == language
                )
                for language in gold_set.LANGUAGES
            },
            "judge_agreement": annotation.get("agreement"),
            "adjudication": {
                "sha256": _sha256(stop_directory / STOP_ADJUDICATIONS_FILE)
                if (stop_directory / STOP_ADJUDICATIONS_FILE).exists()
                else None,
                "added": sum(
                    len(block.get("added", ())) for block in adjudications.get("cases", {}).values()
                ),
                "removed": sum(
                    len(block.get("removed", ()))
                    for block in adjudications.get("cases", {}).values()
                ),
                "disputes_upheld": len(adjudications.get("disputes", {}).get("kept", ())),
            },
        },
        "clauses": {
            "sha256": _sha256(stop_directory / STOP_CLAUSES_FILE)
            if (stop_directory / STOP_CLAUSES_FILE).exists()
            else None,
            "model": clauses.get("model"),
            "neighbourhood": clauses.get("neighbourhood"),
            "clauses": {
                language: sum(
                    len(clauses.get("cases", {}).get(case.id, {}).get("clauses", ()))
                    for case in curated
                    if case.language == language
                )
                for language in gold_set.LANGUAGES
            },
            "alternative_sources": sum(
                max(0, len(entry["satisfied_by"]) - 1)
                for block in clauses.get("cases", {}).values()
                for entry in block.get("clauses", ())
            ),
        },
        "vectors": {
            "model": stored.get("model"),
            "count": stored.get("count"),
            "sha256": _sha256(stop_directory / STOP_VECTORS_FILE)
            if (stop_directory / STOP_VECTORS_FILE).exists()
            else None,
        },
        "method": {
            "single_answer_relevant_document": "read in every batch position from 1 to the ceiling",
            "multi_source_relevant_documents": (
                "every listed source read, the last arriving in the batch swept from its span to "
                "the ceiling"
            ),
            "other_documents": f"the query's {NEIGHBOURS} nearest neighbours, best match first",
            "stand_in_retriever": "idf-weighted term overlap, integer-valued, ties by id",
            "batch_sizes": list(BATCH_SIZES),
            "batch_ceiling": ceiling,
            "weights": {
                "coverage": settings.deep_research_stop_weight_coverage,
                "consistency": settings.deep_research_stop_weight_consistency,
                "saturation": settings.deep_research_stop_weight_saturation,
            },
            "min_batches": settings.deep_research_stop_min_batches,
            "grid": list(THRESHOLD_GRID),
            "semantic_grid": list(SEMANTIC_GRID),
            "characters_per_token": _CHARACTERS_PER_TOKEN,
        },
        "criterion": {
            "premature_stop_tolerance": f"1 in {PREMATURE_TOLERANCE_DENOMINATOR}",
            "rule": (
                "the smallest grid threshold meeting the tolerance on every scenario; a scenario "
                f"with fewer than {RESOLVABLE_RUNS} runs is marked not resolvable and carries the "
                "95% Wilson upper bound on its rate, because a count that small bounds the rate "
                "at a few per cent rather than demonstrating 0.25%"
            ),
            "set_by": "founder decision, 2026-10-13",
        },
        "languages": languages,
        "limits": [
            "The multi-source labels are the curation's reading of the documents' abstracts, "
            "completed and challenged by a judge model over the whole corpus; the disagreements "
            "are recorded but the curator's own reading was not repeated by a second human.",
            "The judge is asked about a document's title and abstract, so a document whose "
            "abstract is silent on a part of the query its body answers is labelled irrelevant, "
            "which makes the multi-source scenario no easier to stop on than reality.",
            "A real run's reading order is the model's own; both scenarios simulate it, "
            "neighbours best-match first and the answering documents arriving last.",
            "Report quality is not measured: a run that stopped in time is credited with having "
            "read the answer, not with having used it well.",
            "Round and token figures come from the corpus; the cost prices them at the "
            "catalogued rate and excludes the fixed prompt every round carries.",
        ],
    }


def _scenario(cases: list[Case], language: str, base: StopWeights) -> dict[str, Any]:
    runs = [(case, readings(case, language, base)) for case in cases]
    return {"cases": cases, "runs": runs, "sweep": sweep(runs, base.min_sources)}


def _scenario_record(
    scenario: dict[str, Any], queries: int, base: StopWeights, chosen: float | None
) -> dict[str, Any]:
    rows = scenario["sweep"]
    runs = scenario["runs"]
    own = choose(rows)
    own_premature, own_stopped = (
        (0, 0) if own is None else premature_count(runs, own, base.min_sources)
    )
    at_chosen, stopped_at_chosen = (
        (0, 0) if chosen is None else premature_count(runs, chosen, base.min_sources)
    )
    return {
        "queries": queries,
        "runs": len(runs),
        "resolvable": len(runs) >= RESOLVABLE_RUNS,
        "chosen_threshold": chosen,
        "premature_at_chosen": at_chosen,
        "premature_rate_at_chosen": round(at_chosen / len(runs), 4) if runs else 0.0,
        "premature_at_chosen_upper_95": wilson_upper(at_chosen, len(runs)),
        "stop_rate_at_chosen": round(stopped_at_chosen / len(runs), 4) if runs else 0.0,
        "own_threshold": own,
        "premature": own_premature,
        "stopped": own_stopped,
        "never_stopped": len(runs) - own_stopped,
        "premature_rate": round(own_premature / len(runs), 4) if runs else 0.0,
        "stop_rate": round(own_stopped / len(runs), 4) if runs else 0.0,
        "stop_precision": round((own_stopped - own_premature) / own_stopped, 4)
        if own_stopped
        else None,
        "correct_stop_share": round((own_stopped - own_premature) / len(runs), 4) if runs else 0.0,
        "premature_at_chosen_by_min_sources": {
            str(minimum): None if chosen is None else premature_count(runs, chosen, minimum)[0]
            for minimum in MIN_SOURCES_CHECKED
        },
        "sweep": rows,
    }


def similarities_for(
    queries: Mapping[str, list[float]],
    document_vectors: dict[str, list[float]],
    wanted: Collection[str],
) -> dict[str, dict[str, float]]:
    """Each query's cosine against every document in the language."""
    return {
        text: {
            identifier: _cosine(vector, document_vectors[identifier])
            for identifier in wanted
            if identifier in document_vectors
        }
        for text, vector in queries.items()
    }


def _arm_block(
    rows: list[dict[str, Any]],
    cases: Sequence[Case],
    stored: dict[str, Any],
    signal: str,
) -> dict[str, Any]:
    """One alternative arm's sweep over a scenario, or why it has none.

    Every arm is swept and reported, and the winner is the one that stops most often at zero
    premature stops — the measurement decides, not the shape of whichever arm was built first.
    """
    if not rows:
        return {
            "available": False,
            "model": stored.get("model"),
            "reason": "no committed vectors for this scenario's queries",
        }
    chosen = choose(rows)
    premature, stopped = (0, 0) if chosen is None else premature_count_rows(cases, rows, chosen)
    return {
        "available": True,
        "model": stored.get("model"),
        "signal": signal,
        "runs": rows[0]["runs"],
        "chosen_threshold": chosen,
        "premature": premature,
        "stopped": stopped,
        "premature_rate": round(premature / len(cases), 4) if cases else 0.0,
        "premature_upper_95": wilson_upper(premature, len(cases)),
        "stop_rate": round(stopped / len(cases), 4) if cases else 0.0,
        "sweep": rows,
    }


def hybrid_confidences(
    cases: Sequence[Case],
    language: str,
    similarities: Mapping[str, Mapping[str, float]],
    base: StopWeights,
) -> list[tuple[Case, list[float]]]:
    """The formula's shape kept, its coverage term replaced by the question's meaning.

    §12.3's coverage term is the morphology-sensitive one, so the hybrid swaps only that: the
    confidence stays `coverage × semantic + consistency × terms + saturation × rounds`, with the
    consistency and saturation terms read from the production statistic rather than reimplemented
    here. It is the cheapest thing that could work — one term changed, no new shape to learn.
    """
    runs: list[tuple[Case, list[float]]] = []
    for case in cases:
        found = similarities.get(case.query)
        if found is None:
            continue
        statistics = new_statistics(case.query, language=language)
        seen: list[float] = []
        confidences: list[float] = []
        for number, batch in enumerate(case.batches, start=1):
            statistics.observe_batch(
                [item for document in batch for item in document.evidence()], searched=True
            )
            seen.extend(found.get(document.id, 0.0) for document in batch)
            _, consistency, saturation = statistics.components()
            if number < base.min_batches or statistics.source_count < base.min_sources:
                confidences.append(0.0)
                continue
            best = sorted(seen, reverse=True)[: base.min_sources]
            coverage_here = sum(best) / len(best)
            confidences.append(
                min(
                    1.0,
                    base.coverage * coverage_here
                    + base.consistency * consistency
                    + base.saturation * saturation,
                )
            )
        runs.append((case, confidences))
    return runs


def premature_count_rows(
    cases: Sequence[Case], rows: list[dict[str, Any]], threshold: float
) -> tuple[int, int]:
    """`(premature, stopped)` from a semantic sweep's own rows."""
    for row in rows:
        if row["threshold"] == threshold:
            return int(row["premature"]), int(row["stopped"])
    return 0, 0


def _serving_configuration(path: Path = ECONOMICS_ENV) -> dict[str, str]:
    """The committed statement of how the deployment is served (`INFERENCE_MODEL` and friends).

    Read from the file rather than from settings, because a record that priced its tokens with
    whatever model the local environment happened to name would derive differently on a
    developer's machine and in the gate — which is the one thing `--check` must not permit.
    """
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        values[name.strip()] = value.strip().strip('"').strip("'")
    return values


def _input_rate(serving: Mapping[str, str]) -> Decimal | None:
    """The catalogued input rate for the committed serving model, or `None` when it has none."""
    model = serving.get("INFERENCE_MODEL")
    if not model:
        return None
    try:
        price = pricing.default_catalog().model_price(
            pricing.ModelKey(
                provider=serving.get("INFERENCE_PROVIDER", "deepinfra"),
                model=model,
                service_tier=serving.get("INFERENCE_SERVICE_TIER", "standard"),
            ),
            _PRICE_INSTANT,
        )
    except pricing.UnpricedError:
        return None
    return price.input_per_million


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stop_calibration", description="§12.3's per-language stop-threshold calibration."
    )
    parser.add_argument("--gold", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Re-derive the record and compare it with the committed one.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    directory = arguments.gold or gold_set.default_directory(REPOSITORY_ROOT)
    evidence = build_evidence(directory)
    rendered = json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if arguments.check:
        committed = EVIDENCE_PATH.read_text(encoding="utf-8") if EVIDENCE_PATH.exists() else ""
        if committed != rendered:
            print(  # noqa: T201 — this is a CLI
                "eval/launch/stop_calibration.json is out of date: re-run "
                "`python -m tools.stop_calibration --out eval/launch/stop_calibration.json`.",
                file=sys.stderr,
            )
            return EXIT_DRIFT
        return EXIT_OK
    if arguments.out is not None:
        arguments.out.parent.mkdir(parents=True, exist_ok=True)
        arguments.out.write_text(rendered, encoding="utf-8")
    print(rendered)  # noqa: T201 — this is a CLI
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
