"""The v2 campaign's evidence: its shapes, its files, and the exact replay of production's order.

**Why v2 exists, and why v1 is untouched.** The tuning campaign (`eval/papers/free-stack-raw-v1.
jsonl`) recorded, for each provider, a list of works. It could not say whether an empty list was
"nothing found" or "refused", kept no credibility signal, and timed arms rather than providers.
Changing what a v1 row means would silently rewrite the evidence six committed decisions rest on, so
v2 is a new schema in a new directory (`eval/papers/free-stack-v2/`) with its own readers, and the
v1 files, their readers and their reproduction tests stand as they were.

**What a v2 row is.** One *call event* per `(arm, query, provider)`: the outcome
(`tools.free_stack_trace.Outcome`), the time split, the HTTP exchanges, and — when the provider
answered — every work it returned, in its own order, at the depth production asks
(`retrieval_candidate_limit`). Each work carries the credibility signals the provider reported, the
production identity (`canonical_id`, what fusion groups by) and the grading identity (`key`, what a
grade attaches to), the length of the text it returned, and whether it passed the language check.
The texts themselves are not in the calls file: they are large, and only the graded pool needs them
(`free-stack-v2/works-*.jsonl.gz`).

**The file is an event log, not a table.** Events are only ever appended. A later pass that
re-asks a provider that had refused appends a new event for the same cell, and the reader resolves
each cell to its best event — a measurement over a refusal, the later over the earlier. Nothing
already recorded is edited, so "arXiv was refused on Tuesday and answered on Wednesday" is
recoverable from the file.

**The replay is production's order, computed offline from the record.** `Replay.order` fuses the
recorded lists with `fusion.fuse` itself, drops what the language check would drop and what a
retraction excludes, and orders ties by `credibility.adjustment` over the recorded signals — the
stages `AcademicSource` and `candidate_ranking.rank` run, in their order, calling their functions.
It is exact for a cold `source_records` (the state of a fresh evaluation database); a warm store
adds whatever earlier turns wrote. `tests/tools/test_free_stack_replay.py` runs the same candidates
through the real `candidate_ranking.rank` against Postgres and asserts the two orders are equal.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from eulen.knowledge.external.credibility import CredibilitySignals, adjustment
from eulen.knowledge.external.fusion import fuse
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.models import SourceRecord
from eulen.knowledge.models import DocumentKind
from tools.free_stack_trace import MEASURED, Outcome
from tools.paths import REPOSITORY_ROOT

SCHEMA: Final = "free-stack-v2"
ROOT: Final = REPOSITORY_ROOT / "eval/papers/free-stack-v2"
SCRATCH: Final = ROOT / "scratch"
"""Uncommitted working files: the full text of every work any provider returned. Only the graded
pool's text is kept, in `works-*.jsonl.gz`."""

ARMS: Final[tuple[str, ...]] = ("before", "after", "english", "added-en", "added-ar")
"""The arms a calls file can hold, in the order they were introduced.

`before` is the tuning campaign's legacy request; `after` is the production request as it stood when
the held-out round ran; `english` (C4 close-out) is the English representation of an Arabic question
asked of OpenAlex and DOAJ, the two providers the `after` arm asked in Arabic — so that every
provider has an English-language list for every Arabic question, whatever the plan asked.

`added-en` and `added-ar` (C4 close-out, `FREE_STACK_CORE_S2_PREREGISTRATION.md`) are CORE and
Semantic Scholar, asked in English and in Arabic. An English question has only `added-en`, asked
as written; an Arabic question has `added-ar` (its own words) and, where the router gave English
terms, `added-en` (those terms). A provider holds one cell per arm, so the two languages are two
arms, exactly as OpenAlex's and DOAJ's are `after` and `english`."""

ADDED_PROVIDERS: Final[tuple[str, ...]] = ("core", "semanticscholar")
"""The providers the `added-en` and `added-ar` arms ask (`..._CORE_S2_PREREGISTRATION.md` §4)."""

