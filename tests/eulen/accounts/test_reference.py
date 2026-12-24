"""Alias resolution and the unresolved-value path (§4.2, §5.4, §22.1).

§10.5's silo selection is keyed on the reference entity's id, so two ids for one
university is two half-populated silos — which makes normalisation a *retrieval quality*
concern rather than a cosmetic one. The Arabic cases are not an afterthought here for the
same reason they are not anywhere else (§22.1): a student writing their university's name
in Arabic has to reach the same row as one writing it in English.

The unresolved path is tested for the property that is easy to get wrong and impossible
to notice: **two students typing the same unrecognised name must end up on one row.**
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.ledger import lock_account
from eulen.accounts.models import Major, University, User
from eulen.accounts.reference import (
    MAX_NAME_LENGTH,
    ReferenceNameTooLongError,
    ReferenceResolver,
    display_name,
    fold,
    normalise,
)
from eulen.data.engine import Database
from eulen.knowledge.models import CorpusDocument, DocumentKind
from eulen.knowledge.silos import UNIVERSITY_AND_MAJOR_BOOST, Silo
from eulen.memory.models import MemoryCategory, MemoryStatus, UserMemory
from tests.conftest import until_waiting_on_a_lock

JUST_EN = "Jordan University of Science and Technology"
JUST_AR = "جامعة العلوم والتكنولوجيا الأردنية"


async def _curated(session: AsyncSession) -> University:
    university = University(
        match_key=normalise(JUST_EN),
        canonical_name_en=JUST_EN,
        canonical_name_ar=JUST_AR,
        aliases=[normalise("JUST"), normalise(JUST_AR)],
        country="JO",
        curated=True,
    )
    session.add(university)
    await session.flush()
    return university


# ------------------------------------------------------------------ normalisation ---


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("JUST", "just"),
        ("  Yarmouk   University  ", "Yarmouk University"),
        ("Al-Balqa Applied University", "Al Balqa Applied University"),
        ("University of Jordan.", "University of Jordan"),
    ],
)
def test_english_spellings_that_must_agree(left: str, right: str) -> None:
    """Case, spacing and punctuation are how one name is typed two ways."""
    assert normalise(left) == normalise(right)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        # Tatweel: purely typographic elongation.
        ("جـــامعة اليرموك", "جامعة اليرموك"),
        # Harakat, which Arabic is ordinarily written without.
        ("جَامِعَة اليَرموك", "جامعة اليرموك"),
        # Alef variants a keyboard produces interchangeably.
        ("جامعة آل البيت", "جامعة ال البيت"),
        ("الأردنية", "الاردنية"),
        # Teh marbuta and heh.
        ("جامعه اليرموك", "جامعة اليرموك"),
        # Alef maksura and yeh.
        ("مستشفى", "مستشفي"),
    ],
)
def test_arabic_spellings_that_must_agree(left: str, right: str) -> None:
    """§22.1: Arabic is not a second-class path. Each of these is one institution's name
    typed two ways on two keyboards, and a lookup that treated them as two institutions
    would be wrong in the ordinary case rather than the unusual one."""
    assert normalise(left) == normalise(right)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("Jordan University", JUST_EN),
        ("جامعة اليرموك", "جامعة الأردنية"),
        ("Physics", "Applied Physics"),
    ],
)
def test_different_names_stay_different(left: str, right: str) -> None:
    """Normalisation is deliberately shallow. A distance metric that merged
    `Jordan University` with `Jordan University of Science and Technology` would be a
    silent retrieval-scope error, and §22.1 would require it to be as reliable in Arabic
    as in English before it could ship."""
    assert normalise(left) != normalise(right)


def test_normalisation_is_idempotent() -> None:
    """A `match_key` is normalised once at write and again at read; the two must agree,
    or a row becomes unreachable by the value that created it."""
    for value in ("JUST", JUST_AR, "  Al-Balqa  ", "جـــامعة"):
        assert normalise(normalise(value)) == normalise(value)


# --------------------------------------------------------------------- resolution ---


async def test_a_canonical_name_resolves(session: AsyncSession) -> None:
    curated = await _curated(session)

    resolved = await ReferenceResolver(session).resolve(University, JUST_EN)

    assert resolved.id == curated.id


@pytest.mark.parametrize("typed", ["JUST", "just", " just ", JUST_AR])
async def test_an_alias_resolves(session: AsyncSession, typed: str) -> None:
    """Abbreviations and the Arabic name both reach the same row, which is what keeps
    §10.5's silo whole."""
    curated = await _curated(session)

    resolved = await ReferenceResolver(session).resolve(University, typed)

    assert resolved.id == curated.id


