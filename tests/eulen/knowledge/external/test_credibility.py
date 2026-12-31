"""§10.7's credibility signals and §32.40's exclusion.

Phase 8's fourth verification item is *"Retraction exclusion: a retracted DOI cannot ground
an answer."* The exclusion has two halves and both are tested: `excluded` is the gate itself,
and `AcademicSource` consults it **before** ranking rather than as a penalty inside it — which
is what makes §32.40's "excluded entirely, not down-ranked" true rather than approximately
true. The end-to-end half is in `test_hierarchy.py`, where a retracted DOI is put through the
whole rung.

The scoring tests exist because a credibility signal large enough to reorder relevance is a
relevance signal wearing a credibility label, and the ceiling is what stops that.
"""

from __future__ import annotations

import asyncio
import itertools
import random
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.knowledge.external import credibility
from eulen.knowledge.external.credibility import (
    CITATION_BOOST_CEILING,
    DOAJ_BOOST,
    RECENCY_BOOST_CEILING,
    CredibilitySignals,
    CredibilityStore,
    Linked,
    adjustment,
    excluded,
    known,
    normalise_doi,
)
from eulen.knowledge.external.models import SourceRecord
from tests.conftest import until_waiting_on_a_lock
from tests.eulen.knowledge.external.conftest import answers, sweep

NOW_YEAR = 2026
NOW = datetime(2026, 9, 11, 12, 0, tzinfo=UTC)


def record(**fields: object) -> SourceRecord:
    """A `source_records` row, unattached to a session."""
    defaults: dict[str, object] = {
        "id": uuid.uuid4(),
        "doi": "10.1234/example",
        "external_ids": {},
        "in_doaj": None,
        "retracted": False,
        "citation_count": None,
        "year": None,
        "fetched_at": datetime.now(UTC),
    }
    defaults.update(fields)
    return SourceRecord(**defaults)


# ------------------------------------------------------------- §32.40's exclusion ---


def test_a_retracted_record_is_excluded() -> None:
    """**Excluded, not down-ranked** (§32.40).

    Down-ranking still permits a retracted paper to ground a claim — it only makes it less
    likely — which is precisely the failure the signal exists to prevent. A student citing a
    withdrawn study in coursework is the concrete harm, and it is not mitigated by that study
    having ranked fourth instead of first.
    """
    assert excluded(record(retracted=True))


def test_an_unseen_source_is_not_excluded() -> None:
    """Absence of a retraction record is not evidence of retraction.

    Refusing every source Eulen has not yet catalogued would exclude the whole open-access
    corpus on its first encounter, which is a bias about Eulen's own coverage rather than
    about the literature.
    """
    assert not excluded(None)
    assert not excluded(record(retracted=False))


def test_exclusion_is_not_expressible_as_a_score() -> None:
    """The gate returns a boolean and the adjustment returns a float, and they are separate
    functions on purpose.

    A single "credibility score" that folded retraction in would make exclusion a matter of
    where a threshold happened to sit.
    """
    retracted = record(retracted=True, citation_count=10_000, year=NOW_YEAR, in_doaj=True)

    assert excluded(retracted)
    assert adjustment(retracted, now_year=NOW_YEAR) > 0.0


# ----------------------------------------------------------- §10.7's positive signals ---


def test_doaj_membership_is_a_positive_signal() -> None:
    """The one signal in this stack that rests on somebody having actually looked.

    DOAJ vets a journal's editorial process, licensing and transparency before listing it —
    everything else Eulen has is either exclusionary or a popularity proxy.
    """
    assert adjustment(record(in_doaj=True), now_year=NOW_YEAR) == pytest.approx(DOAJ_BOOST)


def test_an_unchecked_doaj_membership_is_not_a_negative() -> None:
    """§32.44's honesty applied to a credibility signal.

    `None` means *not checked*, which is not the same fact as "not in DOAJ" — and collapsing
    them would let one unreachable DOAJ turn every source in a result set into an apparent
    non-member and silently reorder a student's evidence.
    """
    assert adjustment(record(in_doaj=None), now_year=NOW_YEAR) == pytest.approx(0.0)
    assert adjustment(record(in_doaj=False), now_year=NOW_YEAR) == pytest.approx(0.0)


def test_citations_help_but_are_capped() -> None:
    """Citations are a lagging, field-dependent measure.

    An uncapped boost would make Eulen systematically prefer old, well-known work to current
    work, which is close to the opposite of what a student researching a current question
    needs.
    """
    modest = adjustment(record(citation_count=10), now_year=NOW_YEAR)
    enormous = adjustment(record(citation_count=500_000), now_year=NOW_YEAR)

    assert 0.0 < modest < enormous <= CITATION_BOOST_CEILING


