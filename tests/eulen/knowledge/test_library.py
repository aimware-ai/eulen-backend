"""The two internal rungs, through their own `search` rather than through a stub (§10.1.1,
§10.5, §10.6, §10.11, §32.21).

`test_hierarchy.py` proves the *descent* handles what a rung says. This proves the rung
says the right thing: that a timeout is `error` and not `empty`, that an empty corpus is
`absent` and a searched one is `empty`, that a scope naming an attachment excludes the book
library rather than making it look barren, and that the two arms combine.

Against real Postgres, because every one of those answers comes out of a query (§29.3). A
rung tested against a stubbed repository would prove the stub.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import QueuePool
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.knowledge import corpus, library
from eulen.knowledge.models import CapabilityState, CorpusChunk, DocumentKind, NotCheckedReason
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import NoReranker
from eulen.knowledge.scope import Scope, ScopeKind, unavailable_scope_ids
from eulen.knowledge.sources import PREPRINT_NOTE, SourceRequest
from eulen.workspace.library import remove_item
from eulen.workspace.models import LibraryItem, LibraryItemKind
from tests.eulen.knowledge.test_corpus import unit_vector

PASSAGE = "Mitosis separates the chromosomes in a cell nucleus into two identical sets."
UNRELATED = "Ohm's law relates voltage, current and resistance in a conductor."

EMBED_MODEL = "test-embed"


def _rung(
    database: Database,
    *,
    owned: bool = False,
    embedding_model: str | None = None,
    floor: float = 0.0,
    candidate_limit: int = 50,
    reranker: Any = None,
) -> Any:
    factory = library.personal_material if owned else library.book_library
    return factory(
        database=database,
        reranker=reranker or NoReranker(),
        embedding_model=embedding_model,
        english_configuration="english",
        arabic_configuration="arabic",
        candidate_limit=candidate_limit,
        relevance_floor=floor,
        metering=None,
    )


def _request(**overrides: Any) -> SourceRequest:
    base: dict[str, Any] = {
        "query": "how does mitosis separate chromosomes",
        "language": "en",
        "embedding": None,
        "wanted": 8,
        "deadline_seconds": 5.0,
    }
    base.update(overrides)
    return SourceRequest(**base)


async def _write(
    session: AsyncSession,
    body: str,
    *,
    kind: DocumentKind = DocumentKind.BOOK,
    owner: uuid.UUID | None = None,
    cleared: bool = True,
) -> uuid.UUID:
    document = await corpus.add_document(
        session,
        kind=kind,
        title="A textbook",
        language="en",
        licence_cleared_at=datetime.now(UTC) if cleared else None,
        owner_user_id=owner,
    )
    chunk = await corpus.add_chunk(
        session,
        document,
        body=body,
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    return chunk.id


# ------------------------------------------------------------- the capability states ---


async def test_an_empty_corpus_is_absent_rather_than_empty(database: Database) -> None:
    """The book library is a months-long scanning operation and explicitly not a launch
    blocker (§10.1.1). Before it exists, "there is no such material" is true and "your
    course material does not cover this" is false."""
    outcome = await _rung(database).search(_request())

    assert outcome.state is CapabilityState.ABSENT
    assert outcome.passages == ()


async def test_a_searched_corpus_that_matched_nothing_is_empty(database: Database) -> None:
    """The other side of the same distinction: documents exist, and none of them is about
    this — which is a truth a student can act on."""
    async with database.session() as session:
        await _write(session, UNRELATED)

    outcome = await _rung(database).search(_request(query="photosynthesis chloroplast thylakoid"))

    assert outcome.state is CapabilityState.EMPTY


async def test_a_match_is_ok_and_carries_its_disclosure(database: Database) -> None:
    async with database.session() as session:
        chunk_id = await _write(session, PASSAGE)

    outcome = await _rung(database).search(_request())

    assert outcome.state is CapabilityState.OK
    assert [passage.chunk_id for passage in outcome.passages] == [chunk_id]
    assert outcome.passages[0].disclosure == "course material"
    assert outcome.result_count == 1


async def test_a_timeout_is_error_and_never_empty(database: Database) -> None:
    """§10.11's rule at the rung that produces it: the query might have found something, so
    reporting `empty` would assert it did not — a false statement about the student's
    coursework rather than a vague one."""
    async with database.session() as session:
        await _write(session, PASSAGE)

    outcome = await _rung(database).search(_request(deadline_seconds=0.000001))

    assert outcome.state is CapabilityState.ERROR


