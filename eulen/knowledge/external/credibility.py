"""§10.7's credibility signals, and §32.40's exclusion (§10.5, §10.7, §25.3, §32.40).

**Credibility here is a heuristic proxy, deliberately — not a paid subscription and not an
accepted gap** (§10.7). No free, API-accessible predatory-journal blocklist exists: Beall's
List is defunct and Cabells, the main paid successor, has no confirmed API. What Eulen
builds instead is everything that is both free and live:

| Signal | Source | Effect |
|---|---|---|
| Retraction | Crossref / Retraction Watch | **Excluded from grounding entirely** |
| DOAJ membership | DOAJ | A positive legitimacy signal |
| Citation count | OpenAlex, Crossref | Orders ties, log-scaled |
| Recency | Any provider's year | Orders ties, recent-favouring |

**Retraction is exclusion, not down-ranking, and that is the decision rather than a strict
reading of one** (§32.40). Down-ranking still permits a retracted paper to ground a claim —
it only makes it less likely — which is precisely the failure the signal exists to prevent.
A student citing a withdrawn study in coursework is the concrete harm, and it is not
mitigated by that study having ranked fourth instead of first. `excluded` is therefore
consulted *before* ranking, and a retracted record is removed from the candidate set rather
than penalised inside it.

**A flag covers every name the paper goes by.** Providers name one paper differently: by its DOI, by
its PMID, by their own number. A stored row, or a provider's report in this turn, that gives two
names together links them, and a flag under any name excludes every candidate linked to it, through
however many rows and reports. **A row never loses a name** (`SourceRecord.external_ids`), so what a
turn writes tells a later one the same, and the one flag a provider or the sweep set is the one
there is to clear: no name is ever flagged for being linked to it.

**So a wrong identifier keeps a good paper out for good.** Where a provider once gave a good paper a
name that a retracted one also has, both are out until that name is removed from the good paper's
row by hand (`OPERATIONS.md` §5), although no provider gives it any more. That is accepted, and the
side to err on: one source fewer, rather than a withdrawn study in a student's coursework.

**The scheduled refresh is what makes exclusion hold over time** (§32.40, §24.1). A source
can become retracted after Eulen first cited it, so a status read once at first encounter
would keep citing a withdrawn paper indefinitely. `jobs.py` re-asks Crossref on a schedule,
oldest belief first.

**`in_doaj` is three-valued and the third value is load-bearing** (§32.44). `None` means *not
checked*, which is not the same fact as "not in DOAJ" — and collapsing them would let one
unreachable DOAJ turn every source in a result set into an apparent non-member, silently
reordering a student's evidence with nothing in the telemetry to show it happened.

**How these compose is the caller's decision, and the external rungs' decision is a refinement
rather than an addition.** `ranking.blend` folds its own quality signals into a `[0, 1]` score
because its arms are normalised onto that scale. The external rungs' scores are not on any such
scale — the academic rung's is a reciprocal-rank sum of about `1/60` — so `candidate_ranking.rank`
composes these figures as a *refinement of the relevance order*: they decide the order within a
set of passages the spine cannot separate (identical scores) and never reorder one it can. The
ceiling below is what keeps any single signal from dominating that comparison.

**Every weight here is small on purpose.** These are signals about a *source*, not about
whether it answers the question, and a boost large enough to lift an irrelevant
highly-cited paper above a relevant recent one would be optimising the wrong thing.
Relevance is the reranker's judgement; this is a thumb on the scale between candidates that
already answer.
"""

from __future__ import annotations

import math
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final
from urllib.parse import unquote

from sqlalchemy import Select, Text, and_, case, cast, func, not_, or_, select
from sqlalchemy.dialects.postgresql import ARRAY, Insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from eulen.knowledge.external.models import SourceRecord

DOAJ_BOOST: Final = 0.04
"""What confirmed DOAJ membership adds to a candidate's score (§10.7).

DOAJ vets a journal's editorial process, licensing and transparency before listing it, which
makes membership the only *positive* legitimacy signal in this stack that rests on somebody
having actually looked. Small because it says the venue is legitimate, not that the paper
answers the question — and an absent membership is not evidence of the opposite, since
plenty of reputable journals are simply not open access.
"""

CITATION_BOOST_CEILING: Final = 0.06
"""The most citation count can add (§10.7).

Capped because citations are a lagging, field-dependent measure: a 2026 paper in a small
field and a 1998 paper in molecular biology are not comparable on this axis, and an
uncapped boost would make Eulen systematically prefer old, well-known work to current work
— which is close to the opposite of what a student researching a current question needs.
"""

CITATION_SCALE: Final = 1000.0
"""The count at which the citation boost reaches its ceiling.

Log-scaled, so the first ten citations are worth far more than the difference between four
hundred and five hundred. That matches how the signal actually carries information: being
cited at all separates a paper from the long tail, while being cited a great deal separates
it mostly from other well-cited papers.
"""