DEFAULT_ARMS: Final[tuple[str, ...]] = ("before", "after")
"""What `discover` asks when no arm is named: the two the held-out round was designed around."""

PROVIDERS: Final[tuple[str, ...]] = ("openalex", "doaj", "crossref", "pubmed", "arxiv", "springer")
"""Every provider the campaign can ask, in `free_stack_contribution.ALL_PROVIDERS`' order."""

PAGE: Final = 10
"""The depth every metric is read at — the tuning campaign's, so a held-out figure and a tuning
figure are the same quantity."""


class Split(StrEnum):
    """Which query set a campaign ran over."""

    TUNING = "tuning"
    HELD_OUT = "heldout"
    CONFIRM = "confirm"


def calls_path(split: Split) -> Path:
    return ROOT / f"calls-{split.value}.jsonl"


def router_path(split: Split) -> Path:
    return ROOT / f"router-{split.value}.jsonl"


def texts_path(split: Split) -> Path:
    return SCRATCH / f"texts-{split.value}.jsonl"


POOL_STAGES: Final[tuple[str, ...]] = (
    "",
    "-lattice",
    "-lattice-english",
    "-lattice-english-rest",
    "-reranked",
    "-added",
    "-added-reranked",
    "-deep",
    "-enriched",
)
"""The graded pool's files, in the order they were added. The first is the held-out round's; each
later one holds only works the earlier ones did not, so once a file is committed it is never
rewritten to grow the pool: a new stage is added instead, and what was graded stays byte-for-byte
what was graded. (A stage can be rewritten while it is still uncommitted; `-reranked` was, as the
reranked pages grew.)"""


def works_path(split: Split, stage: str = "") -> Path:
    if stage not in POOL_STAGES:
        raise ValueError(f"unknown pool stage {stage!r}")
    return ROOT / f"works-{split.value}{stage}.jsonl.gz"


def works_paths(split: Split, *, enriched: bool = False) -> tuple[Path, ...]:
    """Every pool file that exists, earliest stage first. `enriched` includes the stage the
    enrichment work added (`FREE_STACK_ENRICHMENT_PREREGISTRATION.md` §5.1); every earlier output
    is read, and fingerprinted, without it."""
    return tuple(
        path
        for stage in POOL_STAGES
        if (enriched or stage != "-enriched") and (path := works_path(split, stage)).exists()
    )


def lattice_ranked_path(split: Split) -> Path:
    """The ranking stage's orders for the language-agnostic family: one line per configuration,
    query and reranker query — a separate file from `ranked_path`, whose lines describe the plan as
    shipped when the held-out round ran."""
    return ROOT / f"ranked-lattice-{split.value}.jsonl"


def grades_path(split: Split) -> Path:
    """The held-out round's grades. Append-only and, since the language-agnostic analysis began,
    closed: what that analysis graded is in `close_out_grades_path`, so this file — and the report
    computed from it — stays exactly what it was when the round was published."""
    return ROOT / f"grades-{split.value}.jsonl"


def close_out_grades_path(split: Split) -> Path:
    """The grades the language-agnostic analysis added, for pages the round never showed."""
    return ROOT / f"grades-{split.value}-close-out.jsonl"


def added_grades_path(split: Split) -> Path:
    """The grades the CORE / Semantic Scholar close-out added (see its pre-registration).

    A file of its own, like `close_out_grades_path` before it, so the language-agnostic close-out's
    decision — whose nDCG is normalised by the pool of graded works — is computed from the pool it
    was published with. The pool grew when the new sources' pages were graded, which moves every
    score's ideal; that is a property of the pool, and the earlier decision keeps the one it was
    made on.
    """
    return ROOT / f"grades-{split.value}-added.jsonl"