def test_the_citation_curve_is_steepest_where_it_is_informative() -> None:
    """Being cited at all separates a paper from the long tail; being cited a great deal
    separates it mostly from other well-cited papers."""
    first_ten = adjustment(record(citation_count=10), now_year=NOW_YEAR)
    next_hundred = adjustment(record(citation_count=110), now_year=NOW_YEAR) - first_ten

    assert first_ten > next_hundred


def test_an_uncited_paper_and_an_uncounted_one_rank_differently() -> None:
    """`None` rather than zero, because they are different facts."""
    assert adjustment(record(citation_count=0), now_year=NOW_YEAR) == pytest.approx(0.0)
    assert adjustment(record(citation_count=None), now_year=NOW_YEAR) == pytest.approx(0.0)


def test_recency_decays_rather_than_cliffs() -> None:
    """A five-year-old clinical trial is stale and a five-year-old proof is not, so the
    signal is continuous."""
    current = adjustment(record(year=NOW_YEAR), now_year=NOW_YEAR)
    older = adjustment(record(year=NOW_YEAR - 8), now_year=NOW_YEAR)
    ancient = adjustment(record(year=NOW_YEAR - 40), now_year=NOW_YEAR)

    assert current == pytest.approx(RECENCY_BOOST_CEILING)
    assert older == pytest.approx(RECENCY_BOOST_CEILING / 2, rel=0.01)
    assert 0.0 < ancient < older


def test_a_future_year_does_not_exceed_the_ceiling() -> None:
    """Provider metadata carries typos and pre-registrations; a 2031 date must not buy more
    than a current one."""
    assert adjustment(record(year=NOW_YEAR + 5), now_year=NOW_YEAR) == pytest.approx(
        RECENCY_BOOST_CEILING
    )


def test_the_total_adjustment_cannot_outweigh_relevance() -> None:
    """**The ceiling is the design.**

    These are signals about a *source*, not about whether it answers the question. At most
    0.14 against a relevance score already on `[0, 1]`, this can reorder candidates that are
    close on relevance and cannot lift one that is not relevant at all.
    """
    best = record(in_doaj=True, citation_count=1_000_000, year=NOW_YEAR)

    total = adjustment(best, now_year=NOW_YEAR)

    assert total <= DOAJ_BOOST + CITATION_BOOST_CEILING + RECENCY_BOOST_CEILING
    assert total < 0.2


def test_an_unknown_source_is_ordinary_rather_than_suspect() -> None:
    """§10.7's signals are positive ones.

    Penalising their absence would make every paper Eulen has not catalogued rank below every
    one it has.
    """
    assert adjustment(None, now_year=NOW_YEAR) == pytest.approx(0.0)


# ------------------------------------------------------------------ DOI normalisation ---


@pytest.mark.parametrize(
    "raw",
    [
        "10.1234/Example",
        "https://doi.org/10.1234/example",
        "http://dx.doi.org/10.1234/EXAMPLE",
        "doi:10.1234/example",
        "  10.1234/example  ",
        # The spellings a reference manager writes into its own fields: found in Eulen's
        # recorded provider output as `doi.org/10.36475/7.1.7`, the rest by the same route.
        "doi.org/10.1234/example",
        "dx.doi.org/10.1234/example",
        "https://www.doi.org/10.1234/Example",
        "HTTPS://DOI.ORG/10.1234/example",
        "DOI: 10.1234/Example",
        "doi: 10.1234/example",
        "urn:doi:10.1234/example",
        "https://doi.org/doi:10.1234/example",
        "https://doi.org/https://doi.org/10.1234/example",
        # A resolver link is a URL: its query and fragment are the link's, and a percent-encoded
        # separator is the identifier's own.
        "https://doi.org/10.1234/example?utm_source=newsletter",
        "https://doi.org/10.1234/example#abstract",
        "https://doi.org/10.1234%2Fexample",
    ],
)
def test_every_spelling_of_one_doi_normalises_to_one_key(raw: str) -> None:
    """Crossref returns the bare form and OpenAlex returns the URL form.

    Storing both would give one work two rows and make the retraction answer depend on which
    provider found it — which is the one answer in this module that must be single-valued.
    """
    assert normalise_doi(raw) == "10.1234/example"


def test_an_absent_doi_normalises_to_nothing() -> None:
    assert normalise_doi(None) is None
    assert normalise_doi("") is None
    assert normalise_doi("   ") is None