PUBLIC_SCHEMES: Final = ("pmid", "pmcid")
"""The identifiers other than a DOI that anybody can look a work up by, in the order they are
preferred. Every other scheme is one vendor's own numbering."""

ROW_NAMES: Final = 32
"""The most names one row keeps besides its DOI, the earliest first. A paper goes by about six, and
one repository may hold it under several numbers of its own. A name past this is not stored, so a
provider that later gives it alone is not known to mean this paper."""

NAME_ROWS: Final = 20
LINK_ROUNDS: Final = 6
LINKED_ROWS: Final = 2000
"""How far `linked` follows names: the rows one name may bring, the queries in a row, and the rows
one query reads. A name that names more works than that names none, and a link through more rows
than that is a provider's mistake; without a bound either took all of a rung's time. Two or three
queries follow every link between real records."""

NAME_LENGTH: Final = 512
"""The longest DOI or other identifier. Real ones are far shorter, and Postgres refuses to index a
DOI of a few thousand characters, with the write of every other report beside it."""

COUNT_LIMIT: Final = 2**31
"""What a citation count or a year is below, as Postgres's `integer` is."""

RECENCY_BOOST_CEILING: Final = 0.04
RECENCY_HALF_LIFE_YEARS: Final = 8.0
"""§10.7's recency re-ranking, as a decay rather than a cliff.

A half-life rather than a cutoff because the value of recency is continuous and
field-dependent: a five-year-old clinical trial is stale and a five-year-old proof is not.
Eight years is long enough that foundational work is not pushed under current work, short
enough that a current answer is preferred where both exist.
"""


@dataclass(frozen=True, slots=True)
class CredibilitySignals:
    """What a provider told Eulen about one work.

    Assembled from whichever providers answered — OpenAlex supplies citation counts, DOAJ
    supplies membership, Crossref supplies retraction — and merged into one `source_records`
    row so a later turn reads one fact rather than re-asking three services.
    """

    doi: str | None = None
    external_ids: Mapping[str, str] = field(default_factory=dict)
    in_doaj: bool | None = None
    retracted: bool = False
    citation_count: int | None = None
    year: int | None = None
    also: tuple[str, ...] = ()
    """Further names (`keys`), where several reports of one work are held as one and give it two of
    a scheme."""

    def __post_init__(self) -> None:
        """Each identifier in its one spelling, and nothing that cannot be stored, so that no
        caller has to see to it.

        An arXiv id is a DOI: arXiv registers `10.48550/arXiv.<id>` for every deposit, and
        OpenAlex names a preprint by that DOI alone."""
        ids = {scheme: _spelt(scheme, value) for scheme, value in self.external_ids.items()}
        ids = {scheme: value for scheme, value in ids.items() if 0 < len(value) <= NAME_LENGTH}
        arxiv = f"10.48550/arXiv.{ids['arxiv']}" if "arxiv" in ids else None
        object.__setattr__(self, "external_ids", ids)
        object.__setattr__(self, "doi", normalise_doi(self.doi) or normalise_doi(arxiv))
        for name in ("citation_count", "year"):
            value = getattr(self, name)
            if value is not None and not 0 <= value < COUNT_LIMIT:
                object.__setattr__(self, name, None)

    @property
    def keys(self) -> tuple[str, ...]:
        """Every identifier this work is known by, scheme-prefixed so `openalex:W123` and
        `mag:W123` cannot collide. The first is the one it is filed under (`key`).

        DOI first because it is the one identifier every provider in §10.7's stack agrees on,
        then the other public ones, and a vendor's own numbering last: two providers that found
        one paper then file it in one place.
        """
        schemes = (*PUBLIC_SCHEMES, *sorted(self.external_ids.keys() - {*PUBLIC_SCHEMES}))
        named = [
            ("doi", self.doi),
            *((scheme, self.external_ids.get(scheme)) for scheme in schemes),
        ]
        given = (f"{scheme}:{value}" for scheme, value in named if value)
        return tuple(dict.fromkeys((*given, *self.also)))

    @property
    def key(self) -> str | None:
        """The identifier this work is stored under. `None` for a work with no identifier at
        all, which is storable but not re-findable — and is therefore not stored, since a row
        nothing can look up is a row that only grows."""
        return next(iter(self.keys), None)


@dataclass(frozen=True, slots=True)
class FlaggedWork:
    """A stored retraction flag, with the identifiers the sources that could withdraw it are
    asked by: Crossref by DOI, OpenAlex by DOI or, where the work has none, by its own id."""

    id: uuid.UUID
    doi: str | None
    openalex: str | None