async def test_no_connection_is_held_while_the_reranker_answers(database: Database) -> None:
    """It is another service, with seconds to answer in. A rung that kept its connection for
    them would leave every other request waiting for one."""
    async with database.session() as session:
        await _write(session, PASSAGE)
    held: list[int] = []

    class Watching(NoReranker):
        async def rerank(self, query: str, passages: Any, **_: Any) -> tuple[Passage, ...]:
            pool = database.engine.pool
            assert isinstance(pool, QueuePool)
            held.append(pool.checkedout())
            return tuple(passages)

    outcome = await _rung(database, reranker=Watching()).search(_request())

    assert outcome.state is CapabilityState.OK
    assert held == [0]


async def test_a_failing_query_is_error_and_does_not_raise(database_settings: Any) -> None:
    """A rung is contracted to report rather than raise, because §10.11's states are
    fallback triggers and an exception is a terminal condition by construction.

    Pointed at a database that is not there, rather than at a disposed engine: `dispose`
    drops the pool and SQLAlchemy opens a fresh connection on the next checkout, so
    disposing proves nothing.
    """
    unreachable = Database(
        database_settings.model_copy(
            update={"database_url": "postgresql://nobody@127.0.0.1:1/nothing"}
        )
    )
    try:
        outcome = await _rung(unreachable).search(_request())
    finally:
        await unreachable.dispose()

    assert outcome.state is CapabilityState.ERROR


# -------------------------------------------------------------------- §10.6's scope ---


@pytest.mark.parametrize("kind", [ScopeKind.ATTACHMENT, ScopeKind.LIBRARY_ITEM])
async def test_an_object_scope_excludes_the_book_library(
    database: Database, kind: ScopeKind
) -> None:
    """Recorded as `scope_excluded` rather than `empty`: the student narrowed the turn, and
    "your course material had nothing on this" would be a claim nobody made."""
    async with database.session() as session:
        await _write(session, PASSAGE)

    outcome = await _rung(database).search(_request(scope=Scope(kind=kind, ids=(uuid.uuid4(),))))

    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.SCOPE_EXCLUDED
    assert outcome.latency_ms == 0


@pytest.mark.parametrize("kind", [ScopeKind.ATTACHMENT, ScopeKind.LIBRARY_ITEM])
async def test_an_object_scope_is_answered_by_the_rung_that_holds_it(
    database: Database, kind: ScopeKind
) -> None:
    """The mirror of the exclusion above: the rung that actually holds the object answers.

    Both object kinds are the student's own — §16.1's Library items and §7.6's uploads —
    so both belong to the personal-material rung, and both exclude the book library.
    """
    async with database.session() as session:
        owner = User(email=f"scoped-{kind.value}@example.edu.jo")
        session.add(owner)
        await session.flush()
        document = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="Their own notes",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            owner_user_id=owner.id,
        )
        await corpus.add_chunk(
            session,
            document,
            body=PASSAGE,
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )
        owner_id, document_id = owner.id, document.id

    outcome = await _rung(database, owned=True).search(
        _request(user_id=owner_id, scope=Scope(kind=kind, ids=(document_id,)))
    )

    assert outcome.state is CapabilityState.OK


async def test_course_context_excludes_no_rung(database: Database) -> None:
    """It narrows *which material is preferred*, not which source holds it — §10.5's silo
    boost is already how that preference is expressed."""
    async with database.session() as session:
        await _write(session, PASSAGE)

    outcome = await _rung(database).search(_request(scope=Scope(kind=ScopeKind.COURSE_CONTEXT)))

    assert outcome.state is CapabilityState.OK


async def test_a_document_scope_narrows_what_the_rung_returns(database: Database) -> None:
    """§10.6's ids, resolved to the documents they name and reaching the query.

    Two of the student's own documents match the turn; the scope names one, and only that
    one comes back. Without the predicate reaching the query the other would too — a scope
    that reads as applied and is not.
    """
    async with database.session() as session:
        owner = User(email="narrowing@example.edu.jo")
        session.add(owner)
        await session.flush()
        picked = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="The one the student picked",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            owner_user_id=owner.id,
        )
        inside = await corpus.add_chunk(
            session,
            picked,
            body=PASSAGE,
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )
        await _write(session, PASSAGE, kind=DocumentKind.USER_UPLOAD, owner=owner.id)
        owner_id, picked_id, inside_id = owner.id, picked.id, inside.id

    outcome = await _rung(database, owned=True).search(
        _request(user_id=owner_id, scope=Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(picked_id,)))
    )

    assert [passage.chunk_id for passage in outcome.passages] == [inside_id]


# ------------------------------------------------------------------- the two arms ---