@pytest.mark.parametrize(
    "raw",
    [
        "n/a",
        "not a doi",
        "doi:",
        "https://doi.org/",
        "https://example.org/papers/10",
        "https://hdl.handle.net/10.1234/example",
        "10.1234",
        "10./x",
    ],
)
def test_a_value_that_is_not_a_doi_is_not_one(raw: str) -> None:
    """This used to return whatever was left once the known prefixes were gone, so a publisher
    page or a free-text `n/a` came back as a "DOI" — and was stored, compared and looked up as
    one, which for the Library's dedup key means every record carrying it was merged."""
    assert normalise_doi(raw) is None


@pytest.mark.parametrize(
    "doi",
    [
        "10.1002/(sici)1097-4571(199806)49:8<693::aid-asi4>3.0.co;2-o",
        "10.1000.10/abc",
        "10.1/x",
        "10.36475/6.2,13",
        "10.59151/.vi4 & 5.72",
    ],
)
def test_a_bare_doi_is_left_exactly_as_given(doi: str) -> None:
    """The DOI syntax allows any printable character in the suffix, a space included, and
    Eulen's recorded provider output carries registered DOIs that use one — so a bare DOI is
    never trimmed, decoded or split, and only a resolver *link* is read as a URL."""
    assert normalise_doi(doi) == doi
    assert normalise_doi(doi.upper()) == doi


# ------------------------------------------------------------------------- keying ---


def test_a_doi_is_preferred_as_the_storage_key() -> None:
    """It is the one identifier every provider in §10.7's stack agrees on."""
    signals = CredibilitySignals(doi="10.1/x", external_ids={"openalex": "W1", "arxiv": "2103.1"})

    assert signals.key == "doi:10.1/x"


def test_a_source_without_a_doi_keys_on_an_identifier_other_providers_know() -> None:
    """A vendor's own numbering last: two providers that found one paper file it in one place."""
    signals = CredibilitySignals(
        external_ids={"firecrawl": "fc-1", "openalex": "W1", "pmcid": "7", "pmid": "31"}
    )

    assert signals.key == "pmid:31"
    assert signals.keys == ("pmid:31", "pmcid:7", "firecrawl:fc-1", "openalex:W1")


@pytest.mark.parametrize("identifier", ["2103.01234", "hep-th/9901001"])
def test_an_arxiv_id_is_the_doi_arxiv_registers_for_it(identifier: str) -> None:
    """arXiv's own records name the deposit by its id and OpenAlex's by its DOI, and a paper
    known by both spellings would be two: cited twice, and excluded under one of them."""
    by_id = CredibilitySignals(external_ids={"arxiv": identifier})
    by_doi = CredibilitySignals(doi=normalise_doi(f"https://doi.org/10.48550/arXiv.{identifier}"))

    assert by_id.key == by_doi.key
    assert by_id.doi == by_doi.doi


def test_a_journals_doi_stands_over_the_preprints() -> None:
    signals = CredibilitySignals(doi="10.1/x", external_ids={"arxiv": "2103.01234"})

    assert signals.keys == ("doi:10.1/x", "arxiv:2103.01234")


def test_the_scheme_prefix_stops_two_identifier_spaces_colliding() -> None:
    """`mag:123` and `pmid:123` are two works, and merging them on a bare string match would
    be a guess about identity that no provider made."""
    mag = CredibilitySignals(external_ids={"mag": "123"})
    pubmed = CredibilitySignals(external_ids={"pmid": "123"})

    assert mag.key != pubmed.key


def test_a_source_with_no_identifier_at_all_is_not_storable() -> None:
    """A row nothing can look up is a row that only grows."""
    assert CredibilitySignals().key is None


@pytest.mark.parametrize("count", [-1, 2**31, 3_000_000_000])
def test_a_number_the_column_cannot_hold_was_not_given(count: int) -> None:
    signals = CredibilitySignals(doi="10.1/x", citation_count=count, year=count)

    assert (signals.citation_count, signals.year) == (None, None)
    assert CredibilitySignals(citation_count=2**31 - 1).citation_count == 2**31 - 1


def test_an_identifier_longer_than_any_real_one_was_not_given() -> None:
    """Postgres refuses to index it, and the write of every other report with it."""
    signals = CredibilitySignals(
        doi="10.1/" + "x" * 9600, external_ids={"s2": "x" * 9600, "pmid": "31"}
    )

    assert signals.keys == ("pmid:31",)
    assert normalise_doi("10.1/" + "x" * 500) is not None


