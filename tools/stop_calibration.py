"""§12.3 / §32.47: calibrating Deep Research's stop threshold, per language, on the gold set.

```
uv run python -m tools.stop_calibration --out eval/launch/stop_calibration.json
uv run python -m tools.stop_calibration --check
```

**Why this is a command and not a number somebody once chose.** §12.3 calls the stop
condition's threshold an "unvalidated default" and requires it to be calibrated on Eulen's own
corpora, separately per language. The defaults were first chosen against eleven authored
passages per language -- enough to exercise the term units, and the module says so -- and
nothing measured them on real text. This is that measurement, and `--check` is what keeps it
true: it re-derives the whole record from the committed gold set and the current stop
condition, and fails if the record, the code or a default has moved without the others.

## What is measured, and the one failure it is measured against

The failure that matters is the **premature stop**: a run that decides it has read enough
*before it has read the source that answers the question*, and writes its report without it.
The opposite failure -- reading on after enough -- costs credits, and every run is bounded by
its ceilings regardless; this one costs the student the answer.

A simulated run is built from the gold set (`eval/gold/v2`, 215 real open-access documents,
108 English and 107 Arabic, each pair a title-as-query with its one relevant document):

- the **query** is a pair's query;
- the run reads documents in batches of one or two (a narrow search and a broad one), up to the
  batch ceiling;
- the **relevant document** first appears in batch 1, 2, ... or the last -- every position, so
  a run that stops before it did read is counted whichever batch it was due;
- the rest are the query's **nearest neighbours in the corpus**, best match first. That is the
  hardest ordering there is: the material most like the answer, read before the answer, is
  exactly what makes a signal think it has seen enough. A stand-in retriever, deliberately
  simple and integer-valued (idf-weighted term overlap), so the record is identical on every
  platform; it is not the production ranker and does not claim to rank like it.

Each run is then replayed through the production `RunTermStatistics` and `StopWeights` at each
candidate threshold. A run **stops prematurely** if the stop condition is satisfied in a batch
before the one the relevant document arrived in.

**The criterion** (founder decision, 2026-10-13): the smallest threshold, on a grid of 0.05, at
which at most 1 run in 400 stops prematurely. The weights stay the formula's (0.4 / 0.3 / 0.3)
and the minimum sources and batches stay as configured; nothing else is tuned to fit a language.

## What this does not measure

- **How often a run that has read enough stops.** A pair has one relevant document, so the
  simulated run never has several sources that agree -- the case the stop condition exists to
  recognise. The stop rates below are therefore a floor on how often a real run stops, and are
  reported only so a reader can see what a threshold costs; the choice rests on the premature
  rate alone.
- **Question-shaped queries.** The gold set's queries are titles. After the relevant document is
  read a title is wholly covered, which is why nothing here is tuned on what happens *after*
  it; the premature rate depends only on the neighbours that precede it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from eulen.agent.stopcondition import Evidence, StopWeights, new_statistics
from eulen.knowledge.evaluation import gold as gold_set

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
EVIDENCE_PATH: Final = REPOSITORY_ROOT / "eval" / "launch" / "stop_calibration.json"

EXIT_OK: Final = 0
EXIT_DRIFT: Final = 1
EXIT_UNRUNNABLE: Final = 2

THRESHOLD_GRID: Final = tuple(round(0.5 + 0.05 * step, 2) for step in range(10))
"""0.50 to 0.95: every value a threshold could sensibly take, at the precision it is written to."""

NEIGHBOURS: Final = 11
"""How many other documents a run can read: the batch ceiling's worth at two to a batch, less
the relevant one."""

BATCH_SIZES: Final = (1, 2)
PREMATURE_TOLERANCE_DENOMINATOR: Final = 400
"""At most one premature stop in this many runs (0.25%)."""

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
    """One simulated run: what it reads, per batch, and where the relevant document is."""

    query: str
    batches: tuple[tuple[Document, ...], ...]
    arrival: int
    """The 1-based batch the relevant document is first read in."""


def _sha256(path: Path) -> str:
    """The file's content digest, line endings normalised: the repository stores LF and a
    Windows checkout may hold CRLF, and the same gold set must give the same record."""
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


def neighbours(query: str, documents: dict[str, Document], exclude: str) -> list[Document]:
    """The documents most like `query`, best first: idf-weighted term overlap, integer-valued.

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
            if identifier != exclude
        ),
    )
    return [documents[identifier] for _, identifier in scored[:NEIGHBOURS]]