async def test_the_scope_hint_widens_the_lexical_arm(database: Database) -> None:
    """§10.2's hint sharpens a full-text arm facing a question that is mostly preamble —
    added to the turn rather than replacing it, because the student's own terms are what
    `ts_rank_cd` scores cover density over."""
    async with database.session() as session:
        chunk_id = await _write(session, PASSAGE)

    without = await _rung(database).search(_request(query="can you help me with this please"))
    with_hint = await _rung(database).search(
        _request(query="can you help me with this please", hint="mitosis chromosomes")
    )

    assert without.state is CapabilityState.EMPTY
    assert [passage.chunk_id for passage in with_hint.passages] == [chunk_id]


async def test_a_turn_carrying_a_pasted_document_still_searches_its_question(
    database: Database,
) -> None:
    """Lexed whole, a megabyte pasted under a question made `plainto_tsquery` exceed
    Postgres's stack depth, so the rung failed on every such turn (REPORT §11). The question
    and the hint are what retrieval needs; the document is in the turn's context already."""
    async with database.session() as session:
        chunk_id = await _write(session, PASSAGE)
    pasted = " ".join(f"paragraph{index} of the committee report" for index in range(40_000))

    outcome = await _rung(database).search(
        _request(query=f"how does mitosis separate chromosomes\n\n{pasted}")
    )

    assert outcome.state is CapabilityState.OK
    assert [passage.chunk_id for passage in outcome.passages] == [chunk_id]


def test_a_question_is_never_cut_and_a_document_is_cut_at_a_word() -> None:
    question = "how does mitosis separate chromosomes " * 10
    assert library._question(_request(query=question, hint=None)) == question

    long = "word " * 5_000
    bounded = library._question(_request(query=long, hint="mitosis"))
    assert len(bounded) <= library.LEXICAL_QUERY_CHARACTERS + len(" mitosis")
    assert bounded.endswith(" mitosis")
    assert all(token == "word" for token in bounded.removesuffix(" mitosis").split())


async def test_the_course_a_question_is_about_is_searched_for_beside_it(
    database: Database,
) -> None:
    async with database.session() as session:
        chunk_id = await _write(session, "The outline of Cell Biology, week by week.")

    outcome = await _rung(database).search(
        _request(query="what comes next", about="Cell Biology BIO 101")
    )

    assert [passage.chunk_id for passage in outcome.passages] == [chunk_id]


async def test_a_passage_is_judged_on_the_question_and_not_on_the_courses_names(
    database: Database,
) -> None:
    """A passage that carries every word of the question and never names the course still clears
    the floor."""
    async with database.session() as session:
        chunk_id = await _write(session, PASSAGE)

    outcome = await _rung(database, floor=0.42).search(
        _request(about="Principles of Human Physiology مبادئ علم وظائف الأعضاء BIO 101")
    )

    assert [passage.chunk_id for passage in outcome.passages] == [chunk_id]


ARABIC_QUESTION = "كيف ينقسم الكروموسوم في الخلية؟"


async def test_an_english_book_answers_an_arabic_question_by_the_routers_english_words(
    database: Database,
) -> None:
    """A question in Arabic carries no word of an English page, so its likeness alone had to reach
    0.764 to clear the floor. Asked in the router's English words too, the page is weighed by what
    it carries of those (§32.148)."""
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="A textbook",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        answer = await corpus.add_chunk(
            session,
            document,
            body=PASSAGE,
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )
        await corpus.add_embedding(
            session, answer, model=EMBED_MODEL, embedding=unit_vector(angle=math.acos(0.6))
        )
    rung = _rung(database, embedding_model=EMBED_MODEL, floor=0.42)
    asked = _request(query=ARABIC_QUESTION, language="ar", embedding=tuple(unit_vector(angle=0.0)))

    by_its_own_words = await rung.search(asked)
    in_english = await rung.search(replace(asked, translated_terms=("mitosis", "chromosomes")))

    assert by_its_own_words.state is CapabilityState.EMPTY
    assert [passage.chunk_id for passage in in_english.passages] == [answer.id]


async def test_an_arabic_passage_keeps_what_it_is_worth_in_its_own_language(
    database: Database,
) -> None:
    """The English words are a second way to ask and never replace the first."""
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="كتاب",
            language="ar",
            licence_cleared_at=datetime.now(UTC),
        )
        answer = await corpus.add_chunk(
            session,
            document,
            body="ينقسم الكروموسوم في الخلية إلى نصفين متطابقين.",
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )

    outcome = await _rung(database, floor=0.42).search(
        _request(query=ARABIC_QUESTION, language="ar", translated_terms=("mitosis", "chromosomes"))
    )

    assert [passage.chunk_id for passage in outcome.passages] == [answer.id]