# ------------------------------------------------------------ concurrent encounters ---


async def test_two_turns_meeting_one_new_paper_keep_both_providers_signals(
    database: Database,
) -> None:
    """**The race §33.1 item 2's measurement hit** (`uq_source_records_doi`, 2026-09-11).

    Both turns look the DOI up, both find nothing, both insert. The second waits on the
    unique index until the first commits, and then must merge into the winner's row —
    keeping its own provider's signal — and leave its transaction usable, rather than
    failing the rung over a paper somebody else catalogued first.
    """
    store = CredibilityStore()

    async def second_turn() -> None:
        async with database.session() as session:
            await store.record(
                session, [CredibilitySignals(doi="10.1/race", in_doaj=True)], now=NOW
            )
            # The same transaction goes on to write, which a poisoned session could not.
            await store.record(session, [CredibilitySignals(doi="10.1/after")], now=NOW)

    async with database.session() as first:
        await store.record(first, [CredibilitySignals(doi="10.1/race", citation_count=12)], now=NOW)
        racing = asyncio.create_task(second_turn())
        await until_waiting_on_a_lock(database)
    await racing

    async with database.session() as session:
        rows = (
            (await session.execute(select(SourceRecord).where(SourceRecord.doi == "10.1/race")))
            .scalars()
            .all()
        )
        after = await answers(session, ["doi:10.1/after"])
    assert len(rows) == 1
    assert rows[0].citation_count == 12
    assert rows[0].in_doaj is True
    assert "doi:10.1/after" in after


async def test_a_turn_adds_to_what_another_wrote_while_it_waited(database: Database) -> None:
    """The second turn had read the paper before the first wrote to it, so it erased the first's
    identifier and grounded an answer in a paper the first had found retracted."""
    store, doi = CredibilityStore(), "10.1/shared"
    async with database.session() as setup:
        await store.record(setup, [CredibilitySignals(doi=doi)], now=NOW)

    async def second_turn() -> SourceRecord:
        async with database.session() as session:
            reported = CredibilitySignals(doi=doi, external_ids={"pmid": "31"})
            await store.record(session, [reported], now=NOW)
            return (await answers(session, [f"doi:{doi}"]))[f"doi:{doi}"]

    async with database.session() as first:
        reported = CredibilitySignals(doi=doi, external_ids={"openalex": "W1"}, retracted=True)
        await store.record(first, [reported], now=NOW)
        waiting = asyncio.create_task(second_turn())
        await until_waiting_on_a_lock(database)
    found = await waiting

    names = {"openalex:W1": True, "pmid:31": True}
    assert found.external_ids == {"openalex": "W1", "pmid": "31", **names}
    assert excluded(found)


async def test_a_turn_writes_in_the_order_of_the_rows_its_papers_are_filed_under(
    database: Database,
) -> None:
    """A PMID finds the row of its paper's DOI, so the PMIDs' own order is not the rows'. The
    first row in DOI order is held, and a turn waiting for it holds no other."""
    store = CredibilityStore()
    by_pmid = [CredibilitySignals(external_ids={"pmid": pmid}) for pmid in ("1", "2")]
    async with database.session() as setup:
        for doi, pmid in (("10.9/z", "1"), ("10.1/a", "2")):
            signals = CredibilitySignals(doi=doi, external_ids={"pmid": pmid})
            await store.record(setup, [signals], now=NOW)

    async def turn() -> None:
        async with database.session() as session:
            await store.record(session, by_pmid, now=NOW)

    async with database.session() as first:
        await store.set_retracted(first, ["10.1/a"], now=NOW)
        waiting = asyncio.create_task(turn())
        await until_waiting_on_a_lock(database)
        await store.set_retracted(first, ["10.9/z"], now=NOW)
    await waiting


async def test_a_whole_page_of_works_is_written_in_a_few_statements(database: Database) -> None:
    """Eighty-two took 166, and the rung's time went on them before anything was ranked."""
    store = CredibilityStore()
    statements: list[str] = []
    reported = [
        *(CredibilitySignals(doi=f"10.1/{i}", external_ids={"pmid": f"{i}"}) for i in range(60)),
        *(CredibilitySignals(external_ids={"pmid": f"{i}"}) for i in range(50, 82)),
    ]

    def counted(_connection: object, _cursor: object, statement: str, *_: object) -> None:
        if "source_records" in statement:
            statements.append(statement)

    event.listen(database.engine.sync_engine, "before_cursor_execute", counted)
    for _ in range(2):
        async with database.session() as session:
            await store.record(session, reported, now=NOW)
    event.remove(database.engine.sync_engine, "before_cursor_execute", counted)

    assert len(statements) <= 6
    async with database.session() as session:
        rows = (await session.execute(select(SourceRecord))).scalars().all()
    assert len(rows) == 82