def enriched_grades_path(split: Split) -> Path:
    """The grades the enrichment work added (`FREE_STACK_ENRICHMENT_PREREGISTRATION.md` §5.1): pages
    of the arrival states never graded before. A file of its own for the reason `added_grades_path`
    is one — a score is normalised by the pool, and every earlier output keeps the pool it was
    published with."""
    return ROOT / f"grades-{split.value}-enriched.jsonl"


def grades_paths(split: Split, *, added: bool = False, enriched: bool = False) -> tuple[Path, ...]:
    """Every grades file that exists, earliest first. `added` includes the CORE / Semantic Scholar
    close-out's, `enriched` the enrichment work's."""
    wanted = [grades_path(split), close_out_grades_path(split)]
    if added or enriched:
        wanted.append(added_grades_path(split))
    if enriched:
        wanted.append(enriched_grades_path(split))
    return tuple(path for path in wanted if path.exists())


def added_ranked_path(split: Split) -> Path:
    """The ranking stage's orders for the larger family (CORE / Semantic Scholar close-out) and the
    deeper shortlist: a file of its own, so the earlier decision's candidate set is the one it chose
    from."""
    return ROOT / f"ranked-lattice-{split.value}-added.jsonl"


def enriched_ranked_path(split: Split) -> Path:
    """The ranking stage's orders for the enrichment work's pages: the arrival states nobody had
    ranked, and the depths nobody had run."""
    return ROOT / f"ranked-lattice-{split.value}-enriched.jsonl"


def lattice_ranked_paths(
    split: Split, *, added: bool = False, enriched: bool = False
) -> tuple[Path, ...]:
    """Every lattice ranking file that exists, earliest first."""
    wanted = [lattice_ranked_path(split)]
    if added or enriched:
        wanted.append(added_ranked_path(split))
    if enriched:
        wanted.append(enriched_ranked_path(split))
    return tuple(path for path in wanted if path.exists())


def ranked_path(split: Split) -> Path:
    return ROOT / f"ranked-{split.value}.jsonl"


def runs_path() -> Path:
    return ROOT / "runs.jsonl"


def gates_path() -> Path:
    return ROOT / "gates.jsonl"


@dataclass(frozen=True, slots=True)
class Signals:
    """The credibility signals one provider reported for one work."""

    doi: str | None = None
    external_ids: Mapping[str, str] = field(default_factory=dict)
    in_doaj: bool | None = None
    retracted: bool = False
    citation_count: int | None = None
    year: int | None = None

    @classmethod
    def of(cls, signals: CredibilitySignals | None) -> Signals | None:
        if signals is None:
            return None
        return cls(
            doi=signals.doi,
            external_ids=dict(signals.external_ids),
            in_doaj=signals.in_doaj,
            retracted=signals.retracted,
            citation_count=signals.citation_count,
            year=signals.year,
        )

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any] | None) -> Signals | None:
        if payload is None:
            return None
        return cls(
            doi=payload.get("doi"),
            external_ids=dict(payload.get("external_ids") or {}),
            in_doaj=payload.get("in_doaj"),
            retracted=bool(payload.get("retracted")),
            citation_count=payload.get("citation_count"),
            year=payload.get("year"),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "doi": self.doi,
            "external_ids": dict(self.external_ids),
            "in_doaj": self.in_doaj,
            "retracted": self.retracted,
            "citation_count": self.citation_count,
            "year": self.year,
        }

    def credibility(self) -> CredibilitySignals:
        return CredibilitySignals(
            doi=self.doi,
            external_ids=dict(self.external_ids),
            in_doaj=self.in_doaj,
            retracted=self.retracted,
            citation_count=self.citation_count,
            year=self.year,
        )