NO_RECORD: Final = "?"
"""What `SourceRecord.title` holds of a work Crossref was asked about and gave no record of. Not the
empty title, which is a record's own answer: this one is asked again (`CredibilityStore.untitled`).
It is the title of nothing (`uploaded_papers.MIN_TITLE`)."""

_RESOLVER_PREFIX: Final = re.compile(r"(?:https?://)?(?:(?:dx|www)\.)?doi\.org/", re.IGNORECASE)
"""A DOI resolver's address, with or without a scheme and under any of its hosts.

`dx.` is the legacy resolver host and `www.` is the one browsers are sent to; both, and the
scheme-less form a reference manager writes into a `UR` or `url` field, name the same
resolver as `https://doi.org/`."""

_LABEL_PREFIX: Final = re.compile(r"(?:urn:)?doi:\s*", re.IGNORECASE)
"""The `doi:` label (`DOI: 10.…`, `urn:doi:10.…`) a citation style or an export writes in front
of a bare DOI. The space after the colon is the style's, not the identifier's."""

_DOI_SHAPE: Final = re.compile(r"10\.\d+(?:\.\d+)*/.+")
"""What a DOI is: the directory indicator `10.`, a registrant code of digits (which a registrant
may subdivide with further dotted digits), a `/`, and a suffix. The DOI Handbook sets no bound
on either part and allows any printable character in the suffix, a space included — Eulen's own
provider records carry registered DOIs such as `10.59151/.vi4 & 5.72` — so none is imposed
here; a value without this shape is not a DOI."""


def normalise_doi(value: str | None) -> str | None:
    """A DOI in the one form `source_records.doi` stores, or `None` where `value` is not one.

    Lower-cased because a DOI is case-insensitive by specification, and stripped of every
    wrapper providers and reference managers put around it — Crossref returns the bare form,
    OpenAlex returns the `https://doi.org/` form, older records carry the `dx.doi.org` host,
    and an export may write `doi.org/…` with no scheme, `DOI: …` with a space, or `urn:doi:…`.
    Storing two spellings would give one work two rows and make the retraction answer depend on
    which provider found it, which is the one answer in this module that must be
    single-valued.

    **A resolver link is a URL, and is read as one.** Its query and fragment are the link's, not
    the identifier's (`doi.org` itself requires a `?` or `#` inside a DOI to be percent-encoded),
    and what is left is percent-decoded, because `10.1000%2Fabc` is how a link spells
    `10.1000/abc`. A bare DOI is not a URL and is left exactly as given, so a `?` or `%` that is
    part of the identifier is kept.

    **A value that is not a DOI is `None`, not a string that merely looks canonical.** This used
    to return whatever was left once the known prefixes were gone, so a publisher URL or a
    free-text `n/a` came back as a "DOI" and was stored, compared and looked up as one.

    **Every spelling is enumerated by a test**, because the failure mode is silent: a missed
    spelling does not raise, it creates a duplicate row that §32.40's exclusion then only half
    applies to.
    """
    if not value:
        return None
    candidate = value.strip()
    while True:
        resolver = _RESOLVER_PREFIX.match(candidate)
        label = _LABEL_PREFIX.match(candidate)
        if resolver is not None:
            candidate = candidate[resolver.end() :].partition("#")[0].partition("?")[0]
            candidate = unquote(candidate).strip()
        elif label is not None:
            candidate = candidate[label.end() :].strip()
        else:
            break
    candidate = candidate.casefold().strip("/")
    if len(candidate) > NAME_LENGTH:
        return None
    return candidate if _DOI_SHAPE.fullmatch(candidate) else None


def _spelt(scheme: str, value: str) -> str:
    """An identifier in the one spelling Eulen files it under.

    PubMed Central's own number is written with and without its `PMC`, by the provider's habit."""
    return re.sub(r"^PMC", "", value, flags=re.IGNORECASE) if scheme == "pmcid" else value


def excluded(record: SourceRecord | None) -> bool:
    """Whether this source may not ground an answer at all (§32.40).

    **The only hard gate in this module.** Everything else adjusts a score; this removes a
    candidate. A record Eulen has never seen is not excluded — absence of a retraction record
    is not evidence of retraction, and refusing every unseen source would exclude the whole
    open-access corpus on its first encounter.
    """
    return record is not None and record.retracted