async def test_what_is_known_before_the_write_is_what_is_stored_after_it(
    database: Database,
) -> None:
    """The ranking reads the one and a later turn reads the other."""
    store = CredibilityStore()
    async with database.session() as session:
        await store.record(
            session,
            [
                CredibilitySignals(doi="10.1/a", external_ids={"pmid": "1"}, citation_count=3),
                CredibilitySignals(external_ids={"pmid": "2"}, in_doaj=True),
            ],
            now=NOW,
        )
        await store.set_retracted(session, ["10.1/r"], now=NOW)
    reported = [
        CredibilitySignals(external_ids={"pmid": "1", "openalex": "W1"}, year=2020),
        CredibilitySignals(external_ids={"pmid": "2"}, citation_count=5),
        CredibilitySignals(doi="10.1/r", external_ids={"pmid": "3"}),
        CredibilitySignals(external_ids={"pmid": "4"}),
        CredibilitySignals(doi="10.1/n", external_ids={"pmid": "4"}, retracted=True),
        CredibilitySignals(),
    ]
    keys = [key for signals in reported for key in signals.keys]

    def facts(found: Mapping[str, SourceRecord]) -> dict[str, tuple[object, ...]]:
        return {
            key: (r.doi, r.external_ids, r.in_doaj, r.retracted, r.citation_count, r.year)
            for key, r in found.items()
        }

    async with database.session() as session:
        before = known(await store.linked(session, keys), reported)
        await store.record(session, reported, now=NOW)
    async with database.session() as session:
        after = await answers(session, keys)

    assert facts(before) == facts(after)
    assert before["pmid:4"].retracted and before["pmid:3"].retracted


# --------------------------------------- a flag covers every name a paper goes by (§32.40) ---

NAMES = ("doi:10.1/x", "doi:10.1/y", "pmid:31", "pmid:32", "openalex:W1")
SAID = [
    frozenset(names)
    for names in (
        *((name,) for name in NAMES),
        ("doi:10.1/x", "pmid:31"),
        ("doi:10.1/x", "pmid:32"),
        ("doi:10.1/y", "pmid:31"),
        ("pmid:31", "openalex:W1"),
        ("doi:10.1/x", "openalex:W1"),
        ("doi:10.1/y", "pmid:32", "openalex:W1"),
    )
]
"""What one row or one provider can say a paper is called."""

Claim = tuple[frozenset[str], bool]
"""The names a row or a report gives one paper, and whether it calls the paper retracted."""

CLAIMS: tuple[Claim, ...] = tuple(itertools.product(SAID, (False, True)))


@dataclass(frozen=True)
class Case:
    stored: tuple[Claim, ...]
    reported: tuple[Claim, ...]

    def excludes(self, name: str) -> bool:
        """**The definition.** Start from one name and walk to every name that a row or a report
        gives together with one already reached. A paper so named is out if anything met on the
        way calls it retracted."""
        reached, claims = {name}, [*self.stored, *self.reported]
        for _ in claims:
            for names, _flagged in claims:
                if reached & names:
                    reached |= names
        return any(flagged for names, flagged in claims if reached & names)


def possible(case: Case) -> bool:
    """A DOI has one row."""
    dois = [name for names, _ in case.stored for name in names if name.startswith("doi:")]
    return len(dois) == len(set(dois))


def few() -> Iterator[Case]:
    """Every case of at most one row and two reports."""
    for stored in ((), *((claim,) for claim in CLAIMS)):
        for count in (1, 2):
            for reported in itertools.product(CLAIMS, repeat=count):
                yield Case(stored, reported)


def drawn(count: int) -> list[Case]:
    """Larger ones, the same at every run."""
    draw = random.Random(2026)
    cases: list[Case] = []
    while len(cases) < count:
        case = Case(
            tuple(draw.choices(CLAIMS, k=draw.randint(0, 3))),
            tuple(draw.choices(CLAIMS, k=draw.randint(1, 4))),
        )
        if possible(case):
            cases.append(case)
    return cases


def split(names: frozenset[str], suffix: str = "") -> tuple[str | None, dict[str, str]]:
    ids = {name.partition(":")[0]: name.partition(":")[2] + suffix for name in names}
    return ids.pop("doi", None), ids