@dataclass(frozen=True, slots=True)
class WorkRef:
    """One work a provider returned, without its text."""

    key: str
    """The grading identity — what a grade attaches to (`free_stack_retrieval.key_of`)."""

    canonical_id: str
    """The production identity — what `fusion.fuse` groups by."""

    rank: int
    chars: int
    """Length of the text the provider returned. Fusion keeps the longer of two renderings of one
    work, so the length decides which rendering's signals and language check survive a merge."""

    verified: bool
    """Whether the language check `candidate_ranking.rank` ran *before C4* would keep this work.

    A recorded fact about the historical gate, not a property production still has: C4 replaced the
    check with `LanguageResolver`, which relabels and drops nothing (`eulen/knowledge/external/
    language.py`). It is kept because the held-out round was measured under that gate and must stay
    reproducible, and because the gate's cost is itself a finding."""

    signals: Signals | None = None

    language: str | None = None
    """The language the work's own title and abstract are written in (`LanguageResolver`), where
    the recorder knew it — absent from evidence recorded before C4."""

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "key": self.key,
            "canonical_id": self.canonical_id,
            "rank": self.rank,
            "chars": self.chars,
            "verified": self.verified,
            "signals": self.signals.as_dict() if self.signals else None,
        }
        if self.language is not None:
            payload["language"] = self.language
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> WorkRef:
        return cls(
            key=str(payload["key"]),
            canonical_id=str(payload["canonical_id"]),
            rank=int(payload["rank"]),
            chars=int(payload["chars"]),
            verified=bool(payload["verified"]),
            signals=Signals.from_dict(payload.get("signals")),
            language=(str(payload["language"]) if payload.get("language") is not None else None),
        )


NO_MATCH_PROVIDERS: Final[Mapping[str, int]] = {"springer": 404}
"""Providers that answer a query with no hits by an error status rather than an empty list, and
the status. Springer's open-access API answers `404` with "No data was found for the given query"
(measured 2026-09-30, `eulen/knowledge/external/providers/springer.py`)."""


def interpreted(event: Mapping[str, Any]) -> tuple[Outcome, bool]:
    """The outcome an event means, and whether that differs from the one it was recorded with.

    The tuning campaign's `before` arm reads only the HTTP status of code it does not own, and that
    code returns an empty list for any non-200. A provider that says "nothing matched" with an error
    status was therefore recorded as `failed`, which is a missing cell, when it had answered — the
    collection was searched and held nothing. The log is append-only and is not edited; this is
    where the meaning is restored, in one place, and `Cell.reinterpreted` carries the fact so the
    report can say how many cells were read this way.

    Only an event whose every attempt ended in the provider's no-match status is reinterpreted: a
    mixed history is a failure.
    """
    recorded = Outcome(event["outcome"])
    status = NO_MATCH_PROVIDERS.get(str(event["provider"]))
    attempts = event.get("attempts") or ()
    if (
        recorded is Outcome.FAILED
        and status is not None
        and attempts
        and all(attempt.get("status") == status for attempt in attempts)
    ):
        return Outcome.EMPTY, True
    return recorded, False


@dataclass(frozen=True, slots=True)
class Cell:
    """What one provider did for one query in one arm."""

    provider: str
    outcome: Outcome
    works: tuple[WorkRef, ...] = ()
    extra: bool = False
    """Asked outside the production plan, for measurement: a provider the plan does not consult."""

    wait_ms: int = 0
    call_ms: int | None = None
    started_at: str | None = None
    attempts: tuple[Mapping[str, Any], ...] = ()
    note: str | None = None
    reinterpreted: bool = False
    """Whether `outcome` is what the event *means* rather than what it was recorded as."""

    @property
    def measured(self) -> bool:
        return self.outcome in MEASURED

    @classmethod
    def from_event(cls, event: Mapping[str, Any]) -> Cell:
        outcome, reinterpreted = interpreted(event)
        return cls(
            provider=str(event["provider"]),
            outcome=outcome,
            reinterpreted=reinterpreted,
            works=tuple(WorkRef.from_dict(work) for work in event.get("works") or ()),
            extra=bool(event.get("extra")),
            wait_ms=int(event.get("wait_ms") or 0),
            call_ms=event.get("call_ms"),
            started_at=event.get("started_at"),
            attempts=tuple(event.get("attempts") or ()),
            note=event.get("note"),
        )