def adjustment(record: SourceRecord | None, *, now_year: int) -> float:
    """§10.5's stage-3 credibility figure for one candidate (§10.7).

    Bounded by construction: at most `DOAJ_BOOST + CITATION_BOOST_CEILING +
    RECENCY_BOOST_CEILING`, which is 0.14. It is a preference between sources of *comparable
    relevance*, and `candidate_ranking.rank` composes it that way — as the order within a set of
    passages whose relevance scores are identical, never as a term added to a relevance score.
    The external rungs' scores share no scale with `[0, 1]` (the academic rung's is a
    reciprocal-rank sum of about `1/60`), so there is no such thing as adding them.

    Returns `0.0` for a source with no record. An unknown source is treated as ordinary
    rather than as suspect: §10.7's signals are *positive* ones, and penalising their absence
    would make every paper Eulen has not yet catalogued rank below every one it has, which is
    a bias about Eulen's own coverage rather than about the literature.
    """
    if record is None:
        return 0.0
    score = 0.0
    if record.in_doaj is True:
        score += DOAJ_BOOST
    if record.citation_count is not None and record.citation_count > 0:
        # `log1p` over a scale, so zero citations contribute nothing and the curve is
        # steepest where the signal is most informative.
        share = math.log1p(record.citation_count) / math.log1p(CITATION_SCALE)
        score += CITATION_BOOST_CEILING * min(1.0, share)
    if record.year is not None:
        age = max(0, now_year - record.year)
        score += RECENCY_BOOST_CEILING * (0.5 ** (age / RECENCY_HALF_LIFE_YEARS))
    return score


def _naming(names: Sequence[str]) -> Select[tuple[SourceRecord]]:
    """The records that hold one of these `scheme:value` names, up to one more than `LINKED_ROWS`.

    Under a key of its own or, in a row stored before names were kept so, as its scheme's value,
    which for a PMCID may have its `PMC`. Each record is read as it is now: one this session has
    read before may have been written to while it waited for another.
    """
    parts = [name.split(":", 1) for name in names]
    latest = [{scheme: value} for scheme, value in parts if scheme != "doi"]
    latest += [{scheme: f"PMC{value}"} for scheme, value in parts if scheme == "pmcid"]
    ids = SourceRecord.external_ids
    return (
        select(SourceRecord)
        .where(
            or_(
                SourceRecord.doi.in_([value for scheme, value in parts if scheme == "doi"]),
                ids.has_any(cast(names, ARRAY(Text))),
                *(ids.contains(held) for held in latest),
            )
        )
        .limit(LINKED_ROWS + 1)
        .execution_options(populate_existing=True)
    )


def _names(row: SourceRecord) -> tuple[str, ...]:
    """The `scheme:value` names a row holds (`SourceRecord.external_ids`), the DOI first and then
    those that have a key of their own."""
    ids = row.external_ids or {}
    own = [name for name, value in ids.items() if value is True]
    latest = [
        f"{scheme}:{_spelt(scheme, value)}"
        for scheme, value in ids.items()
        if isinstance(value, str) and value
    ]
    return tuple(dict.fromkeys((*([f"doi:{row.doi}"] if row.doi else ()), *own, *latest)))


def _spread[T](claims: Sequence[tuple[tuple[str, ...], T | None]]) -> dict[str, T]:
    """Every name that is linked to one of a claim that has a value, and that value.

    A claim is the names one row or one report gives a paper. The first value to reach a name is
    the one it keeps.
    """
    found: dict[str, T] = {}
    for names, value in claims:
        if value is not None:
            for name in names:
                found.setdefault(name, value)
    growing = bool(found)
    while growing:
        growing = False
        for names, _ in claims:
            reached = next((found[name] for name in names if name in found), None)
            if reached is not None and any(name not in found for name in names):
                growing = True
                for name in names:
                    found.setdefault(name, reached)
    return found


def by_paper(reported: Sequence[CredibilitySignals]) -> list[list[CredibilitySignals]]:
    """`reported`, those of one paper together and the paper reported first before the others. Two
    are of one paper where a name links them, through however many of the others."""
    names = [each.keys for each in reported]
    holders: defaultdict[str, list[int]] = defaultdict(list)
    for place, keys in enumerate(names):
        for name in keys:
            holders[name].append(place)
    papers, seen = [], set[int]()
    for first in range(len(reported)):
        if first in seen:
            continue
        seen.add(first)
        paper = [first]
        for place in paper:  # It grows while it is read.
            for name in names[place]:
                new = [other for other in holders.pop(name, ()) if other not in seen]
                seen.update(new)
                paper += new
        papers.append([reported[place] for place in paper])
    return papers


@dataclass(frozen=True, slots=True)
class Linked:
    """What `CredibilityStore.linked` read."""

    rows: Sequence[SourceRecord] = ()
    unread: Collection[str] = ()
    """The names it did not follow to every row that holds them. A paper linked to one may be
    linked to a flag too, so it is not used."""


@dataclass(frozen=True, slots=True)
class _Filed:
    """What one turn's providers said between them about the work of one row."""

    id: uuid.UUID
    """The stored row's, or a new one."""
    doi: str | None
    signals: CredibilitySignals
    row: SourceRecord | None