def as_row(claim: Claim, suffix: str = "") -> SourceRecord:
    doi, ids = split(claim[0], suffix)
    return record(doi=doi, external_ids=ids, retracted=claim[1])


def as_report(claim: Claim, suffix: str = "") -> CredibilitySignals:
    doi, ids = split(claim[0], suffix)
    return CredibilitySignals(doi=doi, external_ids=ids, retracted=claim[1])


def told(found: Mapping[str, SourceRecord], names: Sequence[str], suffix: str = "") -> set[str]:
    """The names of these that `found` answers with a retracted record."""
    return {name for name in names if excluded(found.get(name + suffix))}


def test_a_flag_covers_every_name_linked_to_it_before_anything_is_written() -> None:
    """Whichever row or report links them, and through however many others."""
    wrong = []
    for case in itertools.chain(few(), drawn(6000)):
        met = sorted({name for names, _ in case.reported for name in names})
        rows = Linked([as_row(claim) for claim in case.stored])
        records = known(rows, [as_report(claim) for claim in case.reported])
        if told(records, met) != {name for name in met if case.excludes(name)}:
            wrong.append(case)

    assert not wrong, (len(wrong), wrong[0])


async def test_a_flag_covers_every_name_linked_to_it_once_it_is_written(
    database: Database,
) -> None:
    """A later turn may find the paper by any one of its names. Every case has names of its own,
    so that hundreds share a transaction, and each name is looked up without the others."""
    store, cases = CredibilityStore(), [*random.Random(7).sample([*few()], 1000), *drawn(2000)]
    wrong: list[tuple[object, ...]] = []
    for start in range(0, len(cases), 100):
        batch = [(f"-{start + i}", case) for i, case in enumerate(cases[start : start + 100])]
        reported = [as_report(claim, suffix) for suffix, case in batch for claim in case.reported]
        async with database.session() as session:
            session.add_all(
                as_row(claim, suffix) for suffix, case in batch for claim in case.stored
            )
        async with database.session() as session:
            # Autovacuum does this in a real database; here it would be most of the test's time.
            await session.execute(
                select(func.gin_clean_pending_list("ix_source_records_external_ids"))
            )
            keys = [key for signals in reported for key in signals.keys]
            before = known(await store.linked(session, keys), reported)
            await store.record(session, reported, now=NOW)
        after: dict[str, SourceRecord] = {}
        async with database.session() as session:
            for name in NAMES:
                asked = [name + suffix for suffix, _ in batch]
                found = await answers(session, asked)
                after |= {key: found[key] for key in asked if key in found}
        await sweep(database)
        checkable = [
            (suffix, case)
            for suffix, case in batch
            if all(
                "doi:" in "".join(names) or "openalex:" in "".join(names)
                for names, flagged in (*case.stored, *case.reported)
                if flagged
            )
        ]
        assert len(checkable) > 10
        async with database.session() as session:
            later = [as_report((names, False), suffix) for suffix, _ in checkable for names in SAID]
            await store.record(session, random.Random(start).sample(later, len(later)), now=NOW)
        async with database.session() as session:
            asked = [name + suffix for suffix, _ in checkable for name in NAMES]
            if still := told(await answers(session, asked), asked):
                wrong.append(("still out after the sweep", still))
        for suffix, case in batch:
            met = sorted({name for names, _ in case.reported for name in names})
            out = {name for name in NAMES if case.excludes(name)}
            if told(before, met, suffix) != out & set(met) or told(after, NAMES, suffix) != out:
                wrong.append((case, told(before, met, suffix), told(after, NAMES, suffix)))

    assert not wrong, (len(wrong), wrong[0])


@pytest.mark.parametrize(
    ("scheme", "first", "second"), [("pmid", "31", "32"), ("pmcid", "PMC7", "8"), ("s2", "a", "b")]
)
async def test_a_paper_that_changed_an_identifier_is_admitted_once_its_flag_is_cleared(
    database: Database, scheme: str, first: str, second: str
) -> None:
    """The earlier identifier was left behind in a flagged row of its own, which no sweep could
    ask about, and the next report that gave both names took the paper out for good."""
    store = CredibilityStore()
    by_first, by_second = (
        CredibilitySignals(doi="10.1/x", external_ids={scheme: value}) for value in (first, second)
    )
    names = [*by_first.keys, *by_second.keys]
    async with database.session() as session:
        await store.record(session, [replace(by_first, retracted=True)], now=NOW)
    async with database.session() as session:
        await store.record(session, [by_second], now=NOW)
        assert told(await answers(session, names), names) == {*names}

    await sweep(database)
    async with database.session() as session:
        await store.record(session, [by_first], now=NOW)
        assert told(await answers(session, names), names) == set()