async def test_resolution_never_creates_a_row_for_a_known_name(
    session: AsyncSession,
) -> None:
    await _curated(session)
    await ReferenceResolver(session).resolve(University, "JUST")

    assert len((await session.execute(select(University))).scalars().all()) == 1


async def test_a_curated_row_wins_over_an_uncurated_one(session: AsyncSession) -> None:
    """The reason resolution orders by `curated`.

    Curation folds an uncurated row into a canonical one by adding its `match_key` to
    that row's aliases. Without the ordering the orphan would keep winning, and every
    student who typed that spelling would stay on it.
    """
    resolver = ReferenceResolver(session)
    orphan = await resolver.resolve(University, "Yarmook Univercity")
    session.add(
        University(
            match_key=normalise("Yarmouk University"),
            canonical_name_en="Yarmouk University",
            aliases=[orphan.match_key],
            curated=True,
        )
    )
    await session.flush()

    resolved = await resolver.resolve(University, "Yarmook Univercity")

    assert resolved.curated is True
    assert resolved.id != orphan.id


# ------------------------------------------------------------------------- folding ---


async def _student(session: AsyncSession, university: University, major: Major) -> User:
    user = User(email="student@example.edu.jo", university_id=university.id, major_id=major.id)
    session.add(user)
    await session.flush()
    return user


async def test_folding_moves_every_reference_onto_the_curated_row(session: AsyncSession) -> None:
    """A student who typed `JUST` before it was curated, the fact tied to it and the book scanned
    for it all end on the curated id, so the book still ranks as their university's (§10.5)."""
    resolver = ReferenceResolver(session)
    typed = await resolver.resolve(University, "JUST")
    major = await resolver.resolve(Major, "Physics")
    student = await _student(session, typed, major)
    fact = UserMemory(
        user_id=student.id,
        content="Their physics labs are on Tuesdays",
        category=MemoryCategory.PREFERENCE,
        status=MemoryStatus.ACTIVE,
        university_id=typed.id,
    )
    book = CorpusDocument(
        kind=DocumentKind.BOOK,
        title="Physics I",
        language="en",
        university_id=typed.id,
        major_id=major.id,
    )
    session.add_all([fact, book])
    curated = await _curated(session)

    moved = await fold(session)

    assert moved == 3
    for row in (student, fact, book):
        await session.refresh(row)
        assert row.university_id == curated.id
    assert (student.major_id, student.context_changed_at) == (major.id, None)
    boost = Silo(university_id=student.university_id, major_id=student.major_id).boost(
        university_id=book.university_id, major_id=book.major_id
    )
    assert boost == UNIVERSITY_AND_MAJOR_BOOST
    assert await fold(session) == 0


async def test_folding_waits_for_an_account_before_it_touches_the_accounts_facts(
    database: Database,
) -> None:
    """Whoever writes a student's facts holds their account first. A fold that took a fact and
    then wanted the account would leave each waiting for the other."""
    async with database.session() as session:
        resolver = ReferenceResolver(session)
        typed = await resolver.resolve(University, "JUST")
        student = await _student(session, typed, await resolver.resolve(Major, "Physics"))
        fact = UserMemory(
            user_id=student.id,
            content="Their physics labs are on Tuesdays",
            category=MemoryCategory.PREFERENCE,
            status=MemoryStatus.ACTIVE,
            university_id=typed.id,
        )
        session.add(fact)
        await _curated(session)

    async def folding() -> int:
        async with database.session() as session:
            return await fold(session)

    async with database.session() as learning:
        assert await lock_account(learning, student.id)
        folded = asyncio.create_task(folding())
        await until_waiting_on_a_lock(database)
        free = await learning.scalar(
            select(UserMemory.id).where(UserMemory.id == fact.id).with_for_update(skip_locked=True)
        )

    assert free == fact.id
    assert await folded == 2


