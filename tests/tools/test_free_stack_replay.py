"""The offline replay reproduces production's order, checked against the real ranking stage (C4).

`tools.free_stack_data.Replay` computes what `AcademicSource` puts in front of a student from the
campaign's record — the recorded lists, the recorded signals, the recorded language verdicts —
without a database. Everything downstream of it (every provider-subset arm, every leave-one-out, the
credibility counterfactual) is read off that replay, so its equality with the shipping code is the
claim the whole evaluation rests on. It is asserted here against `candidate_ranking.rank` itself, on
real Postgres, over candidates built to exercise each stage that can reorder or drop a work:

- fusion, including works two providers returned in different renderings;
- exact score ties, decided by the credibility signals;
- a work the language check drops;
- a work a provider reports retracted.

The comparison is of the *sequence of works*, first appearance of each — the unit a grade attaches
to. A passage is a chunk of an abstract, and one work can be several.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from eulen.data.engine import Database
from eulen.knowledge.external import candidate_ranking
from eulen.knowledge.external.credibility import CredibilitySignals, CredibilityStore
from eulen.knowledge.external.fusion import fuse
from eulen.knowledge.external.language import LanguageVerifier
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.models import DocumentKind
from eulen.knowledge.rerank import NoReranker
from tools import free_stack_data as data
from tools import free_stack_v2 as campaign
from tools.free_stack_metrics import WEIGHTS
from tools.free_stack_trace import Outcome

YEAR = datetime.now(UTC).year
"""The year production reads the clock at when it ranks; the recency signal is relative to it."""
VERIFIER = LanguageVerifier(arabic_ratio=0.25)

ENGLISH = (
    "Chloroplasts convert light energy into chemical energy during the light dependent "
    "reactions of photosynthesis, producing ATP and NADPH in the thylakoid membrane."
)
ARABIC = (
    "تحول البلاستيدات الخضراء الطاقة الضوئية إلى طاقة كيميائية أثناء التفاعلات الضوئية "
    "للبناء الضوئي وتنتج جزيئات الطاقة في غشاء الثايلاكويد."
)


def candidate(
    title: str,
    *,
    language: str = "en",
    text: str = ENGLISH,
    citations: int | None = None,
    year: int | None = None,
    in_doaj: bool | None = None,
    retracted: bool = False,
) -> ExternalCandidate:
    doi = f"10.1000/{title.replace(' ', '-').lower()}"
    return ExternalCandidate(
        canonical_id=f"doi:{doi}",
        title=title,
        text=f"{text} {title}.",
        language=language,
        kind=DocumentKind.PAPER,
        url=f"https://doi.org/{doi}",
        signals=CredibilitySignals(
            doi=doi,
            citation_count=citations,
            year=year,
            in_doaj=in_doaj,
            retracted=retracted,
        ),
    )


def cells_of(
    lists: Mapping[str, Sequence[ExternalCandidate]],
) -> dict[str, data.Cell]:
    """The candidates as the campaign records them: `refs_of` is the recorder's own function."""
    return {
        name: data.Cell(
            provider=name,
            outcome=Outcome.ANSWERED,
            works=campaign.refs_of(tuple(items), VERIFIER),
        )
        for name, items in lists.items()
    }


async def production_titles(
    database: Database,
    lists: Mapping[str, Sequence[ExternalCandidate]],
) -> list[str]:
    """What the real ranking stage returns for these lists, as titles in first-appearance order."""
    fused = fuse({name: tuple(items) for name, items in lists.items()}, weights=WEIGHTS)
    passages = await candidate_ranking.rank(
        database=database,
        store=CredibilityStore(),
        reranker=NoReranker(),
        verifier=VERIFIER,
        candidates=fused,
        query="photosynthesis light reactions",
        wanted=10_000,
        disclosure="peer-reviewed or preprint literature",
        english_configuration="english",
        arabic_configuration="arabic",
    )
    seen: list[str] = []
    for passage in passages:
        if passage.document_title not in seen:
            seen.append(passage.document_title)
    return seen