@pytest.mark.parametrize("stored", ["PMC7", "7"])
@pytest.mark.parametrize("reported", ["PMC7", "7", "pmc7"])
async def test_a_pmcid_is_one_name_however_it_is_spelt(
    session: AsyncSession, stored: str, reported: str
) -> None:
    """Some providers write the `PMC` and some do not, and rows hold both."""
    session.add(record(doi=None, external_ids={"pmcid": stored}, retracted=True))
    await session.flush()
    signals = CredibilitySignals(external_ids={"pmcid": reported})

    found = await answers(session, signals.keys)
    await CredibilityStore().record(session, [signals], now=NOW)

    assert [*map(excluded, found.values())] == [True]
    assert len((await session.execute(select(SourceRecord))).scalars().all()) == 1


async def test_two_turns_that_rename_a_flagged_paper_at_once_lose_neither_name(
    database: Database,
) -> None:
    """The second had read the row before the first wrote to it."""
    store = CredibilityStore()
    named = [
        CredibilitySignals(doi="10.1/x", external_ids={"pmid": pmid}) for pmid in ("1", "2", "3")
    ]
    async with database.session() as setup:
        await store.record(setup, [replace(named[0], retracted=True)], now=NOW)

    async def second_turn() -> None:
        async with database.session() as session:
            await store.record(session, [named[2]], now=NOW)

    async with database.session() as first:
        await store.record(first, [named[1]], now=NOW)
        waiting = asyncio.create_task(second_turn())
        await until_waiting_on_a_lock(database)
    await waiting

    names = ["pmid:1", "pmid:2", "pmid:3"]
    async with database.session() as session:
        assert told(await answers(session, names), names) == {*names}


async def test_a_long_chain_of_shared_names_ends_in_a_few_queries(database: Database) -> None:
    """Three hundred rows, each linked to the next, took a query each. A paper whose links were not
    followed to their end may be linked to a flag and is out; one beside it is not touched."""
    rows = [
        record(doi=f"10.1/{i}", external_ids={"pmid": f"{(i + 1) // 2}", "s2": f"{i // 2}"})
        for i in range(300)
    ]
    rows[299].retracted = True
    rows.append(record(doi="10.1/good", external_ids={"pmid": "good"}))
    statements: list[str] = []

    async with database.session() as session:
        session.add_all(rows)
    event.listen(
        database.engine.sync_engine,
        "before_cursor_execute",
        lambda _c, _u, statement, *_: statements.append(statement),
    )
    names = ["doi:10.1/0", "doi:10.1/good"]
    async with database.session() as session:
        found = await answers(session, names)

    assert told(found, names) == {"doi:10.1/0"}
    assert len([each for each in statements if "source_records" in each]) < 10


@pytest.mark.parametrize("count", [30, 3000])
async def test_an_identifier_many_rows_share_costs_only_the_papers_that_carry_it(
    database: Database, count: int
) -> None:
    async with database.session() as session:
        await session.execute(
            insert(SourceRecord),
            [
                {
                    "doi": f"10.1/{i}",
                    "external_ids": {"mag": "0", "pmid": f"{i}"},
                    "retracted": i == count - 1,
                    "fetched_at": NOW,
                }
                for i in range(count)
            ],
        )
        session.add(record(doi="10.1/good", external_ids={"pmid": "good"}))
    names = ["doi:10.1/0", "doi:10.1/1", "doi:10.1/good"]
    async with database.session() as session:
        started = time.monotonic()
        found = await answers(session, names)
        took = time.monotonic() - started

    assert told(found, names) == {*names[:2]}
    assert took < 1.5


