"""Superseding, purging and retention, against real Postgres (§10.3, §10.12, §6.2).

**The assertion this module exists for is `test_a_changed_source_no_longer_fails_when_a
_released_answer_cites_it`.** `message_citations.chunk_id` is a real foreign key, and every
replacement path used to delete a document's chunks outright — so the first time a student
cited an external source and that source's body later changed, Postgres raised a foreign-key
violation on the request path, `materialise_each` logged "an external result could not be
materialised", and the source was gone for that student on every later turn, because the
body would still differ next time (`eval/thinking/REPORT.md` §3.6).

Everything else here holds the two halves of the guarantee apart, because that is where a
regression would go: retrieval must stop returning a superseded chunk, and resolution must
keep returning it. A change that filtered both would pass a test that only checked the
first.

Against the real queries rather than doubles, for `test_licence_gate.py`'s reason: the
predicate under test is a `WHERE` clause, and a unit test over a stubbed repository proves
that the stub filters.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from eulen.accounts.ledger import Purpose
from eulen.accounts.models import User
from eulen.chat.models import (
    Generation,
    GenerationStatus,
    Message,
    MessageCitation,
    MessageRole,
    Thread,
)
from eulen.data.engine import Database
from eulen.data.objects import (
    ObjectStorage,
    StoragePrefix,
    StoredObject,
    content_addressed_key,
)
from eulen.knowledge import corpus, lifecycle, ranking
from eulen.knowledge.models import (
    VISUAL_EMBEDDING_DIMENSIONS,
    CorpusChunk,
    CorpusChunkEmbedding,
    CorpusDocument,
    CorpusLexemeFrequency,
    CorpusLexemeTotal,
    CorpusPageEmbedding,
    CorpusPageImage,
    DocumentKind,
    PageEmbeddingRole,
)
from eulen.workspace import writer
from eulen.workspace.models import EditorKind, LibraryItem, LibraryItemKind

BODY = "Ribosomes translate messenger RNA into polypeptide chains during elongation."
QUERY = "ribosomes translate messenger RNA polypeptide"

VISUAL_MODEL = "cohere/embed-5-fast"
"""The one page-embedding model production writes (§33.1 item 5)."""


async def _document(
    session: AsyncSession, *, body: str = BODY, owner: uuid.UUID | None = None
) -> tuple[uuid.UUID, uuid.UUID]:
    """One cleared document with one chunk. Returns `(document_id, chunk_id)`."""
    document = await corpus.add_document(
        session,
        kind=DocumentKind.BOOK,
        title="A cell biology textbook",
        language="en",
        licence_cleared_at=datetime.now(UTC),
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
    return document.id, chunk.id


async def _cite(session: AsyncSession, chunk_id: uuid.UUID) -> uuid.UUID:
    """A released answer citing `chunk_id`, through the real rows a turn writes."""
    user = User(email=f"cites-{uuid.uuid4().hex[:8]}@example.test")
    session.add(user)
    await session.flush()
    thread = Thread(user_id=user.id, title="A thread")
    session.add(thread)
    await session.flush()
    identifier = uuid.uuid4()
    message = Message(
        id=identifier,
        thread_id=thread.id,
        role=MessageRole.ASSISTANT,
        content="Ribosomes translate mRNA.",
        # A root message is its own branch root (§7.3), and the sequence is the position on
        # the thread's path. Written directly rather than through `chat.service` because
        # what this module needs is a citation with a real message behind it, not a turn.
        branch_root_id=identifier,
        sequence=0,
    )
    session.add(message)
    await session.flush()
    session.add(
        Generation(
            user_id=user.id,
            message_id=message.id,
            status=GenerationStatus.COMPLETE,
            purpose=Purpose.CHAT,
            reasoning_effort="high",
        )
    )
    citation = MessageCitation(
        message_id=message.id,
        chunk_id=chunk_id,
        quote="Ribosomes translate messenger RNA",
        char_start=0,
        char_end=33,
        verified=True,
    )
    session.add(citation)
    await session.flush()
    return citation.id


async def _retrievable(session: AsyncSession) -> set[uuid.UUID]:
    found = await ranking.lexical_arm(
        session,
        query=QUERY,
        configuration="english",
        kinds=(DocumentKind.BOOK,),
        user_id=None,
        document_ids=None,
        limit=50,
    )
    return {candidate.chunk_id for candidate in found}


async def test_a_superseded_chunk_leaves_retrieval_but_stays_resolvable(
    session: AsyncSession,
) -> None:
    """The two halves of the guarantee, asserted separately because they differ.

    A change that filtered `superseded_at` in `corpus.chunk_texts` as well as in
    `eligible()` would break §10.12's verification for every existing citation while still
    passing an assertion that only checked retrieval.
    """
    document_id, chunk_id = await _document(session)
    assert chunk_id in await _retrievable(session)

    await lifecycle.supersede(session, document_id)

    assert chunk_id not in await _retrievable(session)
    resolved = await corpus.chunk_texts(session, [chunk_id])
    assert chunk_id in resolved
    assert resolved[chunk_id][0] == BODY


async def test_superseding_removes_the_vectors_that_could_find_the_chunk(
    session: AsyncSession,
) -> None:
    """A retained vector would leave the ANN index carrying an entry that can only ever be
    filtered back out — the stale entry `ingestion/batch.py` already refuses to leave."""
    document_id, chunk_id = await _document(session)
    chunk = await session.get(CorpusChunk, chunk_id)
    assert chunk is not None
    await corpus.add_embedding(session, chunk, model="test-model", embedding=[0.1] * 1024)
    await session.flush()

    before = await session.scalar(select(func.count()).select_from(CorpusChunkEmbedding))
    assert before == 1

    outcome = await lifecycle.supersede(session, document_id)

    assert outcome.embeddings == 1
    after = await session.scalar(select(func.count()).select_from(CorpusChunkEmbedding))
    assert after == 0
    assert await session.get(CorpusChunk, chunk_id) is not None


async def test_superseding_twice_does_not_restamp_the_first_retirement(
    session: AsyncSession,
) -> None:
    """Idempotent, and honest about when each retirement happened: a document ingested
    three times keeps three timestamps rather than having the newest run restamp them all.
    """
    document_id, chunk_id = await _document(session)
    first = datetime(2026, 1, 1, tzinfo=UTC)
    await lifecycle.supersede(session, document_id, now=first)

    again = await lifecycle.supersede(session, document_id, now=datetime(2026, 6, 1, tzinfo=UTC))

    assert again.chunks == 0
    chunk = await session.get(CorpusChunk, chunk_id)
    assert chunk is not None
    assert chunk.superseded_at == first


async def _lexeme_statistics(session: AsyncSession) -> tuple[list[int], int]:
    """`(per-lexeme counts, total chunks)` for the English configuration — the books
    `corpus._count_in` opens and `retire_chunk_lexemes` closes."""
    counts = sorted(
        (
            await session.execute(
                select(CorpusLexemeFrequency.chunk_count).where(
                    CorpusLexemeFrequency.config_name == "english"
                )
            )
        ).scalars()
    )
    total = await session.scalar(
        select(CorpusLexemeTotal.chunk_count).where(CorpusLexemeTotal.config_name == "english")
    )
    return counts, total or 0


async def test_superseding_closes_the_lexeme_statistics_it_opened_at_write(
    session: AsyncSession,
) -> None:
    """Retired words must not weigh down the words that replace them: the statistics
    `match_strength` weighs against track the *current* corpus. The two chunks share a
    word and retire together — its count must fall by two, which is the case one `UPDATE`
    matching each row once would get wrong silently."""
    document_id, _ = await _document(session, body="quantum entanglement")
    document = await session.get(CorpusDocument, document_id)
    assert document is not None
    await corpus.add_chunk(
        session,
        document,
        body="quantum mechanics",
        order_index=1,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    before = await _lexeme_statistics(session)

    await lifecycle.supersede(session, document_id)
    after = await _lexeme_statistics(session)

    assert before == ([1, 1, 2], 2), "the shared word counted for both chunks"
    assert after == ([], 0), "and every departure is counted out exactly once"


async def test_purging_counts_out_the_current_chunks_and_only_those(
    session: AsyncSession,
) -> None:
    """A purge meets chunks already counted out at supersession and chunks still current,
    and only the second kind may be counted out now. A third chunk elsewhere shares the
    word, so counting the retired one out again would take a live count to zero and the
    check constraint would say so."""
    document_id, _ = await _document(session, body="quantum entanglement")
    await lifecycle.supersede(session, document_id)
    document = await session.get(CorpusDocument, document_id)
    assert document is not None
    await corpus.add_chunk(
        session,
        document,
        body="quantum entanglement",
        order_index=1,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    await _document(session, body="quantum entanglement")
    before = await _lexeme_statistics(session)

    removed = await lifecycle.purge(session, document_id)
    after = await _lexeme_statistics(session)

    assert removed == 2
    assert before == ([2, 2], 2), "the replacement and the other document share both words"
    assert after == ([1, 1], 1), "only the current chunk was counted out; the other stays"


async def test_retiring_a_students_document_counts_nothing_out(session: AsyncSession) -> None:
    """§32.97's other half: a document with an owner was never counted in, so neither its
    supersession nor its purge may count anything out — a shared book carrying the same words
    keeps its counts whole, and the check constraint would refuse a fall below them."""
    owner = User(email=f"owner-{uuid.uuid4().hex[:8]}@example.test")
    session.add(owner)
    await session.flush()
    await _document(session, body="quantum entanglement")
    superseded, _ = await _document(session, body="quantum entanglement", owner=owner.id)
    purged, _ = await _document(session, body="quantum entanglement", owner=owner.id)
    before = await _lexeme_statistics(session)

    await lifecycle.supersede(session, superseded)
    await lifecycle.purge(session, purged)
    after = await _lexeme_statistics(session)

    assert before == ([1, 1], 1), "only the shared book was counted in"
    assert after == before, "and a student's documents counted nothing out"


async def test_superseding_reports_how_many_retired_chunks_are_still_cited(
    session: AsyncSession,
) -> None:
    """The count §25.3 watches: a source that supersedes cited chunks on every run is
    churning under students' answers."""
    document_id, chunk_id = await _document(session)
    await _cite(session, chunk_id)

    outcome = await lifecycle.supersede(session, document_id)

    assert outcome.chunks == 1
    assert outcome.cited == 1