def replayed_titles(
    lists: Mapping[str, Sequence[ExternalCandidate]], *, language: str
) -> list[str]:
    cells = cells_of(lists)
    replay = data.Replay(cells, language=language, now_year=YEAR)
    title_of = {
        ref.key: item.title
        for name, items in lists.items()
        for item, ref in zip(items, cells[name].works, strict=True)
    }
    return [title_of[ranked.key] for ranked in replay.order(tuple(lists), WEIGHTS)]


async def test_the_replay_orders_a_page_exactly_as_the_ranking_stage_does(
    database: Database,
) -> None:
    lists = {
        "openalex": [
            candidate("Zeta", citations=10, year=YEAR - 5),
            candidate("Alpha", citations=900, year=YEAR - 6),
            candidate("Gamma", citations=3),
            candidate("Delta"),
        ],
        # Alpha again, in a shorter rendering, at another rank: fusion sums its two positions and
        # keeps the longer text and the merged signals.
        "crossref": [
            candidate("Beta", in_doaj=True, year=YEAR - 1),
            candidate("Alpha", text="Chloroplasts convert light.", citations=901),
            candidate("Zeta"),
        ],
        # A tie at the top with openalex's first and crossref's first: three works at 1/60, split
        # by the credibility signals alone.
        "doaj": [
            candidate("Epsilon", in_doaj=True, year=YEAR),
            candidate("Beta", in_doaj=True),
        ],
    }

    assert replayed_titles(lists, language="en") == await production_titles(database, lists)


async def test_the_replay_breaks_exact_ties_by_credibility_exactly_as_production_does(
    database: Database,
) -> None:
    """Five works, one per provider, all at rank 0 — every score is 1/60 — differing only in the
    signals. Production's order among them is the credibility order, and so is the replay's."""
    lists = {
        "openalex": [candidate("Aardvark")],
        "doaj": [candidate("Badger", in_doaj=True)],
        "crossref": [candidate("Civet", citations=5000)],
        "arxiv": [candidate("Dingo", year=YEAR)],
        "springer": [candidate("Eland", citations=50, in_doaj=True, year=YEAR - 2)],
    }

    replay = replayed_titles(lists, language="en")
    production = await production_titles(database, lists)

    assert replay == production
    assert replay != sorted(replay)  # the signals moved something: this is not an identifier order


async def test_the_replay_drops_what_the_language_check_drops(database: Database) -> None:
    """An English abstract labelled Arabic: production removes it before ranking, at the price of
    the position it took in fusion."""
    lists = {
        "openalex": [
            candidate("Genuine Arabic", language="ar", text=ARABIC),
            candidate("Mislabelled", language="ar", text=ENGLISH),
            candidate("Another Arabic", language="ar", text=ARABIC),
        ]
    }

    expected = await production_titles(database, lists)

    assert "Mislabelled" not in expected
    assert replayed_titles(lists, language="ar") == expected == ["Genuine Arabic", "Another Arabic"]


async def test_the_replay_drops_a_work_a_provider_reports_retracted(database: Database) -> None:
    lists = {
        "openalex": [
            candidate("Sound"),
            candidate("Withdrawn", retracted=True),
            candidate("Also sound"),
        ]
    }

    expected = await production_titles(database, lists)

    assert expected == ["Sound", "Also sound"]
    assert replayed_titles(lists, language="en") == expected


async def test_the_replay_of_the_recorded_campaign_shape_is_stable_under_refusal(
    database: Database,
) -> None:
    """A provider that was refused is absent from both: the record says so, and production —
    which never received its list — ranks what it did receive."""
    lists = {"openalex": [candidate("Only"), candidate("Second")]}
    cells = cells_of(lists)
    cells["arxiv"] = data.Cell(provider="arxiv", outcome=Outcome.RATE_LIMITED)

    replay = data.Replay(cells, language="en", now_year=YEAR)

    assert [item.key for item in replay.order(("openalex", "arxiv"), WEIGHTS)] == [
        ref.key for ref in cells["openalex"].works
    ]
    assert await production_titles(database, lists) == ["Only", "Second"]
