"""§16.1's Library service: flat listing, bookmarking without copying, and pinning a
passage as a new, personal document.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.errors import ApiError
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.agent import study_groups
from eulen.agent.models import GroupRole, StudyGroupMember
from eulen.chat.models import Message, MessageCitation, MessageRole, Thread
from eulen.knowledge import corpus as corpus_service
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind
from eulen.workspace import library
from eulen.workspace.models import (
    LibraryItem,
    LibraryItemKind,
    ReferenceImportRecord,
    ReferenceManagerVendor,
)

pytestmark = pytest.mark.usefixtures("database")


async def _user(session: AsyncSession) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user


async def _book_document_with_chunk(session: AsyncSession) -> CorpusChunk:
    document = await corpus_service.add_document(
        session,
        kind=DocumentKind.BOOK,
        title="Introduction to Algorithms",
        language="en",
        licence_cleared_at=datetime.now(UTC),
    )
    return await corpus_service.add_chunk(
        session,
        document,
        body="Sorting algorithms compare and exchange elements.",
        order_index=0,
        # `page` and `bbox` travel together on a paginated chunk (§10.4, §32.38): a page
        # whose rectangle was lost addresses nothing and cannot satisfy §10.12's second
        # check, and the schema's own constraint says so.
        page=42,
        bbox={"top": 0.05, "left": 0.1, "width": 0.6, "height": 0.015},
        english_configuration="english",
        arabic_configuration="arabic",
    )


async def _thread_message_and_citation(
    session: AsyncSession, user_id: uuid.UUID, chunk: CorpusChunk
) -> MessageCitation:
    thread = Thread(id=uuid.uuid4(), user_id=user_id, title=None)
    session.add(thread)
    await session.flush()
    user_message_id = uuid.uuid4()
    user_message = Message(
        id=user_message_id,
        thread_id=thread.id,
        role=MessageRole.USER,
        content="Tell me about sorting.",
        parent_message_id=None,
        branch_root_id=user_message_id,
        sequence=0,
    )
    session.add(user_message)
    await session.flush()
    assistant_message = Message(
        id=uuid.uuid4(),
        thread_id=thread.id,
        role=MessageRole.ASSISTANT,
        content='"Sorting algorithms compare and exchange elements." [1, p. 42]',
        parent_message_id=user_message.id,
        branch_root_id=user_message_id,
        sequence=1,
    )
    session.add(assistant_message)
    await session.flush()
    citation = MessageCitation(
        id=uuid.uuid4(),
        message_id=assistant_message.id,
        chunk_id=chunk.id,
        quote="Sorting algorithms compare and exchange elements.",
        char_start=0,
        char_end=48,
        page=42,
        verified=True,
    )
    session.add(citation)
    await session.flush()
    return citation


async def test_bookmarking_an_unowned_document_points_at_it_without_copying(
    session: AsyncSession,
) -> None:
    user = await _user(session)
    chunk = await _book_document_with_chunk(session)

    item = (
        await library.create_bookmark(
            session, user.id, document_id=chunk.document_id, tags=("algorithms",)
        )
    ).item

    assert item.kind is LibraryItemKind.BOOKMARK
    assert item.bookmarked_document_id == chunk.document_id
    assert item.id != chunk.document_id


async def test_bookmarking_a_document_not_cleared_for_students_is_refused(
    session: AsyncSession,
) -> None:
    """Answered as an id that names nothing: a bookmark would show its title, and retrieval
    would never serve it."""
    user = await _user(session)
    document = await corpus_service.add_document(
        session,
        kind=DocumentKind.BOOK,
        title="Not yet cleared",
        language="en",
        licence_cleared_at=None,
    )

    with pytest.raises(ApiError):
        await library.create_bookmark(session, user.id, document_id=document.id)


async def test_bookmarking_another_students_upload_is_refused(session: AsyncSession) -> None:
    owner = await _user(session)
    other_student = await _user(session)
    document = await corpus_service.add_document(
        session,
        kind=DocumentKind.USER_UPLOAD,
        title="Private notes",
        language="en",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=owner.id,
    )

    with pytest.raises(library.NotBookmarkableError):
        await library.create_bookmark(session, other_student.id, document_id=document.id)


async def test_pinning_a_passage_creates_a_new_personal_document(session: AsyncSession) -> None:
    user = await _user(session)
    chunk = await _book_document_with_chunk(session)
    citation = await _thread_message_and_citation(session, user.id, chunk)

    item = (
        await library.pin_passage(
            session,
            user.id,
            message_citation_id=citation.id,
            english_configuration="english",
            arabic_configuration="arabic",
        )
    ).item

    assert item.kind is LibraryItemKind.PINNED_PASSAGE
    assert item.source_chunk_id == chunk.id
    assert item.id != chunk.document_id

    written_document = await session.get(CorpusDocument, item.id)
    assert written_document is not None
    assert written_document.kind is DocumentKind.USER_UPLOAD
    assert written_document.owner_user_id == user.id


async def test_pinning_someone_elses_citation_is_refused(session: AsyncSession) -> None:
    owner = await _user(session)
    other_student = await _user(session)
    chunk = await _book_document_with_chunk(session)
    citation = await _thread_message_and_citation(session, owner.id, chunk)

    with pytest.raises(library.CitationNotOwnedError):
        await library.pin_passage(
            session,
            other_student.id,
            message_citation_id=citation.id,
            english_configuration="english",
            arabic_configuration="arabic",
        )


async def test_list_items_filters_by_title_and_tag(session: AsyncSession) -> None:
    user = await _user(session)
    chunk = await _book_document_with_chunk(session)
    await library.create_bookmark(
        session, user.id, document_id=chunk.document_id, tags=("algorithms", "cs")
    )

    matched_by_title = await library.list_items(session, user.id, query="Algorithms")
    matched_by_tag = await library.list_items(session, user.id, tag="cs")
    unmatched = await library.list_items(session, user.id, tag="biology")

    assert len(matched_by_title.items) == 1
    assert len(matched_by_tag.items) == 1
    assert len(unmatched.items) == 0


async def test_removing_a_bookmark_leaves_the_shared_document_untouched(
    session: AsyncSession,
) -> None:
    """A bookmark owns nothing, so removing it takes the pointer out of the Library and
    touches nothing else — the shared, unowned document is not the student's to remove
    (§16.1)."""
    user = await _user(session)
    chunk = await _book_document_with_chunk(session)
    item = (await library.create_bookmark(session, user.id, document_id=chunk.document_id)).item

    await library.remove_item(session, user.id, item.id)

    document = await session.get(CorpusDocument, chunk.document_id)
    assert document is not None
    assert document.deleted_at is None  # the shared document stays live for everyone
    with pytest.raises(ApiError):
        await library.get_item(session, user.id, item.id)
    # The row is kept, which is what lets the same bookmark come back.
    kept = await session.get(LibraryItem, item.id)
    assert kept is not None
    assert kept.deleted_at is not None


async def test_removing_a_reference_import_keeps_its_record(session: AsyncSession) -> None:
    """Removal is reversible, so the record stays with the entry: the next sync restores that
    same row rather than importing a second copy of the entry (§16.1).

    Erasure is the act that drops the record — and with it the `raw_metadata` the student asked
    to be rid of and the duplicate that stopped the entry being imported again."""
    user = await _user(session)
    record = ReferenceImportRecord(
        id=uuid.uuid4(),
        user_id=user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        normalised_title="a study",
        year=2020,
        title="A Study",
        raw_metadata={"abstract": "the abstract"},
    )
    session.add(record)
    await session.flush()
    document_id = uuid.uuid4()
    document = await corpus_service.add_document(
        session,
        kind=DocumentKind.PAPER,
        title="A Study",
        language="",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=user.id,
        document_id=document_id,
    )
    await corpus_service.add_chunk(
        session,
        document,
        body="A Study\n(2020)",
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    item = LibraryItem(
        id=document_id,
        user_id=user.id,
        kind=LibraryItemKind.REFERENCE_IMPORT,
        title="A Study",
        source_record_id=record.id,
    )
    session.add(item)
    await session.flush()
    record_id = record.id

    await library.remove_item(session, user.id, item.id)

    kept = await session.get(ReferenceImportRecord, record_id)
    assert kept is not None
    assert kept.raw_metadata == {"abstract": "the abstract"}
    hidden_document = await session.get(CorpusDocument, document_id)
    hidden_item = await session.get(LibraryItem, item.id)
    assert hidden_document is not None and hidden_document.deleted_at is not None
    assert hidden_item is not None and hidden_item.deleted_at is not None


async def test_erasing_a_reference_import_drops_its_record(session: AsyncSession) -> None:
    """Erasure is the irreversible act, and it is the one that takes the record with it — so
    the entry can be imported freshly afterwards rather than counted a duplicate (§16.1)."""
    user = await _user(session)
    record = ReferenceImportRecord(
        id=uuid.uuid4(),
        user_id=user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        normalised_title="a study",
        year=2020,
        title="A Study",
        raw_metadata={"abstract": "the abstract"},
    )
    session.add(record)
    await session.flush()
    document_id = uuid.uuid4()
    document = await corpus_service.add_document(
        session,
        kind=DocumentKind.PAPER,
        title="A Study",
        language="",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=user.id,
        document_id=document_id,
    )
    await corpus_service.add_chunk(
        session,
        document,
        body="A Study\n(2020)",
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    item = LibraryItem(
        id=document_id,
        user_id=user.id,
        kind=LibraryItemKind.REFERENCE_IMPORT,
        title="A Study",
        source_record_id=record.id,
    )
    session.add(item)
    await session.flush()
    record_id = record.id

    orphaned = await library.erase_item(session, user.id, item.id)

    assert orphaned == ()
    assert await session.get(ReferenceImportRecord, record_id) is None
    assert await session.get(CorpusDocument, document_id) is None
    assert await session.get(LibraryItem, item.id) is None


# ---------------------------------------------------------------- shared threads ---


async def _group_reading(session: AsyncSession, owner: User, member: User) -> uuid.UUID:
    """A group `owner` created and `member` joined on a plan that admits them (§16.5)."""
    session.add(Subscription(user_id=member.id, tier=Tier.PLUS, status=SubscriptionStatus.ACTIVE))
    group = await study_groups.create_group(
        session,
        owner=owner,
        subscription=Subscription(
            user_id=owner.id, tier=Tier.MAX, status=SubscriptionStatus.ACTIVE
        ),
        name="Algorithms",
        max_owned=10,
    )
    session.add(StudyGroupMember(group_id=group.id, user_id=member.id, role=GroupRole.READER))
    await session.flush()
    return group.id


async def _share(session: AsyncSession, citation: MessageCitation, group_id: uuid.UUID) -> None:
    """Share the thread `citation` was made in through the group."""
    message = await session.get(Message, citation.message_id)
    assert message is not None
    thread = await session.get(Thread, message.thread_id)
    assert thread is not None
    thread.shared_thread_id = group_id
    await session.flush()


async def test_a_member_pins_a_source_cited_in_a_thread_shared_with_them(
    session: AsyncSession,
) -> None:
    """§16.5.1: whoever can read an answer has the same use for its sources as the student
    who asked."""
    owner = await _user(session)
    member = await _user(session)
    group_id = await _group_reading(session, owner, member)
    chunk = await _book_document_with_chunk(session)
    citation = await _thread_message_and_citation(session, owner.id, chunk)
    await _share(session, citation, group_id)

    item = (
        await library.pin_passage(
            session,
            member.id,
            message_citation_id=citation.id,
            english_configuration="english",
            arabic_configuration="arabic",
        )
    ).item

    assert item.user_id == member.id


async def test_a_member_cannot_pin_a_passage_from_another_students_own_upload(
    session: AsyncSession,
) -> None:
    """The group saw the quoted span; pinning would copy the whole passage out of a document
    its owner never showed them."""
    owner = await _user(session)
    member = await _user(session)
    group_id = await _group_reading(session, owner, member)
    document = await corpus_service.add_document(
        session,
        kind=DocumentKind.USER_UPLOAD,
        title="The owner's private notes",
        language="en",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=owner.id,
    )
    chunk = await corpus_service.add_chunk(
        session,
        document,
        body="Sorting algorithms compare and exchange elements.",
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    citation = await _thread_message_and_citation(session, owner.id, chunk)
    await _share(session, citation, group_id)

    with pytest.raises(library.CitationNotOwnedError):
        await library.pin_passage(
            session,
            member.id,
            message_citation_id=citation.id,
            english_configuration="english",
            arabic_configuration="arabic",
        )
    pinned_by_owner = (
        await library.pin_passage(
            session,
            owner.id,
            message_citation_id=citation.id,
            english_configuration="english",
            arabic_configuration="arabic",
        )
    ).item
    assert pinned_by_owner.user_id == owner.id