@dataclass(frozen=True, slots=True)
class QueryRecord:
    """One query's recorded retrieval: its language as asked and every arm's cells."""

    query_id: str
    language: str
    asked_language: str
    arms: Mapping[str, Mapping[str, Cell]]

    def cells(self, arm: str) -> Mapping[str, Cell]:
        return self.arms.get(arm, {})


def _better(candidate: Cell, held: Cell) -> bool:
    """Whether `candidate` should replace `held` for the same cell.

    A measurement always beats a non-measurement, however early; between two of the same kind the
    later event wins, because it is the more recent statement about the same question.
    """
    return candidate.measured or not held.measured


def load_events(path: Path) -> Iterator[dict[str, Any]]:
    """Every line of an event log, in file order."""
    if not path.exists():
        return
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


def evidence_year(split_: Split, runs: Iterable[Mapping[str, Any]]) -> int:
    """The calendar year a split's evidence was recorded in, which credibility recency is read at.

    The year its discovery ran in; for a split nothing was discovered on (the tuning split's only
    run is the router's), the year of the runs it does have. It is never the clock's: evidence read
    again in a later year has to give the same pages and the same bytes.
    """
    headers = list(runs)
    discovered = [header for header in headers if header.get("stage") == "discover"]
    years = [int(header["now_year"]) for header in discovered or headers]
    if not years:
        raise ValueError(f"no recorded run of the {split_.value} split says what year it ran in")
    return max(years)


def load_calls(path: Path) -> dict[str, QueryRecord]:
    """A calls file resolved to one `QueryRecord` per query."""
    cells: dict[tuple[str, str], dict[str, Cell]] = {}
    languages: dict[str, tuple[str, str]] = {}
    for event in load_events(path):
        if event.get("kind") != "call":
            continue
        query_id = str(event["query_id"])
        cell = Cell.from_event(event)
        arm = str(event["arm"])
        held = cells.setdefault((query_id, arm), {}).get(cell.provider)
        if held is None or _better(cell, held):
            cells[(query_id, arm)][cell.provider] = cell
        languages[query_id] = (str(event["language"]), str(event["asked_language"]))
    records: dict[str, QueryRecord] = {}
    for query_id, (language, asked) in languages.items():
        records[query_id] = QueryRecord(
            query_id=query_id,
            language=language,
            asked_language=asked,
            arms={arm: cells[(query_id, arm)] for arm in ARMS if (query_id, arm) in cells},
        )
    return records


def load_grades(path: Path) -> dict[tuple[str, str], int]:
    """`(query_id, key) -> grade` — `-1` is an ungraded pair, never a zero."""
    return {
        (str(event["query_id"]), str(event["key"])): int(event["grade"])
        for event in load_events(path)
    }


def load_all_grades(
    split: Split, *, added: bool = False, enriched: bool = False
) -> dict[tuple[str, str], int]:
    """The held-out round's grades and the close-out's together; the latest line for a pair wins.

    `added` also reads the later close-out's, which only the analyses that score the larger family
    do, and `enriched` the enrichment work's: every earlier decision is computed from the pool it
    was published with.
    """
    merged: dict[tuple[str, str], int] = {}
    for path in grades_paths(split, added=added, enriched=enriched):
        merged.update(load_grades(path))
    return merged


# ------------------------------------------------------------------- the replay ---


def _stand_in(work: WorkRef, language: str) -> ExternalCandidate:
    """A recorded work as the candidate `fusion.fuse` operates on.

    Fusion reads three things: the identity (`canonical_id`), the text's *length* (to keep the
    longer rendering of a work two providers both returned), and the signals (to merge them). The
    text itself is never read, so a string of the recorded length stands for it — the same length,
    hence the same merge, without carrying twenty thousand characters of abstract per work through
    an offline analysis.
    """
    return ExternalCandidate(
        canonical_id=work.canonical_id,
        title=work.key,
        text=" " * work.chars,
        language=language,
        kind=DocumentKind.PAPER,
        signals=work.signals.credibility() if work.signals else None,
    )