async def test_folding_leaves_a_name_two_curated_rows_claim(session: AsyncSession) -> None:
    """Which of the two it meant is not knowable, so nothing is moved on a guess."""
    resolver = ReferenceResolver(session)
    typed = await resolver.resolve(University, "The University")
    student = await _student(session, typed, await resolver.resolve(Major, "Physics"))
    for name in ("First University", "Second University"):
        session.add(
            University(
                match_key=normalise(name),
                canonical_name_en=name,
                aliases=[typed.match_key],
                curated=True,
            )
        )
    await session.flush()

    assert await fold(session) == 0
    await session.refresh(student)
    assert student.university_id == typed.id


# --------------------------------------------------------- the unresolved-value path ---


async def test_an_unknown_name_becomes_an_uncurated_row(session: AsyncSession) -> None:
    """§4.2: free-text input "resolves to one, or is stored unresolved". Unresolved is a
    real row, so `users.university_id` is always a real foreign key."""
    resolved = await ReferenceResolver(session).resolve(University, "A College Nobody Curated")

    assert resolved.curated is False
    assert resolved.canonical_name_en == "A College Nobody Curated"
    assert resolved.canonical_name_ar is None
    assert resolved.aliases == []


async def test_the_students_own_text_is_kept_as_typed(session: AsyncSession) -> None:
    """The normalised form is the key; the display form is what they wrote. Storing the
    normalised one would show a student their university in lower case with the
    punctuation stripped out."""
    resolved = await ReferenceResolver(session).resolve(Major, "  Bio-Medical Engineering  ")

    assert resolved.canonical_name_en == "Bio-Medical Engineering"
    assert resolved.match_key == "bio medical engineering"


async def test_two_spellings_of_one_unknown_name_share_a_row(
    session: AsyncSession,
) -> None:
    """The whole reason `match_key` exists. Two students typing the same unrecognised
    university differently must not produce two silos."""
    resolver = ReferenceResolver(session)

    first = await resolver.resolve(University, "A College Nobody Curated")
    second = await resolver.resolve(University, "  a college  nobody curated ")

    assert first.id == second.id


async def test_concurrent_first_uses_of_one_unknown_name_share_a_row(
    database: Database,
) -> None:
    """The race the unique index on `match_key` exists to lose safely.

    Two students typing the same unrecognised name at the same moment: one insert wins,
    the other's `ON CONFLICT DO NOTHING` is a no-op, and the re-read hands it the
    winner's row rather than an error.
    """

    async def resolve() -> University:
        async with database.session() as session:
            return await ReferenceResolver(session).resolve(University, "Simultaneous College")

    first, second = await asyncio.gather(resolve(), resolve())

    assert first.id == second.id
    async with database.session() as reader:
        assert len((await reader.execute(select(University))).scalars().all()) == 1


async def test_universities_and_majors_do_not_share_a_namespace(
    session: AsyncSession,
) -> None:
    """Two tables, not one with a discriminator — which is why they share a mixin rather
    than a base class."""
    resolver = ReferenceResolver(session)

    university = await resolver.resolve(University, "Physics")
    major = await resolver.resolve(Major, "Physics")

    assert university.id != major.id


async def test_an_overlong_name_is_refused(session: AsyncSession) -> None:
    """An uncurated row is student-authored text in a shared reference table, so the
    input is bounded even though the column is `TEXT` (§4.2 names no lengths)."""
    with pytest.raises(ReferenceNameTooLongError):
        await ReferenceResolver(session).resolve(University, "x" * (MAX_NAME_LENGTH + 1))


# -------------------------------------------------------------------- the display ---


async def test_an_arabic_reader_sees_the_arabic_name(session: AsyncSession) -> None:
    curated = await _curated(session)

    assert display_name(curated, arabic=True) == JUST_AR
    assert display_name(curated, arabic=False) == JUST_EN


async def test_a_missing_arabic_name_falls_back_rather_than_blanking(
    session: AsyncSession,
) -> None:
    """§22.1 requires equal polish, not an invented translation. A blank loses the fact;
    a machine translation invents one."""
    uncurated = await ReferenceResolver(session).resolve(University, "A College")

    assert display_name(uncurated, arabic=True) == "A College"