def _filed(rows: Sequence[SourceRecord], reported: Sequence[CredibilitySignals]) -> list[_Filed]:
    """`reported`, one entry for each row it belongs to. `rows` is what `linked` answered.

    The works that name a DOI come first, so that one another provider knows by its PMID alone is
    filed with them, and not in an older row that knows no DOI either.
    """
    holders = _holders(rows)
    filed: dict[str, _Filed] = {}
    met: dict[str, str] = {}
    for signals in sorted(reported, key=lambda signals: signals.doi is None):
        key = signals.key
        if key is None:
            continue
        row = holders.get(key)
        doi = signals.doi or (row.doi if row is not None else None)
        if doi is not None:
            place = f"doi:{doi}"
        else:
            place = met.get(key) or (f"id:{row.id}" if row is not None else key)
        held = filed.get(place)
        if held is None:
            held = _Filed(row.id if row is not None else uuid.uuid4(), doi, signals, row)
        else:
            held = replace(held, signals=_joined(held.signals, signals))
        filed[place] = held
        for other in signals.keys:
            met.setdefault(other, place)
    return list(filed.values())


def _external_ids(work: _Filed) -> dict[str, str | bool]:
    """What `work` adds to its row's `external_ids`: each scheme's latest value, and every name the
    row or the providers gave under a key of its own, which no merge can overwrite."""
    before = _names(work.row) if work.row is not None else ()
    names = [
        name for name in dict.fromkeys((*before, *work.signals.keys)) if name != f"doi:{work.doi}"
    ]
    return {**work.signals.external_ids, **dict.fromkeys(names[:ROW_NAMES], True)}


def _after(work: _Filed) -> SourceRecord:
    """The row `work` belongs to, as it is once `work` is merged into it (`_merging`)."""
    ids, said = _external_ids(work), work.signals
    row = work.row or SourceRecord(external_ids={}, retracted=False)
    kept = row.retracted and not said.retracted
    return SourceRecord(
        id=work.id,
        doi=work.doi,
        external_ids={**ids, **row.external_ids} if kept else {**row.external_ids, **ids},
        in_doaj=_later(row.in_doaj, said.in_doaj),
        retracted=row.retracted or said.retracted,
        citation_count=_later(row.citation_count, said.citation_count),
        year=_later(row.year, said.year),
    )


def _later[T](first: T | None, then: T | None) -> T | None:
    return first if then is None else then


def _joined(first: CredibilitySignals, then: CredibilitySignals) -> CredibilitySignals:
    """Two reports of one work as one: the later answer where both gave one, and a flag from
    either, with the identifiers of the work it was put on (`oldest_retractions`)."""
    earlier, latest = (then, first) if first.retracted and not then.retracted else (first, then)
    return CredibilitySignals(
        doi=first.doi or then.doi,
        external_ids={**earlier.external_ids, **latest.external_ids},
        in_doaj=_later(first.in_doaj, then.in_doaj),
        retracted=first.retracted or then.retracted,
        citation_count=_later(first.citation_count, then.citation_count),
        year=_later(first.year, then.year),
        also=(*first.keys, *then.keys),
    )


def _merging(
    conflict: InstrumentedAttribute[Any], works: Sequence[_Filed], *, now: datetime
) -> Insert:
    """Insert `works`, or merge each into the row that already holds its `conflict`
    (`CredibilityStore.record`)."""
    insert = pg_insert(SourceRecord).values(
        [
            {
                # A row found by its DOI keeps its own id; this one is for a row that is new.
                "id": work.id if work.doi is None else uuid.uuid4(),
                "doi": work.doi,
                "external_ids": _external_ids(work),
                "in_doaj": work.signals.in_doaj,
                "retracted": work.signals.retracted,
                "citation_count": work.signals.citation_count,
                "year": work.signals.year,
                "fetched_at": now,
            }
            for work in works
        ]
    )
    new = insert.excluded
    ids = SourceRecord.external_ids
    return insert.on_conflict_do_update(
        index_elements=[conflict],
        set_={
            # A flagged work keeps the OpenAlex id it was flagged by, which the sweep asks for.
            "external_ids": case(
                (and_(SourceRecord.retracted, not_(new.retracted)), new.external_ids.op("||")(ids)),
                else_=ids.op("||")(new.external_ids),
            ),
            "in_doaj": func.coalesce(new.in_doaj, SourceRecord.in_doaj),
            "retracted": or_(SourceRecord.retracted, new.retracted),
            "citation_count": func.coalesce(new.citation_count, SourceRecord.citation_count),
            "year": func.coalesce(new.year, SourceRecord.year),
            "fetched_at": case(
                (SourceRecord.retracted, SourceRecord.fetched_at), else_=new.fetched_at
            ),
        },
    )