@dataclass(frozen=True, slots=True)
class Ranked:
    """One work on a replayed page."""

    key: str
    score: float
    credibility: float


class Replay:
    """`AcademicSource`'s order for one query, replayable over any subset of its providers.

    Built once per query so the stand-in candidates are made once, not once per subset — the pool
    below asks for the order of all 63 non-empty subsets of six providers.
    """

    def __init__(self, cells: Mapping[str, Cell], *, language: str, now_year: int) -> None:
        self._cells = {name: cell for name, cell in cells.items() if cell.measured}
        self._now_year = now_year
        self._figures: dict[tuple[bool | None, int | None, int | None], float] = {}
        self._candidates = {
            name: tuple(_stand_in(work, language) for work in cell.works)
            for name, cell in self._cells.items()
        }

    def _credibility(self, signals: CredibilitySignals | None) -> float:
        """`adjustment(source_record(signals))`, computed once per distinct reading.

        `adjustment` reads a record's DOAJ membership, citation count and year and nothing else,
        and `source_record` copies those from the signals unchanged, so those three facts decide
        the figure. Building an ORM row per candidate per subset was most of `order`'s cost
        (measured: 1.8 million rows, about 60 s of a 300 s `decide.build`); one figure per
        distinct triple is the same number.
        """
        if signals is None:
            return adjustment(None, now_year=self._now_year)
        reading = (signals.in_doaj, signals.citation_count, signals.year)
        figure = self._figures.get(reading)
        if figure is None:
            figure = adjustment(source_record(signals), now_year=self._now_year)
            self._figures[reading] = figure
        return figure

    def order(
        self,
        providers: Sequence[str],
        weights: Mapping[str, float],
        *,
        refine: bool = True,
        language_gate: bool = False,
    ) -> tuple[Ranked, ...]:
        """The page `AcademicSource` would put in front of `_rank`'s output, from `providers`.

        Stage by stage, as production runs them:

        1. **Fuse** the providers' lists (`fusion.fuse`, reciprocal-rank, the plan's weights). A
           provider that was not a measurement contributes nothing — exactly what production does
           with one that was refused.
        2. **Language** (`candidate_ranking.rank`, stage 1): production relabels a candidate from
           its own text and drops nothing (C4), so by default this stage does nothing. With
           `language_gate=True` it is the check production ran *before* C4 — a fused work is
           dropped when the rendering fusion kept, the longest with an earlier provider first on
           a tie, failed it — which is how the held-out round's arms were measured and stay
           reproducible.
        3. **Retraction** (stage 4): a work whose merged signals say retracted is dropped.
        4. **Order** by fused score, ties by the credibility figure computed from the merged
           signals (`credibility.adjustment`), and ties on both by the fused order. With
           `refine=False` the credibility figure is ignored, which is the order fusion alone gives
           — the counterfactual that says what the signals contribute.
        5. **Deduplicate by grading key**, keeping the first: two production identities for one
           work are one work to a grade.
        """
        chosen = [name for name in providers if name in self._cells]
        if not chosen:
            return ()
        held: dict[str, tuple[int, bool]] = {}
        keys: dict[str, str] = {}
        for name in chosen:
            for work in self._cells[name].works:
                keys[work.canonical_id] = work.key
                current = held.get(work.canonical_id)
                if current is None or work.chars > current[0]:
                    held[work.canonical_id] = (work.chars, work.verified)
        fused = fuse({name: self._candidates[name] for name in chosen}, weights=weights)
        scored = [
            Ranked(
                key=keys[candidate.canonical_id],
                score=candidate.score,
                credibility=self._credibility(candidate.signals),
            )
            for candidate in fused
            if (not language_gate or held[candidate.canonical_id][1])
            and not (candidate.signals is not None and candidate.signals.retracted)
        ]
        scored.sort(key=lambda item: (-item.score, -item.credibility if refine else 0.0))
        seen: set[str] = set()
        page: list[Ranked] = []
        for item in scored:
            if item.key not in seen:
                seen.add(item.key)
                page.append(item)
        return tuple(page)