async def test_purging_removes_the_chunks_and_the_citations_together(
    session: AsyncSession,
) -> None:
    """A student removing their own content is a different intent from a source changing.

    The citation goes with the chunk because the foreign key means it cannot be left
    dangling, and because the honest consequence of a removed source is a footnote that
    stops rendering rather than one that resolves to nothing.
    """
    owner = User(email=f"owner-{uuid.uuid4().hex[:8]}@example.test")
    session.add(owner)
    await session.flush()
    document_id, chunk_id = await _document(session, owner=owner.id)
    await _cite(session, chunk_id)

    removed = await lifecycle.purge(session, document_id)

    assert removed == 1
    assert await session.get(CorpusChunk, chunk_id) is None
    remaining = await session.scalar(select(func.count()).select_from(MessageCitation))
    assert remaining == 0


async def test_purging_takes_the_page_vectors_so_the_document_can_be_removed(
    session: AsyncSession,
) -> None:
    """A document's page vectors go with its chunks, or the document itself cannot.

    `corpus_page_embeddings` references `corpus_documents` with no `ondelete`, and removing
    the document is exactly the next thing the Library path does (`workspace/library.py`).
    A purge that left the page vectors behind would raise a foreign-key violation on the
    student's own deletion (§33.1 item 5).
    """
    owner = User(email=f"owner-{uuid.uuid4().hex[:8]}@example.test")
    session.add(owner)
    await session.flush()
    document_id, _ = await _document(session, owner=owner.id)

    document = await session.get(CorpusDocument, document_id)
    assert document is not None
    await corpus.add_page_embedding(
        session,
        document,
        page=1,
        model=VISUAL_MODEL,
        role=PageEmbeddingRole.VISUAL_TEXT,
        embedding=[0.0] * VISUAL_EMBEDDING_DIMENSIONS,
    )
    assert await session.scalar(select(func.count()).select_from(CorpusPageEmbedding)) == 1

    await lifecycle.purge(session, document_id)

    assert await session.scalar(select(func.count()).select_from(CorpusPageEmbedding)) == 0
    # The removal the foreign key would have refused while a page vector pointed at it.
    await session.execute(delete(CorpusDocument).where(CorpusDocument.id == document_id))
    await session.flush()