async def test_a_page_too_large_to_read_leaves_its_papers_out(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(credibility, "LINKED_ROWS", 3)
    session.add_all(record(doi=f"10.1/{i}") for i in range(5))
    await session.flush()
    names = [f"doi:10.1/{i}" for i in range(5)]

    assert told(await answers(session, names), names) == {*names}


async def test_a_flagged_work_without_a_doi_is_still_asked_about_by_the_id_that_flagged_it(
    session: AsyncSession,
) -> None:
    """OpenAlex can hold one paper twice and flag one of the two."""
    store = CredibilityStore()
    for identifier, retracted in (("W1", False), ("W2", True), ("W3", False)):
        ids = {"pmid": "31", "openalex": identifier}
        signals = CredibilitySignals(external_ids=ids, retracted=retracted)
        await store.record(session, [signals], now=NOW)

    held = await store.oldest_retractions(session, before=NOW + timedelta(days=1), limit=5)

    assert [work.openalex for work in held] == ["W2"]


@pytest.mark.parametrize("flagged_first", [True, False])
async def test_the_work_that_was_flagged_is_asked_about_where_one_page_names_two(
    session: AsyncSession, flagged_first: bool
) -> None:
    """The last report's OpenAlex id was the one stored, and the sweep cleared the flag on what
    OpenAlex said of the other work."""
    page = [
        CredibilitySignals(external_ids={"pmid": "31", "openalex": "W1"}, retracted=True),
        CredibilitySignals(external_ids={"pmid": "31", "openalex": "W2"}),
    ]
    store = CredibilityStore()
    await store.record(session, page if flagged_first else page[::-1], now=NOW)

    held = await store.oldest_retractions(session, before=NOW + timedelta(days=1), limit=5)

    assert [work.openalex for work in held] == ["W1"]


async def test_the_names_one_row_keeps_are_bounded(session: AsyncSession) -> None:
    store = CredibilityStore()
    for i in range(80):
        signals = CredibilitySignals(doi="10.1/x", external_ids={"core": f"{i}"})
        await store.record(session, [signals], now=NOW)

    row = (await session.execute(select(SourceRecord))).scalars().one()
    assert len(row.external_ids) < 40
    assert excluded((await answers(session, ["core:0"])).get("core:0")) is False
    assert "core:0" in await answers(session, ["core:0"])


async def test_the_retraction_sweep_writes_in_doi_order() -> None:
    """The order a turn writes in too, so the sweep and a turn cannot deadlock on shared rows
    by taking their locks in opposite orders. Each DOI once, and what is not a DOI not."""
    session = AsyncMock(spec=AsyncSession)

    marked = await CredibilityStore().set_retracted(
        session, ["https://doi.org/10.9/Z", "10.1/a", "n/a", "10.5/m", "10.9/z"], now=NOW
    )

    _, rows = session.execute.await_args.args
    assert [row["doi"] for row in rows] == ["10.1/a", "10.5/m", "10.9/z"]
    assert marked == 3


async def test_marking_a_known_paper_retracted_keeps_what_else_is_known_of_it(
    session: AsyncSession,
) -> None:
    store = CredibilityStore()
    await store.record(
        session,
        [CredibilitySignals(doi="10.1/a", external_ids={"openalex": "W1"}, citation_count=12)],
        now=NOW,
    )
    later = NOW + timedelta(days=1)

    await store.set_retracted(session, ["10.1/a", "10.1/unseen"], now=later)

    session.expire_all()
    found = await answers(session, ["doi:10.1/a", "doi:10.1/unseen"])
    assert all(excluded(record) for record in found.values())
    known = found["doi:10.1/a"]
    assert (known.external_ids, known.citation_count) == (
        {"openalex": "W1", "openalex:W1": True},
        12,
    )
    assert known.fetched_at == later
    assert "doi:10.1/unseen" in found


@pytest.mark.parametrize("retracted", [True, False])
async def test_the_record_that_knows_more_answers_for_an_identifier_two_share(
    session: AsyncSession, retracted: bool
) -> None:
    """One provider named the paper by its PMID alone, and the next by its DOI: two rows hold the
    PMID, and only one of them knows whether it is retracted."""
    store = CredibilityStore()
    await store.record(session, [CredibilitySignals(external_ids={"pmid": "31"})], now=NOW)
    await store.record(
        session,
        [CredibilitySignals(doi="10.1/a", external_ids={"pmid": "31"}, retracted=retracted)],
        now=NOW,
    )

    found = (await answers(session, ["pmid:31"]))["pmid:31"]

    assert found.doi == "10.1/a"
    assert excluded(found) is retracted


async def test_a_flagged_paper_learns_its_other_identifiers_and_keeps_its_date(
    session: AsyncSession,
) -> None:
    """Crossref's feed names a retracted paper by its DOI alone. A provider that returns it with
    its PMID is what lets the flag be found by the PMID, and `fetched_at` stays the sweep's."""
    store = CredibilityStore()
    await store.set_retracted(session, ["10.1/a"], now=NOW)

    await store.record(
        session,
        [CredibilitySignals(doi="10.1/a", external_ids={"pmid": "31"})],
        now=NOW + timedelta(days=1),
    )

    session.expire_all()
    record = (await answers(session, ["pmid:31"]))["pmid:31"]
    assert excluded(record)
    assert record.fetched_at == NOW