def source_record(signals: CredibilitySignals | None) -> SourceRecord | None:
    """The `source_records` row a cold store would hold for these signals.

    Built without a session: `adjustment` reads three attributes of it and writes nothing, and a
    row that was never added to one is just an object.
    """
    if signals is None:
        return None
    return SourceRecord(
        doi=signals.doi,
        external_ids=dict(signals.external_ids),
        in_doaj=signals.in_doaj,
        retracted=signals.retracted,
        citation_count=signals.citation_count,
        year=signals.year,
    )


def subsets(providers: Sequence[str]) -> Iterator[tuple[str, ...]]:
    """Every non-empty subset of `providers`, in a fixed order (a bitmask over the given order)."""
    count = len(providers)
    for mask in range(1, 1 << count):
        yield tuple(providers[bit] for bit in range(count) if mask >> bit & 1)


def pool_keys(
    cells: Mapping[str, Cell],
    providers: Sequence[str],
    weights: Mapping[str, float],
    *,
    language: str,
    now_year: int,
    production: Sequence[str],
    shortlist: int,
    language_gate: bool = False,
) -> set[str]:
    """The works a derived arm could put on a page: everything that needs a grade.

    `language_gate` is the production the pool is being made for: the held-out round's pool was
    made under the language check production had then (`True`), which dropped English works from an
    Arabic turn, and regenerating it must reproduce that.

    An ungraded work is scored as irrelevant, so a pool that missed a work some derived arm ranks
    would credit that arm with zero for a reason that has nothing to do with its order — the trap
    that overstated the translated arm by 0.100 in the tuning campaign. The pool is therefore the
    widest set any subset's page can hold: the top `PAGE` of every non-empty subset of `providers`,
    and the top `shortlist` of the production plan's own order, which is what the reranker sees.
    """
    replay = Replay(cells, language=language, now_year=now_year)
    keys: set[str] = set()
    for chosen in subsets(providers):
        keys.update(
            item.key for item in replay.order(chosen, weights, language_gate=language_gate)[:PAGE]
        )
    keys.update(
        item.key
        for item in replay.order(production, weights, language_gate=language_gate)[:shortlist]
    )
    return keys


def measured_providers(cells: Mapping[str, Cell]) -> tuple[str, ...]:
    """The providers that were actually asked and replied, in campaign order."""
    return tuple(name for name in PROVIDERS if name in cells and cells[name].measured)


def chunks(items: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    """`items` in consecutive runs of at most `size`."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


__all__ = [
    "ADDED_PROVIDERS",
    "ARMS",
    "DEFAULT_ARMS",
    "PAGE",
    "POOL_STAGES",
    "PROVIDERS",
    "ROOT",
    "SCHEMA",
    "SCRATCH",
    "Cell",
    "QueryRecord",
    "Ranked",
    "Replay",
    "Signals",
    "Split",
    "WorkRef",
    "added_grades_path",
    "added_ranked_path",
    "calls_path",
    "chunks",
    "close_out_grades_path",
    "enriched_grades_path",
    "enriched_ranked_path",
    "gates_path",
    "grades_path",
    "grades_paths",
    "lattice_ranked_path",
    "lattice_ranked_paths",
    "load_all_grades",
    "load_calls",
    "load_events",
    "load_grades",
    "measured_providers",
    "pool_keys",
    "ranked_path",
    "router_path",
    "runs_path",
    "source_record",
    "subsets",
    "texts_path",
    "works_path",
    "works_paths",
]