async def test_the_sweep_keeps_a_cited_chunk_however_old_it_is(session: AsyncSession) -> None:
    """Retention is a consequence of the citation guarantee, never an exception to it."""
    document_id, chunk_id = await _document(session)
    await _cite(session, chunk_id)
    await lifecycle.supersede(session, document_id, now=datetime(2020, 1, 1, tzinfo=UTC))

    removed = await lifecycle.sweep(session, older_than_days=30)

    assert removed == 0
    assert await session.get(CorpusChunk, chunk_id) is not None


async def test_the_sweep_keeps_what_a_document_cites_and_what_a_passage_was_saved_from(
    session: AsyncSession,
) -> None:
    """An answer is not the only thing that names a chunk: a Writer document's citation opens its
    source by it, and a saved passage reads its page from it."""
    student = User(email=f"keeps-{uuid.uuid4().hex[:8]}@example.test")
    session.add(student)
    await session.flush()
    sources = [await _document(session) for _ in range(3)]
    (_, quoted), (_, saved), (_, unnamed) = sources
    citation = {"chunk_id": str(quoted), "quote": BODY}
    await writer.create_document(
        session,
        student.id,
        kind=EditorKind.DOC,
        title="Notes",
        content={
            "blocks": [
                {"type": "paragraph", "runs": [{"text": "Elongation.", "citation": citation}]}
            ]
        },
        diagram_max_characters=1_000,
        max_content_bytes=100_000,
    )
    session.add(
        LibraryItem(
            user_id=student.id,
            kind=LibraryItemKind.PINNED_PASSAGE,
            title="A cell biology textbook",
            source_chunk_id=saved,
        )
    )
    await session.flush()
    for document_id, _ in sources:
        await lifecycle.supersede(session, document_id, now=datetime(2020, 1, 1, tzinfo=UTC))

    assert await lifecycle.sweep(session, older_than_days=30) == 1

    assert await session.get(CorpusChunk, quoted) is not None
    assert await session.get(CorpusChunk, saved) is not None
    assert await session.get(CorpusChunk, unnamed) is None