async def test_an_english_question_is_searched_by_its_own_words_alone(database: Database) -> None:
    """The router writes its words for every question. One asked in English has better ones."""
    async with database.session() as session:
        await _write(session, UNRELATED)

    outcome = await _rung(database).search(_request(translated_terms=("voltage", "resistance")))

    assert outcome.state is CapabilityState.EMPTY


async def test_the_vector_arm_joins_the_lexical_one_when_an_embedding_exists(
    database: Database,
) -> None:
    """§10.5's hybrid, through the rung rather than through the query: a passage the lexical
    arm cannot reach is still found when a vector points at it."""
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="A textbook",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        semantic = await corpus.add_chunk(
            session,
            document,
            body="Cell division apportions genetic material to daughter cells.",
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )
        await corpus.add_embedding(
            session, semantic, model=EMBED_MODEL, embedding=unit_vector(angle=0.0)
        )

    lexical_only = await _rung(database).search(_request())
    hybrid = await _rung(database, embedding_model=EMBED_MODEL).search(
        _request(embedding=tuple(unit_vector(angle=0.01)))
    )

    assert lexical_only.state is CapabilityState.EMPTY
    assert [passage.chunk_id for passage in hybrid.passages] == [semantic.id]


async def test_a_book_with_no_vectors_is_judged_on_its_lexical_arm(database: Database) -> None:
    """§11.6's "less precise ranking, never absent ranking", at the production floor. A book
    not yet embedded — mid-ingestion, or before `knowledge.reembed` has run after a model
    change — has no vector for a turn's query vector to meet, so the only evidence about it
    is lexical. Judging it on two arms capped it at `LEXICAL_WEIGHT` beneath a floor derived
    for two, so only a passage carrying nearly every term of the question survived, and the
    rung reported `empty` for one that answers it (19 of the 21 book-library consults in the
    2026-10-20 gold generation). The question here asks about a term the passage lacks."""
    async with database.session() as session:
        chunk_id = await _write(session, PASSAGE)

    outcome = await _rung(database, embedding_model=EMBED_MODEL, floor=0.42).search(
        _request(
            query="how does mitosis separate chromosomes during anaphase",
            embedding=tuple(unit_vector(angle=0.0)),
        )
    )

    assert outcome.state is CapabilityState.OK
    assert [passage.chunk_id for passage in outcome.passages] == [chunk_id]


async def test_a_lexical_match_beyond_the_vector_arms_reach_keeps_its_real_cosine(
    database: Database,
) -> None:
    """The vector arm returns its nearest `candidate_limit` chunks, so a chunk the lexical arm
    found further down had a vector score of zero — not its similarity, an artefact of where
    the nearest-neighbour list was cut, and one that grows with the corpus. Its real cosine is
    the vector arm's claim about it, which is what the relevance floor weighs."""
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="A textbook",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        nearest = await corpus.add_chunk(
            session,
            document,
            body=UNRELATED,
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )
        await corpus.add_embedding(
            session, nearest, model=EMBED_MODEL, embedding=unit_vector(angle=0.0)
        )
        answer = await corpus.add_chunk(
            session,
            document,
            body=PASSAGE,
            order_index=1,
            english_configuration="english",
            arabic_configuration="arabic",
        )
        await corpus.add_embedding(
            session, answer, model=EMBED_MODEL, embedding=unit_vector(angle=0.3)
        )

    outcome = await _rung(
        database, embedding_model=EMBED_MODEL, floor=0.6, candidate_limit=1
    ).search(_request(embedding=tuple(unit_vector(angle=0.0))))

    assert [passage.chunk_id for passage in outcome.passages] == [answer.id]


async def test_an_embedding_without_a_configured_model_drops_the_vector_arm(
    database: Database,
) -> None:
    """ "Configuration is not availability" (§32.44): a deployment with no embedding model
    ranks on the lexical arm alone rather than querying vectors that are not there."""
    async with database.session() as session:
        chunk_id = await _write(session, PASSAGE)

    outcome = await _rung(database, embedding_model=None).search(
        _request(embedding=tuple(unit_vector(angle=0.0)))
    )

    assert [passage.chunk_id for passage in outcome.passages] == [chunk_id]


async def test_the_rung_returns_no_more_than_it_was_asked_for(database: Database) -> None:
    """`wanted` is what the descent still needs, so a rung reached after a thin one fills
    the gap rather than re-filling the whole selection."""
    async with database.session() as session:
        for index in range(5):
            await _write(session, f"{PASSAGE} Variation number {index}.")

    outcome = await _rung(database).search(_request(wanted=2))

    assert len(outcome.passages) == 2


