"""The versioned gold set: what it holds, how it is read, and why it is shaped this way
(§10.13, §32.45).

**~200–300 query/relevant-chunk pairs, half English and half Arabic, drawn from real
material rather than synthesised, versioned in the repository alongside the code, and grown
when a production failure reveals a gap the set did not cover.** §32.45 rules out
synthesised sets explicitly, and the reason is not purity: a set generated from the corpus
by the same embedding model that indexes it encodes the retrieval system's own assumptions
and passes trivially, so it measures nothing while looking like evidence.

**The set begins here and is not yet at its full size, which the manifest states rather
than hides.** The book-library scanning operation is an external dependency (plan §0.5) and
no real course material exists yet, so the seed corpus is genuine open-access and
public-domain academic prose in both languages — real text, real relevance judgements, and
provenance recorded per document. `manifest.json` carries the count and the sources, so the
gap between what the set is and what §10.13 asks for is a number a reader can see instead
of an assumption they have to make.

**Versioned by directory, not by a column.** `eval/gold/` holds one directory per version —
`v1` kept as the historical record, `v2` current — and a change that alters what a metric
means is a new directory beside the others rather than an edit that makes yesterday's score
incomparable with today's. Adding pairs to an existing version is fine and expected — that is
what "grown when a production failure reveals a gap" means — because more coverage of the
same question is still the same question. `CURRENT_VERSION` names the one projects and CI
load by default.

**Relevance is a set of chunk ids, and `supporting_quote` is a span inside one of them.**
The two answer different metrics and neither substitutes for the other: the ids score
`recall@k` and `nDCG@k` — *did retrieval find the right passage* — while the quote scores
citation-verifiability at the retrieval layer, which is §10.12's guarantee measured before
generation can obscure it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

CORPUS_FILE: Final = "corpus.jsonl"
PAIRS_FILE: Final = "pairs.jsonl"
MANIFEST_FILE: Final = "manifest.json"

ENGLISH: Final = "en"
ARABIC: Final = "ar"
LANGUAGES: Final[tuple[str, ...]] = (ENGLISH, ARABIC)
"""The two languages every metric is reported for (§22.1, §10.13).

Two, and both required: §10.13 asks for "a per-language split on all of the above" and
§22.1 makes them equal, so a set that drifted to English-only would satisfy every threshold
while measuring half the product. `GoldSet.validate` refuses a set with no pairs in one of
them for exactly that reason, and refuses a pair carrying any *other* language — which would
otherwise be counted in no language at all.
"""

CURRENT_VERSION: Final = "v2"
"""The version `default_directory` returns, CI gates on, and every tool loads.