def known(linked: Linked, reported: Sequence[CredibilitySignals]) -> dict[str, SourceRecord]:
    """Each name a turn met, and the record that answers for it, as it will be once `reported` is
    written: a retracted one where the name is linked to one (§32.40), or else one that holds it.

    `linked` is what the store answers now, for every key of `reported`. The exclusion and the
    order of a turn's papers rest on this and never on the write, so a catalogue that cannot be
    written in time costs neither.
    """
    rows = {row.id: row for row in linked.rows}
    rows |= {work.id: _after(work) for work in _filed(linked.rows, reported)}
    return _holders(rows.values()) | _spread(
        [
            *((_names(row), row if row.retracted else None) for row in _in_order(rows.values())),
            *((each.keys, None) for each in reported),
            *(((name,), SourceRecord(retracted=True)) for name in linked.unread),
        ]
    )


def _holders(rows: Iterable[SourceRecord]) -> dict[str, SourceRecord]:
    """Each name `rows` hold, and the row that holds it. Two can, because one provider names a
    paper by its DOI and another by its PMID alone: the retracted one, or else the one that knows
    the DOI."""
    found: dict[str, SourceRecord] = {}
    for row in _in_order(rows):
        for name in _names(row):
            found.setdefault(name, row)
    return found


def _in_order(rows: Iterable[SourceRecord]) -> list[SourceRecord]:
    return sorted(rows, key=lambda row: (not row.retracted, row.doi is None, row.doi or ""))


@dataclass(slots=True)
class PapersMet:
    """What the sources of one turn have learnt between them about the papers they met (§32.40).

    They are asked at the same time, so one can have given a paper before another is told that it is
    retracted, and a second attempt can learn it of a paper the first one gave. Each source
    excludes what it knows of by itself. This is read once they have all answered, and holds
    everything any of them read or was told, so nothing is given that they would have excluded
    asked one after another.
    """

    _claims: list[tuple[tuple[str, ...], bool | None]] = field(default_factory=list)
    _unread: list[tuple[tuple[str, ...], bool | None]] = field(default_factory=list)
    _given: dict[uuid.UUID, tuple[tuple[str, ...], ...]] = field(default_factory=dict)
    saved: set[uuid.UUID] = field(default_factory=set)
    """The documents the person asking has saved in their own Library, of those met (§32.166)."""

    def learn(self, linked: Linked, reported: Iterable[CredibilitySignals]) -> None:
        self._claims += [(_names(row), row.retracted or None) for row in linked.rows]
        self._claims += [(each.keys, each.retracted or None) for each in reported]
        self._unread += [((name,), True) for name in linked.unread]

    def give(self, document_id: uuid.UUID, *readings: CredibilitySignals) -> None:
        """This document may reach the answer, and is, or is part of, the paper `readings` names.

        More than one where an address can be read in more than one way (`works.paper_at`). The
        first that a row or a report of this turn names is the paper: a DOI that is known is never
        read as a shorter one, which can be another paper's.
        """
        self._given[document_id] = tuple(each.keys for each in readings)

    def retracted(self) -> set[uuid.UUID]:
        """Every document given that a flag covers by now, or a name that could not be followed to
        every row that holds it (`Linked.unread`), under any name of its paper."""
        return self._covered(_spread([*self._claims, *self._unread]))

    def known_retracted(self) -> set[uuid.UUID]:
        """Every document given that a flag covers. `retracted` also has those that could not be
        told, which is reason enough to leave a paper out and not to say it was retracted."""
        return self._covered(_spread(self._claims))

    def _covered(self, covered: Mapping[str, bool]) -> set[uuid.UUID]:
        """The documents whose paper has a name in `covered`. Which paper it is never depends on
        `covered`: a name that could not be read is still the whole of an address's DOI."""
        known = {name for names, _ in (*self._claims, *self._unread) for name in names}
        return {
            given
            for given, readings in self._given.items()
            if not covered.keys().isdisjoint(
                next((names for names in readings if not known.isdisjoint(names)), ())
            )
        }