async def test_an_uncleared_document_never_reaches_a_rung(database: Database) -> None:
    """§10.3.1's gate, asserted where a student would actually meet it."""
    async with database.session() as session:
        await _write(session, PASSAGE, cleared=False)

    outcome = await _rung(database).search(_request())

    assert outcome.state is CapabilityState.ABSENT


async def test_one_students_upload_is_absent_to_another(database: Database) -> None:
    """§32.21's tenant filter, through the rung: not merely filtered out of the results but
    honestly reported as material this student does not have."""
    async with database.session() as session:
        owner = User(email="owner-rung@example.edu.jo")
        intruder = User(email="intruder-rung@example.edu.jo")
        session.add_all([owner, intruder])
        await session.flush()
        await _write(session, PASSAGE, kind=DocumentKind.USER_UPLOAD, owner=owner.id)
        owner_id, intruder_id = owner.id, intruder.id

    theirs = await _rung(database, owned=True).search(_request(user_id=owner_id))
    other = await _rung(database, owned=True).search(_request(user_id=intruder_id))

    assert theirs.state is CapabilityState.OK
    assert other.state is CapabilityState.ABSENT


# --------------------------------------------------- a shared answer (§16.5) ---


async def _own_upload(database: Database) -> tuple[uuid.UUID, uuid.UUID]:
    """One student and one of their own uploads that matches the turn: `(owner, document)`."""
    async with database.session() as session:
        owner = User(email=f"shared-{uuid.uuid4().hex}@example.edu.jo")
        session.add(owner)
        await session.flush()
        document = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="Private revision notes",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            owner_user_id=owner.id,
        )
        await corpus.add_chunk(
            session,
            document,
            body=PASSAGE,
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )
        return owner.id, document.id


@pytest.mark.parametrize("scope", [None, Scope(kind=ScopeKind.COURSE_CONTEXT)])
async def test_a_shared_answer_leaves_the_students_own_uploads_unread(
    database: Database, scope: Scope | None
) -> None:
    """A turn in a shared thread is answered for a whole study group, so automatic retrieval
    must not publish a student's private upload to it — recorded as its own reason, never as
    `empty`, because the rung was not asked."""
    owner_id, _ = await _own_upload(database)

    outcome = await _rung(database, owned=True).search(
        _request(user_id=owner_id, shared=True, scope=scope)
    )

    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.SHARED_THREAD
    assert outcome.passages == ()


@pytest.mark.parametrize("kind", [ScopeKind.ATTACHMENT, ScopeKind.LIBRARY_ITEM])
async def test_a_shared_answer_reads_the_material_the_student_named(
    database: Database, kind: ScopeKind
) -> None:
    """Explicitly scoping a group turn to their own item is the student bringing it to the
    group, which is theirs to decide."""
    owner_id, document_id = await _own_upload(database)

    outcome = await _rung(database, owned=True).search(
        _request(user_id=owner_id, shared=True, scope=Scope(kind=kind, ids=(document_id,)))
    )

    assert outcome.state is CapabilityState.OK


async def test_a_shared_answer_still_reads_course_material(database: Database) -> None:
    """Only the student's own material is private; the book library answers a group turn
    exactly as it answers a private one."""
    async with database.session() as session:
        await _write(session, PASSAGE)

    outcome = await _rung(database).search(_request(shared=True))

    assert outcome.state is CapabilityState.OK


@pytest.mark.parametrize("owned", [False, True])
async def test_both_internal_rungs_are_always_available(database: Database, owned: bool) -> None:
    """They need nothing beyond the Postgres this backend already requires — no key, no
    contract, no third party. A rung whose availability can lapse is one of Phase 8's."""
    assert _rung(database, owned=owned).available()


# ------------------------------- a Library item resolves to the document it stands for ---


async def _library_item(
    session: AsyncSession,
    owner: uuid.UUID,
    *,
    kind: LibraryItemKind,
    item_id: uuid.UUID | None = None,
    bookmarked: uuid.UUID | None = None,
) -> uuid.UUID:
    item = LibraryItem(
        id=item_id or uuid.uuid4(),
        user_id=owner,
        kind=kind,
        title="An item",
        bookmarked_document_id=bookmarked,
    )
    session.add(item)
    await session.flush()
    return item.id