def cases_for(gold: gold_set.GoldSet, language: str, ceiling: int) -> list[Case]:
    documents = documents_of(gold, language)
    cases: list[Case] = []
    for pair in sorted(gold.by_language(language), key=lambda item: item.id):
        relevant_id = pair.relevant_chunk_ids[0].rsplit("-c", 1)[0]
        others = neighbours(pair.query, documents, relevant_id)
        for size in BATCH_SIZES:
            for arrival in range(1, ceiling + 1):
                sequence = list(others)
                sequence.insert(min((arrival - 1) * size, len(sequence)), documents[relevant_id])
                batches = tuple(
                    tuple(sequence[index * size : (index + 1) * size]) for index in range(ceiling)
                )
                cases.append(Case(query=pair.query, batches=batches, arrival=arrival))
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


def build_evidence(directory: Path) -> dict[str, Any]:
    """The whole record, derived from the gold set and the current stop condition."""
    gold = gold_set.load(directory)
    settings = load_settings(Environment.LOCAL)
    ceiling = settings.deep_research_batch_ceiling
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
        base = StopWeights(
            coverage=settings.deep_research_stop_weight_coverage,
            consistency=settings.deep_research_stop_weight_consistency,
            saturation=settings.deep_research_stop_weight_saturation,
            threshold=configured[language],
            min_sources=sources[language],
            min_batches=settings.deep_research_stop_min_batches,
        )
        cases = cases_for(gold, language, ceiling)
        runs = [(case, readings(case, language, base)) for case in cases]
        if sources[language] not in MIN_SOURCES_CHECKED:
            raise ValueError(f"min sources {sources[language]} is outside {MIN_SOURCES_CHECKED}")
        rows = sweep(runs, sources[language])
        chosen = choose(rows)
        languages[language] = {
            "premature_at_chosen_by_min_sources": {
                str(minimum): None if chosen is None else premature_count(runs, chosen, minimum)[0]
                for minimum in MIN_SOURCES_CHECKED
            },
            "pairs": len(gold.by_language(language)),
            "runs": len(cases),
            "min_sources": sources[language],
            "configured_threshold": configured[language],
            "chosen_threshold": chosen,
            "sweep": rows,
        }
    return {
        "what": (
            "Deep Research's stop threshold, per language, chosen against the premature-stop "
            "rate on simulated runs over the gold set (§12.3, §32.47). Derived by "
            "`tools/stop_calibration.py`; `--check` re-derives it."
        ),
        "gold": {
            "version": gold.manifest.version,
            "corpus_sha256": _sha256(directory / gold_set.CORPUS_FILE),
            "pairs_sha256": _sha256(directory / gold_set.PAIRS_FILE),
            "documents": {
                language: len(documents_of(gold, language)) for language in gold_set.LANGUAGES
            },
        },
        "method": {
            "relevant_document": "read first in every batch position from 1 to the ceiling",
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
        },
        "criterion": {
            "premature_stop_tolerance": f"1 in {PREMATURE_TOLERANCE_DENOMINATOR}",
            "rule": "the smallest grid threshold meeting the tolerance",
            "set_by": "founder decision, 2026-10-13",
        },
        "languages": languages,
        "limits": [
            "A pair has one relevant document, so no run has several sources that agree: stop "
            "rates are a floor on how often a real run stops, and the choice rests on the "
            "premature rate alone.",
            "Queries are titles, wholly covered once their document is read; nothing is tuned "
            "on what happens after the relevant document arrives.",
            "Neighbours are read best-match first, the hardest order for a signal to survive.",
        ],
    }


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