class CredibilityStore:
    """Reads and writes `source_records` (§10.7, §32.40).

    **Populated on first encounter and refreshed on a schedule**, exactly as §10.7 specifies.
    A turn that meets a new DOI writes the signals it was given; the scheduled sweep re-asks
    Crossref for the oldest beliefs. Neither path blocks the other, and neither is on the
    critical path of an answer: a source that has never been catalogued still grounds
    normally, it simply carries no boost.
    """

    async def linked(self, session: AsyncSession, keys: Iterable[str]) -> Linked:
        """The records these `scheme:value` keys name, and every one linked to them by a name.

        One query for all the keys rather than one per candidate: a rung returns tens of results,
        and a lookup per result would put tens of round trips inside a turn's descent budget.
        Another query follows only where the records found give a name that was not asked for, and
        within bounds (`LINK_ROUNDS`).
        """
        # The planner prices a search for hundreds of names as it does one, and would read the
        # whole table; and it would compile each search, which takes longer than the search.
        settings = (func.set_config(name, "off", True) for name in ("enable_seqscan", "jit"))
        await session.execute(select(*settings))
        rows: dict[uuid.UUID, SourceRecord] = {}
        asked: set[str] = set()
        unread: set[str] = set()
        wanted = set(keys)
        for _ in range(LINK_ROUNDS):
            if not wanted:
                break
            found = (await session.execute(_naming(sorted(wanted)))).scalars().all()
            held = Counter(name for row in found for name in _names(row))
            crowded = {name for name in wanted if held[name] > NAME_ROWS}
            unread |= crowded
            rows |= {
                row.id: row for row in found if not crowded.issuperset({*_names(row)} & wanted)
            }
            if len(found) > LINKED_ROWS:
                # Some rows of the other names may not be among these, so they are asked for again.
                if not crowded:
                    break
                wanted -= crowded
                continue
            asked |= wanted
            wanted = {name for row in rows.values() for name in _names(row)} - asked - unread
        return Linked([*rows.values()], unread | wanted)

    async def record(
        self, session: AsyncSession, reported: Sequence[CredibilitySignals], *, now: datetime
    ) -> None:
        """Write what the providers said about several works, merged with what is known of each.

        **Merging rather than overwriting, and the asymmetry is deliberate.** Providers
        answer different questions: OpenAlex knows citation counts, DOAJ knows membership,
        Crossref knows retractions. A write that replaced the row with one provider's view
        would erase the other two every time a different rung met the same paper — so a
        `None` in `reported` means *this provider did not say*, and leaves the stored value
        alone.

        `retracted` is the one exception: it is `True`-sticky, because a provider that does not
        mention a retraction has not withdrawn one. Clearing it is the scheduled sweep's job
        (`settle_retractions`), and only when every source that holds a view on the work now says
        it is not retracted. `fetched_at` orders that sweep, so a flagged row keeps the date its
        flag was written or last confirmed.

        **Two turns can meet one paper at the same moment**, new or known, so the merge is
        Postgres's own: the second waits for the first to commit and merges into the row as the
        first left it, and both turns' signals and names are kept.

        **Two statements, however many works there are**, after the reads of `linked`, because a
        turn has little time and the works are up to `retrieval_candidate_limit` from every source
        it asked. Each takes
        its rows in the sweeps' order, by DOI and then by row, so that two writers sharing papers
        wait for each other in turn and never both at once. Both are the row's own, because a
        PMID finds the row its paper's DOI was filed under.
        """
        linked = await self.linked(session, (key for each in reported for key in each.keys))
        filed = _filed(linked.rows, reported)
        named = {work.doi: work for work in filed if work.doi is not None}
        others = [work for work in filed if work.doi is None]
        for conflict, works in (
            (SourceRecord.doi, [named[doi] for doi in sorted(named)]),
            (SourceRecord.id, sorted(others, key=lambda work: work.id)),
        ):
            if works:
                await session.execute(_merging(conflict, works, now=now))

    async def set_retracted(
        self, session: AsyncSession, dois: Iterable[str], *, now: datetime
    ) -> int:
        """Mark these DOIs retracted, creating a record for any not yet seen (§32.40).

        Creating rows for unseen DOIs is what makes the sweep *preventive* rather than
        merely corrective: a paper Eulen has never retrieved but that Crossref has just
        retracted is excluded the first time it is encountered, instead of grounding one
        answer before the next sweep catches it.

        Written in DOI order (`record`). A row at a time rather than in one statement, because the
        whole feed is tens of thousands.
        """
        marked = sorted({doi for value in dois if (doi := normalise_doi(value)) is not None})
        if marked:
            await session.execute(
                pg_insert(SourceRecord).on_conflict_do_update(
                    index_elements=[SourceRecord.doi],
                    set_={"retracted": True, "fetched_at": now},
                ),
                [{"doi": doi, "retracted": True, "fetched_at": now} for doi in marked],
            )
        return len(marked)

    async def untitled(
        self, session: AsyncSession, *, after: str, limit: int, again: bool
    ) -> list[str]:
        """The next DOIs, past `after`, of retracted works whose title has not been asked for, and
        where it is to be asked `again`, of those that were and had no record (`NO_RECORD`).

        **In the order of the DOIs and nothing else.** An order that put first the works students
        have uploaded would tell whoever is asked for the titles which those are (§32.167)."""
        found = await session.scalars(
            select(SourceRecord.doi)
            .where(
                SourceRecord.retracted.is_(True),
                or_(SourceRecord.title.is_(None), *((SourceRecord.title == NO_RECORD,) * again)),
                SourceRecord.doi > after,
            )
            .order_by(SourceRecord.doi)
            .limit(limit)
        )
        return [doi for doi in found if doi is not None]

    async def titled(self, session: AsyncSession) -> str | None:
        """The first DOI, in their order, of a retracted work whose title is stored."""
        return await session.scalar(
            select(SourceRecord.doi)
            .where(SourceRecord.retracted.is_(True), SourceRecord.title.not_in(("", NO_RECORD)))
            .order_by(SourceRecord.doi)
            .limit(1)
        )

    async def entitle(self, session: AsyncSession, titles: Mapping[str, str]) -> None:
        """Store the titles of these retracted works, by DOI: empty for one whose record has none,
        and `NO_RECORD` for one that no record was had of.

        `fetched_at` stays: it is when the flag was last confirmed. In DOI order (`record`)."""
        held = await session.scalars(
            select(SourceRecord)
            .where(SourceRecord.doi.in_(titles), SourceRecord.retracted.is_(True))
            .order_by(SourceRecord.doi.collate("C"))
            .with_for_update()
        )
        for record in held:
            if record.doi is not None:
                record.title = titles[record.doi]
        await session.flush()

    async def oldest_retractions(
        self, session: AsyncSession, *, before: datetime, limit: int
    ) -> list[FlaggedWork]:
        """The flags that have gone longest without being checked against their sources (§32.40).

        What `fetched_at` is for (`SourceRecord.fetched_at`): the oldest belief is the next one
        re-checked, so a flag's age is bounded by the pass's budget rather than by luck. A turn
        never refreshes a flagged row (`record`), so its `fetched_at` is when the flag was written
        or last confirmed.

        `before` leaves out what the caller has itself just written or confirmed. A flag with
        neither a DOI nor an OpenAlex id cannot be put to either source that sets one, and is not
        returned; nothing here can settle it.
        """
        found = await session.execute(
            select(SourceRecord)
            .where(
                SourceRecord.retracted.is_(True),
                SourceRecord.fetched_at < before,
                or_(
                    SourceRecord.doi.is_not(None),
                    SourceRecord.external_ids["openalex"].astext.is_not(None),
                ),
            )
            .order_by(SourceRecord.fetched_at, SourceRecord.id)
            .limit(limit)
        )
        flagged: list[FlaggedWork] = []
        for record in found.scalars():
            openalex = (record.external_ids or {}).get("openalex") or None
            if record.doi is not None or openalex is not None:
                flagged.append(FlaggedWork(id=record.id, doi=record.doi, openalex=openalex))
        return flagged

    async def settle_retractions(
        self,
        session: AsyncSession,
        asked: Iterable[FlaggedWork],
        cleared: Collection[uuid.UUID],
        *,
        now: datetime,
    ) -> int:
        """Clear the flags the caller found withdrawn, and move every one asked about to the back
        of the queue. Returns how many were cleared (§32.40).

        **What counts as withdrawn is the caller's, and it is deliberately strict.** Silence from
        one source is not withdrawal: Crossref lists no retraction against some works OpenAlex
        rightly flags (an IEEE paper whose title begins "Retracted:", with no update relation
        recorded), so a flag clears only when every source that holds a view on the work now
        says it is not retracted (`jobs._withdrawn`). Anything less keeps the exclusion, the
        direction a mistake costs the least in: a paper wrongly excluded is one source among
        many, and a retracted one wrongly allowed is the failure §32.40 exists to prevent.

        Every work asked about has its `fetched_at` moved to `now`, answered or not: it is what
        takes it to the back of `oldest_retractions`' order, and a work no source can answer for
        would otherwise be asked about first on every pass and starve those behind it.

        In DOI order (`record`), which is Python's own under the "C" collation.
        """
        count = 0
        held = await session.execute(
            select(SourceRecord)
            .where(SourceRecord.id.in_([work.id for work in asked]))
            .order_by(SourceRecord.doi.collate("C"), SourceRecord.id)
            .with_for_update()
        )
        for record in held.scalars():
            if record.retracted and record.id in cleared:
                record.retracted = False
                record.title = None
                count += 1
            record.fetched_at = now
        await session.flush()
        return count


__all__ = [
    "CITATION_BOOST_CEILING",
    "CITATION_SCALE",
    "DOAJ_BOOST",
    "NO_RECORD",
    "RECENCY_BOOST_CEILING",
    "RECENCY_HALF_LIFE_YEARS",
    "CredibilitySignals",
    "CredibilityStore",
    "FlaggedWork",
    "Linked",
    "PapersMet",
    "adjustment",
    "by_paper",
    "excluded",
    "known",
    "normalise_doi",
]