async def test_the_sweep_removes_an_uncited_chunk_past_the_horizon_only(
    session: AsyncSession,
) -> None:
    """The horizon is what stops a sweep deleting rows a still-streaming turn is about to
    cite — a citation is written after its turn finishes."""
    old_document, old_chunk = await _document(session)
    recent_document, recent_chunk = await _document(session)
    now = datetime(2026, 6, 1, tzinfo=UTC)
    await lifecycle.supersede(session, old_document, now=now - timedelta(days=90))
    await lifecycle.supersede(session, recent_document, now=now - timedelta(days=2))

    removed = await lifecycle.sweep(session, older_than_days=30, now=now)

    assert removed == 1
    assert await session.get(CorpusChunk, old_chunk) is None
    assert await session.get(CorpusChunk, recent_chunk) is not None


async def test_the_sweep_is_bounded_per_pass_and_convergent_across_them(
    session: AsyncSession,
) -> None:
    """One pass takes a predictable lock; what it does not finish stays due."""
    now = datetime(2026, 6, 1, tzinfo=UTC)
    for _ in range(3):
        document_id, _ = await _document(session)
        await lifecycle.supersede(session, document_id, now=now - timedelta(days=90))

    first = await lifecycle.sweep(session, older_than_days=30, now=now, limit=2)
    second = await lifecycle.sweep(session, older_than_days=30, now=now, limit=2)
    third = await lifecycle.sweep(session, older_than_days=30, now=now, limit=2)

    assert (first, second, third) == (2, 1, 0)
    assert await session.scalar(select(func.count()).select_from(CorpusChunk)) == 0