async def _student(session: AsyncSession, label: str) -> uuid.UUID:
    user = User(email=f"{label}-{uuid.uuid4().hex[:8]}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user.id


async def _document(
    session: AsyncSession,
    *,
    kind: DocumentKind,
    owner: uuid.UUID | None,
    cleared: bool = True,
) -> tuple[uuid.UUID, uuid.UUID]:
    """`(document, chunk)` holding `PASSAGE`."""
    row = await corpus.add_document(
        session,
        kind=kind,
        title="A saved source",
        language="en",
        licence_cleared_at=datetime.now(UTC) if cleared else None,
        owner_user_id=owner,
    )
    chunk = await corpus.add_chunk(
        session,
        row,
        body=PASSAGE,
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    return row.id, chunk.id


def _scope(*ids: uuid.UUID) -> Scope:
    return Scope(kind=ScopeKind.LIBRARY_ITEM, ids=ids)


async def test_a_bookmarked_book_is_read_from_the_item_the_student_sees(
    database: Database,
) -> None:
    """The defect: a bookmark's item id names nothing in the corpus, and the personal rung
    admitted only `user_upload`, so scoping a turn to a bookmark retrieved nothing at all."""
    async with database.session() as session:
        student = await _student(session, "bookmarker")
        book, chunk = await _document(session, kind=DocumentKind.BOOK, owner=None)
        item = await _library_item(session, student, kind=LibraryItemKind.BOOKMARK, bookmarked=book)

    answered = await _rung(database).search(_request(user_id=student, scope=_scope(item)))
    declined = await _rung(database, owned=True).search(
        _request(user_id=student, scope=_scope(item))
    )

    assert answered.state is CapabilityState.OK
    assert [passage.chunk_id for passage in answered.passages] == [chunk]
    # The student's own rung holds none of what was named, so it steps aside rather than
    # reporting `empty` about material it was never asked to search.
    assert declined.state is CapabilityState.NOT_CHECKED
    assert declined.not_checked_reason is NotCheckedReason.SCOPE_EXCLUDED


async def test_a_bookmarks_document_id_still_scopes_the_turn(database: Database) -> None:
    """What the API previously required of a client, and still works."""
    async with database.session() as session:
        student = await _student(session, "raw")
        book, chunk = await _document(session, kind=DocumentKind.BOOK, owner=None)

    outcome = await _rung(database).search(_request(user_id=student, scope=_scope(book)))

    assert [passage.chunk_id for passage in outcome.passages] == [chunk]


@pytest.mark.parametrize("kind", [ScopeKind.ATTACHMENT, ScopeKind.LIBRARY_ITEM])
async def test_a_file_the_student_named_answers_however_little_it_matches(
    database: Database, kind: ScopeKind
) -> None:
    """The floor decides when to look elsewhere, and a turn about one file looks nowhere else. An
    Arabic question shares no word with an English file, and its passage is still the nearest one
    there is. Unnamed, the same passage stays under the floor."""
    async with database.session() as session:
        student = await _student(session, "named")
        document, chunk = await _document(session, kind=DocumentKind.USER_UPLOAD, owner=student)
        await corpus.add_embedding(
            session,
            await session.get_one(CorpusChunk, chunk),
            model=EMBED_MODEL,
            embedding=unit_vector(angle=0.9),
        )
    rung = _rung(database, owned=True, embedding_model=EMBED_MODEL, floor=0.42)
    asked: dict[str, Any] = {
        "query": "كيف تنقسم الخلية؟",
        "language": "ar",
        "embedding": tuple(unit_vector(angle=0.0)),
        "user_id": student,
    }

    unnamed = await rung.search(_request(**asked))
    named = await rung.search(_request(**asked, scope=Scope(kind=kind, ids=(document,))))

    assert unnamed.state is CapabilityState.EMPTY
    assert [passage.chunk_id for passage in named.passages] == [chunk]


async def test_an_imported_reference_is_read_when_the_turn_names_it(database: Database) -> None:
    async with database.session() as session:
        student = await _student(session, "importer")
        paper, chunk = await _document(session, kind=DocumentKind.PAPER, owner=student)
        item = await _library_item(
            session, student, kind=LibraryItemKind.REFERENCE_IMPORT, item_id=paper
        )

    outcome = await _rung(database, owned=True).search(
        _request(user_id=student, scope=_scope(item))
    )

    assert outcome.state is CapabilityState.OK
    assert [passage.chunk_id for passage in outcome.passages] == [chunk]


async def test_an_imported_reference_is_read_without_the_turn_naming_it(
    database: Database,
) -> None:
    """An import is the student's, and `paper` is the kind it is stored as — so the personal
    rung reads it unasked (founder, 2026-10-13; `library.PERSONAL_KINDS`), which is what keeps
    an imported reference from being a dead end for retrieval.

    What keeps it honest is §22.4's disclosure: the *document* decides the words, so an
    imported paper is described as literature rather than as material the student wrote."""
    async with database.session() as session:
        student = await _student(session, "import")
        _, chunk = await _document(session, kind=DocumentKind.PAPER, owner=student)

    outcome = await _rung(database, owned=True).search(_request(user_id=student))

    assert outcome.state is CapabilityState.OK
    assert [passage.chunk_id for passage in outcome.passages] == [chunk]
    assert outcome.passages[0].disclosure == "peer-reviewed or preprint literature"


async def test_a_saved_preprint_is_described_as_one_when_the_library_serves_it_back(
    database: Database,
) -> None:
    """The defect: an academic rung described a preprint as one, and the personal-material rung
    serving the same saved paper described it as "peer-reviewed or preprint literature", because
    the fact was decided while fetching and never stored. It is a fact about the document."""
    async with database.session() as session:
        student = await _student(session, "preprint")
        row = await corpus.add_document(
            session,
            kind=DocumentKind.PAPER,
            title="A saved preprint",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            owner_user_id=student,
            preprint=True,
        )
        chunk = await corpus.add_chunk(
            session,
            row,
            body=PASSAGE,
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )

    outcome = await _rung(database, owned=True).search(_request(user_id=student))

    assert [passage.chunk_id for passage in outcome.passages] == [chunk.id]
    assert outcome.passages[0].disclosure == PREPRINT_NOTE


async def test_another_students_imported_reference_cannot_be_named(database: Database) -> None:
    async with database.session() as session:
        mine = await _student(session, "mine")
        theirs = await _student(session, "theirs")
        paper, _ = await _document(session, kind=DocumentKind.PAPER, owner=theirs)
        their_item = await _library_item(
            session, theirs, kind=LibraryItemKind.REFERENCE_IMPORT, item_id=paper
        )

    by_item = await _rung(database, owned=True).search(
        _request(user_id=mine, scope=_scope(their_item))
    )
    by_document = await _rung(database, owned=True).search(
        _request(user_id=mine, scope=_scope(paper))
    )

    assert by_item.passages == () and by_document.passages == ()


async def test_a_named_corpus_paper_is_served_as_literature_never_as_the_students_own_material(
    database: Database,
) -> None:
    """Cached papers are `paper` too, and ownerless. When a turn names one, the named id is the
    authority (`library.SAVED_KINDS`, founder 2026-10-13) — a bookmark the student holds is the
    only way to reach it — and §22.4 is what stops it being passed off as theirs: the disclosure
    follows the *document*, so a cached paper is literature whoever asked for it.

    Unscoped it stays unreadable: naming it is what made it reachable."""
    async with database.session() as session:
        student = await _student(session, "cached")
        cached, chunk = await _document(session, kind=DocumentKind.PAPER, owner=None)

    named = await _rung(database, owned=True).search(
        _request(user_id=student, scope=_scope(cached))
    )
    unscoped = await _rung(database, owned=True).search(_request(user_id=student))

    assert named.state is CapabilityState.OK
    assert [passage.chunk_id for passage in named.passages] == [chunk]
    assert named.passages[0].disclosure == "peer-reviewed or preprint literature"
    assert unscoped.passages == ()


async def test_a_bookmarked_book_without_a_licence_is_never_read(database: Database) -> None:
    async with database.session() as session:
        student = await _student(session, "uncleared")
        book, _ = await _document(session, kind=DocumentKind.BOOK, owner=None, cleared=False)
        item = await _library_item(session, student, kind=LibraryItemKind.BOOKMARK, bookmarked=book)

    outcome = await _rung(database).search(_request(user_id=student, scope=_scope(item)))

    assert outcome.passages == ()
    assert outcome.state is CapabilityState.NOT_CHECKED


async def test_a_bookmark_of_another_students_upload_reads_nothing(database: Database) -> None:
    async with database.session() as session:
        student = await _student(session, "snoop")
        owner = await _student(session, "owner")
        upload, _ = await _document(session, kind=DocumentKind.USER_UPLOAD, owner=owner)
        item = await _library_item(
            session, student, kind=LibraryItemKind.BOOKMARK, bookmarked=upload
        )

    outcome = await _rung(database, owned=True).search(
        _request(user_id=student, scope=_scope(item))
    )

    assert outcome.passages == ()


# ------------------------------- which rung a scope excludes, decided without a database ---


def test_an_attachment_scope_excludes_the_book_library_before_any_query() -> None:
    scope = Scope(kind=ScopeKind.ATTACHMENT, ids=(uuid.uuid4(),))

    assert library._scope_exclusion(scope, owned=False) is NotCheckedReason.SCOPE_EXCLUDED
    assert library._scope_exclusion(scope, owned=True) is None


def test_a_library_item_scope_is_not_excluded_up_front_from_either_rung() -> None:
    """It may be an upload (the student's rung) or a bookmarked book (the library's); each
    rung resolves the item and steps aside if it holds none of what was named."""
    scope = _scope(uuid.uuid4())

    assert library._scope_exclusion(scope, owned=False) is None
    assert library._scope_exclusion(scope, owned=True) is None


# ---------------------------------- a Library scope is checked before a turn is submitted ---


async def _new_document(
    session: AsyncSession, *, owner: uuid.UUID | None, kind: DocumentKind, cleared: bool = True
) -> uuid.UUID:
    document = await corpus.add_document(
        session,
        kind=kind,
        title="A document",
        language="en",
        licence_cleared_at=datetime.now(UTC) if cleared else None,
        owner_user_id=owner,
    )
    return document.id


async def _new_student(session: AsyncSession) -> uuid.UUID:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user.id


async def test_a_scope_naming_only_what_the_student_can_read_is_available(
    database: Database,
) -> None:
    async with database.session() as session:
        student = await _new_student(session)
        upload = await _new_document(session, owner=student, kind=DocumentKind.USER_UPLOAD)
        await _library_item(session, student, kind=LibraryItemKind.UPLOAD, item_id=upload)
        book = await _new_document(session, owner=None, kind=DocumentKind.BOOK)
        bookmark = await _library_item(
            session, student, kind=LibraryItemKind.BOOKMARK, bookmarked=book
        )

        unavailable = await unavailable_scope_ids(
            session,
            Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(upload, bookmark, book)),
            user_id=student,
        )

    assert unavailable == ()


async def test_every_unreadable_item_is_unavailable_whatever_the_reason(
    database: Database,
) -> None:
    """Nonexistent, another student's (an upload or a bookmark), one the student removed (either),
    and a bookmark whose book is not cleared are all just unavailable — the result cannot tell
    them apart."""
    async with database.session() as session:
        student = await _new_student(session)
        stranger = await _new_student(session)
        theirs = await _new_document(session, owner=stranger, kind=DocumentKind.USER_UPLOAD)
        await _library_item(session, stranger, kind=LibraryItemKind.UPLOAD, item_id=theirs)
        their_book = await _new_document(session, owner=None, kind=DocumentKind.BOOK)
        their_bookmark = await _library_item(
            session, stranger, kind=LibraryItemKind.BOOKMARK, bookmarked=their_book
        )
        uncleared = await _new_document(session, owner=None, kind=DocumentKind.BOOK, cleared=False)
        own_uncleared = await _library_item(
            session, student, kind=LibraryItemKind.BOOKMARK, bookmarked=uncleared
        )
        removed = await _new_document(session, owner=student, kind=DocumentKind.USER_UPLOAD)
        await _library_item(session, student, kind=LibraryItemKind.UPLOAD, item_id=removed)
        book = await _new_document(session, owner=None, kind=DocumentKind.BOOK)
        removed_bookmark = await _library_item(
            session, student, kind=LibraryItemKind.BOOKMARK, bookmarked=book
        )
        for item in (removed, removed_bookmark):
            await remove_item(session, student, item)
        wanted = (theirs, their_bookmark, own_uncleared, removed, removed_bookmark, uuid.uuid4())

        unavailable = await unavailable_scope_ids(
            session, Scope(kind=ScopeKind.LIBRARY_ITEM, ids=wanted), user_id=student
        )

    assert unavailable == wanted


async def test_only_the_unreadable_ids_are_named_in_the_order_given(database: Database) -> None:
    async with database.session() as session:
        student = await _new_student(session)
        upload = await _new_document(session, owner=student, kind=DocumentKind.USER_UPLOAD)
        await _library_item(session, student, kind=LibraryItemKind.UPLOAD, item_id=upload)
        missing = uuid.uuid4()

        unavailable = await unavailable_scope_ids(
            session, Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(missing, upload)), user_id=student
        )

    assert unavailable == (missing,)


@pytest.mark.parametrize("kind", [ScopeKind.COURSE_CONTEXT, None])
async def test_a_scope_naming_no_objects_has_nothing_to_check(
    database: Database, kind: ScopeKind | None
) -> None:
    """`course_context` and an absent scope name nothing to refuse. Attachments are checked
    here too (`tests/eulen/chat/test_turn_library_scope.py`)."""
    scope = None if kind is None else Scope(kind=kind)
    async with database.session() as session:
        student = await _new_student(session)

        assert await unavailable_scope_ids(session, scope, user_id=student) == ()