Named rather than inlined so that a version bump is one visible change rather than a string
repeated at each call site, and so a test can assert the directory that is loaded and the
`manifest.json` version stamped into a report are the same one.
"""


class SiloExpectation:
    """Which silo layer a pair's answer should come from (§10.5, §10.13).

    §10.13 lists "silo-fallback correctness" as a Tier-1 metric and names the failure it
    catches: "a university+major query resolving to the global index when a specific silo
    existed". The label is therefore the layer that *should* win, and the metric is whether
    the top relevant hit came from it.

    Strings rather than an enum, because they are read from a JSON file that is versioned
    independently of this code — a value the file carries and the code does not recognise is
    a set that has moved ahead of the loader, which `GoldSet.validate` reports as such
    rather than silently mapping to a default.
    """

    UNIVERSITY_AND_MAJOR: Final = "university_major"
    MAJOR: Final = "major"
    UNIVERSITY: Final = "university"
    GLOBAL: Final = "global"
    ALL: Final[tuple[str, ...]] = (UNIVERSITY_AND_MAJOR, MAJOR, UNIVERSITY, GLOBAL)


class GoldSetError(ValueError):
    """The gold set on disk is not one this code can score against.

    Loud rather than tolerant. A harness that quietly skipped a malformed pair would report
    a higher score over a smaller set, which is the one failure mode an evaluation harness
    must not have — the number would go *up* as the set decayed.
    """


@dataclass(frozen=True, slots=True)
class GoldChunk:
    """One labelled passage, with the addressing §10.4 requires."""

    id: str
    text: str
    page: int | None = None
    bbox: dict[str, float] | None = None

    def uuid(self) -> uuid.UUID:
        """A stable database id derived from the gold id.

        Deterministic (UUIDv5 over the gold identifier), so a chunk keeps the same id across
        runs and a labelled pair can name it in a JSON file that knows nothing about
        Postgres. A random id per load would make `relevant_chunk_ids` unwritable.
        """
        return uuid.uuid5(uuid.NAMESPACE_URL, f"eulen-gold-chunk:{self.id}")


@dataclass(frozen=True, slots=True)
class GoldDocument:
    """One source document in the seed corpus, with its provenance."""

    id: str
    title: str
    language: str
    kind: str
    chunks: tuple[GoldChunk, ...]
    source: str
    """Where this text actually comes from, verbatim enough to be checked.

    Required, not optional. §32.45 rules out synthesised sets, and the only thing that makes
    that rule enforceable rather than aspirational is that every document says where it came
    from — a reader can follow it, and a document that cannot state one is a document
    somebody wrote.
    """

    licence: str
    """The terms the text is used under. Every dependency added after the architecture was
    written carries a licence check as part of its adoption (§28), and a corpus committed to
    the repository is no different."""

    university: str | None = None
    major: str | None = None
    """The silo this document sits in, or `None` for the global layer (§10.5)."""

    licence_cleared: bool = True
    """Whether this document may ground an answer (§10.3.1).

    `False` is the licence-gate fixture: §29.2's non-optional test needs a document that is
    indexed and can never be returned, and a gate exercised only by unit-test doubles is a
    gate the real query is not proved to apply.
    """


@dataclass(frozen=True, slots=True)
class GoldPair:
    """One labelled query, and what should answer it."""

    id: str
    query: str
    language: str
    relevant_chunk_ids: tuple[str, ...]
    supporting_quote: str
    """A span that appears **verbatim** in one of the relevant chunks (§10.12, §10.13).

    Scores citation-verifiability at the retrieval layer: the share of gold answers whose
    supporting quote is a literal substring of a *retrieved* chunk. Measured here rather
    than after generation because §10.12's guarantee can only fail two ways — retrieval did
    not surface the passage, or the model quoted something that was not in it — and this
    tier isolates the first.
    """

    expected_silo: str = SiloExpectation.GLOBAL
    university: str | None = None
    major: str | None = None
    """The student's own scope for this pair (§10.5, §5.4).

    Both optional, because §4.4.4's graceful fallback is what the silo metric measures: a
    pair with neither is a student who filled in no onboarding, and it should still be
    answered from the global layer rather than not at all.
    """


@dataclass(frozen=True, slots=True)
class Manifest:
    """What this version of the set is, and what it is measured against."""

    version: str
    description: str
    thresholds: dict[str, float] = field(default_factory=dict)
    """The floors Tier 1 gates merges on, versioned **with the set** rather than in code.

    A threshold is only meaningful beside the pairs it was measured over, so moving to a
    larger set is moving to a new manifest — and lowering a floor is then a visible edit to
    a data file in a pull request rather than a constant somebody adjusted until the build
    went green.
    """


@dataclass(frozen=True, slots=True)
class GoldSet:
    """One version of the gold set, loaded and checked."""

    manifest: Manifest
    documents: tuple[GoldDocument, ...]
    pairs: tuple[GoldPair, ...]

    def chunks(self) -> dict[str, GoldChunk]:
        """Every labelled chunk, by its gold id."""
        return {chunk.id: chunk for document in self.documents for chunk in document.chunks}

    def document_of(self, chunk_id: str) -> GoldDocument | None:
        for document in self.documents:
            if any(chunk.id == chunk_id for chunk in document.chunks):
                return document
        return None

    def by_language(self, language: str) -> tuple[GoldPair, ...]:
        return tuple(pair for pair in self.pairs if pair.language == language)

    def validate(self) -> None:
        """Refuse a set this code cannot score honestly (§10.13).

        Five checks, and each corresponds to a way the *number* could be wrong rather than
        the data merely being untidy:

        - **A pair naming a chunk that does not exist** scores zero recall forever, so the
          measurement degrades while looking like a regression in the pipeline.
        - **A supporting quote that is not in its own relevant chunk** makes
          citation-verifiability unreachable — the metric would report a retrieval failure
          for a labelling one.
        - **An unrecognised silo expectation** would otherwise fall through to a default and
          score the wrong layer as correct.
        - **A language with no pairs** turns the per-language split into an aggregate,
          which is precisely what §22.1 makes insufficient.
        - **A pair carrying a language the harness does not score** is counted in no language
          at all — it disappears from `counts` and from every per-language metric without a
          word, which is the shape a mislabel takes when it is *not* an `en`/`ar` typo. (The
          converse — a pair whose language is a valid `en` or `ar` but whose text is another
          language — is a semantic defect no structural check can see; it is caught by
          curation, and `ar-065` is the case that put this note here.)
        - **A duplicate id** in either file makes two rows one row, silently shrinking the
          set.
        """
        chunks = self.chunks()
        problems: list[str] = []

        document_ids = [document.id for document in self.documents]
        chunk_ids = [chunk.id for document in self.documents for chunk in document.chunks]
        pair_ids = [pair.id for pair in self.pairs]
        for label, values in (
            ("document", document_ids),
            ("chunk", chunk_ids),
            ("pair", pair_ids),
        ):
            duplicates = sorted({value for value in values if values.count(value) > 1})
            if duplicates:
                problems.append(f"duplicate {label} ids: {', '.join(duplicates)}")

        for pair in self.pairs:
            if not pair.relevant_chunk_ids:
                problems.append(f"pair {pair.id} labels no relevant chunk")
            unknown = [chunk_id for chunk_id in pair.relevant_chunk_ids if chunk_id not in chunks]
            if unknown:
                problems.append(f"pair {pair.id} names unknown chunks: {', '.join(unknown)}")
            if pair.expected_silo not in SiloExpectation.ALL:
                problems.append(
                    f"pair {pair.id} expects an unrecognised silo {pair.expected_silo!r}"
                )
            if pair.language not in LANGUAGES:
                problems.append(
                    f"pair {pair.id} carries a language the harness does not score: "
                    f"{pair.language!r}"
                )
            if not any(
                pair.supporting_quote in chunks[chunk_id].text
                for chunk_id in pair.relevant_chunk_ids
                if chunk_id in chunks
            ):
                problems.append(
                    f"pair {pair.id}'s supporting quote is in none of its relevant chunks"
                )

        for language in LANGUAGES:
            if not self.by_language(language):
                problems.append(f"the set holds no {language} pairs")

        if problems:
            raise GoldSetError("The gold set cannot be scored against:\n- " + "\n- ".join(problems))


def _rows(path: Path) -> Iterator[dict[str, Any]]:
    """One JSON object per line, skipping blanks.

    JSONL rather than one array, because the set is edited by hand and grown a pair at a
    time: a line-oriented file produces a one-line diff for a one-pair addition, and a merge
    conflict in it is resolvable.
    """
    if not path.exists():
        raise GoldSetError(f"The gold set is missing {path.name} at {path.parent}.")
    with path.open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as invalid:
                raise GoldSetError(f"{path.name} line {number} is not valid JSON.") from invalid
            if not isinstance(parsed, dict):
                raise GoldSetError(f"{path.name} line {number} is not a JSON object.")
            yield parsed


def load(directory: Path) -> GoldSet:
    """Read and validate one version of the gold set."""
    manifest_path = directory / MANIFEST_FILE
    if not manifest_path.exists():
        raise GoldSetError(f"The gold set is missing {MANIFEST_FILE} at {directory}.")
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest = Manifest(
        version=str(raw["version"]),
        description=str(raw["description"]),
        thresholds={str(name): float(value) for name, value in raw.get("thresholds", {}).items()},
    )

    documents = tuple(
        GoldDocument(
            id=str(row["id"]),
            title=str(row["title"]),
            language=str(row["language"]),
            kind=str(row["kind"]),
            source=str(row["source"]),
            licence=str(row["licence"]),
            university=row.get("university"),
            major=row.get("major"),
            licence_cleared=bool(row.get("licence_cleared", True)),
            chunks=tuple(
                GoldChunk(
                    id=str(chunk["id"]),
                    text=str(chunk["text"]),
                    page=chunk.get("page"),
                    bbox=chunk.get("bbox"),
                )
                for chunk in row["chunks"]
            ),
        )
        for row in _rows(directory / CORPUS_FILE)
    )

    pairs = tuple(
        GoldPair(
            id=str(row["id"]),
            query=str(row["query"]),
            language=str(row["language"]),
            relevant_chunk_ids=tuple(str(value) for value in row["relevant_chunk_ids"]),
            supporting_quote=str(row["supporting_quote"]),
            expected_silo=str(row.get("expected_silo", SiloExpectation.GLOBAL)),
            university=row.get("university"),
            major=row.get("major"),
        )
        for row in _rows(directory / PAIRS_FILE)
    )

    gold = GoldSet(manifest=manifest, documents=documents, pairs=pairs)
    gold.validate()
    return gold


def default_directory(root: Path) -> Path:
    """Where the current version of the set lives, relative to the repository root."""
    return root / "eval" / "gold" / CURRENT_VERSION


def counts(gold: GoldSet) -> dict[str, int]:
    """Pairs per language, for the manifest and for a run's own header."""
    return {language: len(gold.by_language(language)) for language in LANGUAGES}


def relevant_uuids(pair: GoldPair, chunks: Sequence[GoldChunk]) -> frozenset[uuid.UUID]:
    """The database ids of one pair's labelled chunks."""
    by_id = {chunk.id: chunk for chunk in chunks}
    return frozenset(
        by_id[chunk_id].uuid() for chunk_id in pair.relevant_chunk_ids if chunk_id in by_id
    )


__all__ = [
    "ARABIC",
    "CORPUS_FILE",
    "CURRENT_VERSION",
    "ENGLISH",
    "LANGUAGES",
    "MANIFEST_FILE",
    "PAIRS_FILE",
    "GoldChunk",
    "GoldDocument",
    "GoldPair",
    "GoldSet",
    "GoldSetError",
    "Manifest",
    "SiloExpectation",
    "counts",
    "default_directory",
    "load",
    "relevant_uuids",
]