# ------------------------------------------- the page renders no row names (§4.3's page/) ---


@dataclass
class _PagePrefix:
    """An in-memory `page/` prefix, in the shape the sweep asks the bucket for it.

    Narrow on purpose: the sweep enumerates and deletes, and nothing here needs to store or
    read bytes. `tests/eulen/data/test_objects.py` holds the real client's listing and
    multi-object delete against the real bucket.
    """

    objects: dict[str, datetime] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)

    def keep(self, key: str, *, at: datetime) -> None:
        self.objects[key] = at

    def as_storage(self) -> ObjectStorage:
        return cast("ObjectStorage", self)

    async def list_objects(self, prefix: Any) -> AsyncIterator[StoredObject]:
        for key, written_at in sorted(self.objects.items()):
            if key.startswith(prefix.value):
                yield StoredObject(key=key, written_at=written_at)

    async def delete_many(self, keys: Sequence[str]) -> int:
        removed = 0
        for key in keys:
            if self.objects.pop(key, None) is not None:
                removed += 1
                self.deleted.append(key)
        return removed


def _page_key(digest: str) -> str:
    return content_addressed_key(StoragePrefix.PAGE_IMAGE, digest)


async def _named_render(database: Database, *, key: str, cleared: bool = True) -> uuid.UUID:
    """A document whose `corpus_page_images` row names `key` — a committed one, because the
    sweep reads through sessions of its own."""
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="A textbook",
            language="en",
            licence_cleared_at=datetime.now(UTC) if cleared else None,
        )
        session.add(
            CorpusPageImage(
                document_id=document.id, page=1, storage_key=key, width=1700, height=2200
            )
        )
        await session.flush()
        return document.id


async def test_unnamed_page_objects_keeps_a_render_another_row_still_names(
    session: AsyncSession,
) -> None:
    """The shared content address, which is the whole reason the question is asked in SQL.

    Two documents scanned from the same pages share one object. Removing one document's address
    must not hand back a key the other still draws its highlights over — and once no row names
    it, the key comes back for deletion.
    """
    shared = _page_key("a" * 64)
    first_id, _ = await _document(session)
    second_id, _ = await _document(session)
    for document_id in (first_id, second_id):
        session.add(
            CorpusPageImage(
                document_id=document_id, page=1, storage_key=shared, width=1700, height=2200
            )
        )
    await session.flush()

    assert await lifecycle.forget_pages(session, first_id) == ()
    assert await lifecycle.forget_pages(session, second_id) == (shared,)


async def test_unnamed_page_objects_returns_everything_nothing_names(
    session: AsyncSession,
) -> None:
    """The failed-extraction case: objects were stored, no row ever came to name them, and the
    only thing standing between them and a delete is this answer."""
    orphaned = [_page_key("b" * 64), _page_key("c" * 64)]

    assert await lifecycle.unnamed_page_objects(session, orphaned) == tuple(sorted(orphaned))


async def test_the_page_sweep_removes_only_what_is_unnamed_and_old_enough(
    database: Database,
) -> None:
    """Both conditions, and each of them load-bearing.

    A named render is kept however old it is — the address is what a citation's highlight is
    drawn from. An unnamed one younger than the horizon is kept too: a document's own ingestion
    runs for hours and its puts happen throughout, so age is what keeps the sweep from deleting
    an object that is about to be named.
    """
    now = datetime(2026, 6, 1, tzinfo=UTC)
    named = _page_key("d" * 64)
    leftover = _page_key("e" * 64)
    fresh = _page_key("f" * 64)
    await _named_render(database, key=named)

    storage = _PagePrefix()
    storage.keep(named, at=now - timedelta(days=400))
    storage.keep(leftover, at=now - timedelta(days=15))
    storage.keep(fresh, at=now - timedelta(minutes=5))

    removed = await lifecycle.sweep_orphaned_page_images(
        database, storage.as_storage(), older_than_days=14, now=now
    )

    assert removed == 1
    assert storage.deleted == [leftover]
    assert set(storage.objects) == {named, fresh}


async def test_a_page_stored_again_is_dated_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its date is all that keeps a page from the sweep until a row names it, so one an earlier
    upload left behind is written again. An attachment, which nothing ages, is not sent twice."""
    sent: list[str] = []
    client = SimpleNamespace(
        head_object=lambda **_: {}, put_object=lambda **call: sent.append(call["Key"])
    )
    monkeypatch.setattr("eulen.data.objects.boto3.client", lambda *_, **__: client)
    storage = ObjectStorage(
        load_settings(Environment.TEST).model_copy(
            update={
                "object_storage_endpoint": "https://storage.test",
                "object_storage_access_key_id": "id",
                "object_storage_secret_access_key": "secret",
                "object_storage_bucket": "bucket",
            }
        )
    )

    await storage.put(StoragePrefix.ATTACHMENT, b"slides", content_type="application/pdf")
    page = await storage.put(StoragePrefix.PAGE_IMAGE, b"page", content_type="image/png")

    assert sent == [page]


async def test_the_page_sweep_reaches_past_the_renders_in_use(database: Database) -> None:
    """The library's own renders outnumber any limit, so one that a row names is passed over and
    not counted: counted, every pass would stop at the same ones and never reach the rest."""
    now = datetime(2026, 6, 1, tzinfo=UTC)
    named = [_page_key(digit * 64) for digit in "123"]
    leftover = _page_key("f" * 64)
    storage = _PagePrefix()
    for key in named:
        await _named_render(database, key=key)
    for key in (*named, leftover):
        storage.keep(key, at=now - timedelta(days=90))

    removed = await lifecycle.sweep_orphaned_page_images(
        database, storage.as_storage(), older_than_days=14, limit=1, now=now
    )

    assert removed == 1
    assert set(storage.objects) == set(named)


async def test_the_page_sweep_is_bounded_per_pass_and_convergent_across_them(
    database: Database,
) -> None:
    """The same discipline the chunk sweep applies: one pass deletes a bounded number, and the
    caller repeats until it comes back empty — a first pass over a long-neglected bucket is not
    a request that deletes everything it holds."""
    now = datetime(2026, 6, 1, tzinfo=UTC)
    storage = _PagePrefix()
    for digest in ("1" * 64, "2" * 64, "3" * 64):
        storage.keep(_page_key(digest), at=now - timedelta(days=90))

    first = await lifecycle.sweep_orphaned_page_images(
        database, storage.as_storage(), older_than_days=14, limit=2, now=now
    )
    second = await lifecycle.sweep_orphaned_page_images(
        database, storage.as_storage(), older_than_days=14, limit=2, now=now
    )
    third = await lifecycle.sweep_orphaned_page_images(
        database, storage.as_storage(), older_than_days=14, limit=2, now=now
    )

    assert (first, second, third) == (2, 1, 0)
    assert storage.objects == {}
