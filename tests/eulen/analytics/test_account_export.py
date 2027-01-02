"""§25.4's platform-side account export, and the five controls that make it safe (§32.69).

Each control is a test rather than a paragraph:

| Control | Held by |
|---|---|
| Access | `test_the_export_surface_is_refused_without_the_operator_signature` |
| Audit written **before** the run | `test_the_audit_row_exists_before_anything_runs` |
| Artifact retention | `test_the_archive_lands_under_its_own_short_lived_prefix` |
| Credential exclusion | `test_credential_shaped_columns_are_redacted` |
| Soft-deleted accounts flagged | `test_a_soft_deleted_account_is_exported_and_flagged` |

**The archive's contents are asserted against §25.4's own list**, because the capability
exists to answer "what did this turn actually see" and a table quietly missing from the
extract is a question that can no longer be answered.
"""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.institutions import (
    Institution,
    InstitutionEvent,
    InstitutionEventKind,
    InstitutionExport,
    InstitutionStatus,
)
from eulen.accounts.models import User
from eulen.accounts.subscriptions import BillingInterval, Tier
from eulen.agent.models import (
    GroupRole,
    StudyGroup,
    StudyGroupEvent,
    StudyGroupEventKind,
    StudyGroupInvite,
    StudyGroupMember,
)
from eulen.analytics import account_export
from eulen.analytics.models import AccountExportStatus
from eulen.chat.models import (
    AnswerFeedback,
    AnswerRating,
    Generation,
    GenerationStatus,
    Message,
    MessageRole,
    Thread,
    TurnRequest,
    TurnRequestKind,
    TurnRequestMode,
    TurnRequestStatus,
)
from eulen.data.base import Base
from eulen.data.objects import RETENTION, ObjectStorage, StoragePrefix
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind
from eulen.memory.models import (
    EMBEDDING_DIMENSIONS,
    MemoryCategory,
    MemoryStatus,
    UserMemory,
)
from eulen.observability.redaction import REDACTED
from eulen.retention import announcements
from eulen.services.models import Notification, NotificationCategory
from eulen.worker import ACCOUNT_ROWS
from eulen.workspace.models import (
    Card,
    CardAttempt,
    CardKind,
    CardSchedule,
    CardScheduleState,
    CardSet,
    CardSetAttempt,
    CardSetCreator,
    CardSetKind,
    Document,
    DocumentEditRequest,
    EditorKind,
    EditRequestStatus,
    PageRead,
    ReadingPosition,
    ReferenceImportRecord,
    ReferenceManagerConnection,
    ReferenceManagerVendor,
)

EXPECTED_TABLES = {
    # The account itself: who it is, how it signs in, and what it is on.
    "users",
    "user_identities",
    # §5.8: what operators did to it.
    "account_actions",
    # §5.7: what it agreed to, and when.
    "consents",
    # §16.6: the pictures it holds, and in the manifest each stored size of them, and what
    # operators did to them.
    "profile_pictures",
    "picture_moderations",
    # Its Eulen Kit keys, without what would use one, and what they asked for.
    "kit_keys",
    "kit_requests",
    # The exam dates it saved.
    "exams",
    "subscriptions",
    "entitlement_snapshots",
    # §19.7: the plans staff gave it free, and each renewal staff had stopped.
    "plan_grants",
    "plan_renewal_stops",
    "institution_seats",
    # §19.6: the student lists it downloaded as an institution's admin, and the designations
    # that made it one or ended that.
    "institution_exports",
    "institution_events",
    "credit_buckets",
    "web_search_quota",
    "overage_balances",
    "overage_purchases",
    "seat_fallback_consents",
    "seat_fallback_charges",
    # What it said, and what the assistant said back.
    "threads",
    "messages",
    "turn_requests",
    "generations",
    "work_records",
    "message_citations",
    "answer_feedback",
    "retrieval_events",
    "attachments",
    "message_attachments",
    # What it knows about itself, and what it put in the Library.
    "user_memories",
    "library_items",
    "reading_positions",
    "page_reads",
    "corpus_documents",
    "corpus_chunks",
    "corpus_document_references",
    "reference_import_records",
    "reference_manager_connections",
    "reference_file_imports",
    # What it wrote.
    "documents",
    "document_revisions",
    "document_citations",
    "document_edit_requests",
    "document_feedback",
    "card_sets",
    "cards",
    "card_set_attempts",
    "card_attempts",
    "card_schedules",
    "exports",
    # What it set running, and what those ran.
    "scheduled_tasks",
    "task_runs",
    "deep_research_runs",
    "deep_research_trail_items",
    "council_sessions",
    "council_takes",
    "council_trail_items",
    # What it was charged, and what it was told.
    "credit_ledger",
    "ledger_lines",
    "notifications",
    "notification_preferences",
    "announcement_dismissals",
    "account_notice_deliveries",
    "daily_activity",
    "recaps",
    # What it did with other people.
    "study_groups",
    "study_group_members",
    "study_group_invites",
    "study_group_reports",
    "study_group_card_sets",
    "study_group_events",
    # Who assembled this record.
    "account_exports",
}
"""§25.4's list **plus every table the phases after it added**, restated as the assertion it is.

"`users` minus credentials, `threads`, `messages` including soft-deleted rows, `turn_requests`
(every submission, including those withdrawn or refused), `generations`, `message_citations`,
`user_memories` including superseded rows, `library_items`, `documents` with revisions,
`scheduled_tasks` and runs, `credit_ledger` with its `ledger_lines`, `notifications`, and the
account's part in its study groups" — the sentence that capability was specified with, when the
schema had twenty tables and now has sixty-six.

§25.4's opening line is what governs: "a **full** per-account dataset". A capability that is only
worth its access controls because it is complete cannot be complete over the schema as it was on
the day it was described, so the tables a later phase added are here — cards, their reviews, the
assistant's edit requests, imported references, the Library's own documents and passages,
retrieval events, identities, plans and seats, activity and recaps, the agentic surfaces, and the
export audit itself.
"""


async def seed(session: AsyncSession) -> uuid.UUID:
    """One account with a turn, a deleted message, a superseded memory and a notification."""
    user = User(email="student@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(user)
    await session.flush()

    thread = Thread(user_id=user.id, title="Thermodynamics week 3")
    session.add(thread)
    await session.flush()

    asked = Message(
        thread_id=thread.id,
        role=MessageRole.USER,
        content="What is enthalpy?",
        branch_root_id=uuid.uuid4(),
        sequence=1,
    )
    session.add(asked)
    await session.flush()
    answered = Message(
        thread_id=thread.id,
        parent_message_id=asked.id,
        role=MessageRole.ASSISTANT,
        content="Enthalpy is...",
        branch_root_id=asked.branch_root_id,
        sequence=2,
        # §25.4 includes soft-deleted rows: the record is what happened, not what is shown.
        deleted_at=datetime.now(UTC),
    )
    session.add(answered)
    await session.flush()

    session.add(
        Generation(
            user_id=user.id,
            message_id=answered.id,
            status=GenerationStatus.COMPLETE,
            purpose="chat",
            reasoning_effort="high",
            usage_input_tokens=800,
            usage_output_tokens=700,
            idempotency_key="turn-key-that-looks-like-a-credential",
        )
    )
    session.add(
        UserMemory(
            user_id=user.id,
            content="Studies mechanical engineering",
            category=MemoryCategory.PROFILE_FACT,
            # §25.4 includes superseded rows too.
            status=MemoryStatus.SUPERSEDED,
            embedding=[0.1] * EMBEDDING_DIMENSIONS,
        )
    )
    session.add(
        Notification(
            user_id=user.id,
            category=NotificationCategory.STREAK_MILESTONE,
            payload={"days": 7},
        )
    )
    await session.commit()
    return user.id


def entries(archive: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(archive)) as opened:
        return {name: opened.read(name) for name in opened.namelist()}


def rows(payload: bytes) -> list[dict[str, object]]:
    return [json.loads(line) for line in payload.decode("utf-8").splitlines() if line.strip()]


# ------------------------------------------------------------ what the archive holds ---


async def test_the_archive_holds_every_table_section_25_4_names(session: AsyncSession) -> None:
    """A table quietly missing is a question the capability can no longer answer."""
    user_id = await seed(session)

    archive = await account_export.assemble(session, user_id, ACCOUNT_ROWS)
    files = entries(archive.as_zip())

    assert account_export.MANIFEST_NAME in files
    extracted = {name.removesuffix(".jsonl") for name in files if name.endswith(".jsonl")}
    assert extracted == EXPECTED_TABLES


async def test_the_student_lists_an_admin_downloaded_are_their_own_record(
    session: AsyncSession,
) -> None:
    """§19.6: an export of an institution's student list is the admin's act, so its audit row is
    in the admin's archive — and another admin's export of the same institution is not."""
    user_id = await seed(session)
    other = User(email="registrar@example.edu.jo", email_verified_at=datetime.now(UTC))
    institution = Institution(
        name="University",
        tier=Tier.PLUS,
        billing_interval=BillingInterval.YEAR,
        seat_count=1,
        discount=Decimal(0),
        status=InstitutionStatus.ACTIVE,
    )
    session.add_all([other, institution])
    await session.flush()
    at = datetime.now(UTC)
    session.add_all(
        [
            InstitutionExport(
                institution_id=institution.id, admin_user_id=user_id, row_count=3, at=at
            ),
            InstitutionExport(
                institution_id=institution.id, admin_user_id=other.id, row_count=4, at=at
            ),
        ]
    )
    await session.flush()

    files = entries((await account_export.assemble(session, user_id, ACCOUNT_ROWS)).as_zip())

    exported = rows(files["institution_exports.jsonl"])
    assert [(row["admin_user_id"], row["row_count"]) for row in exported] == [(str(user_id), 3)]


async def test_the_designations_naming_the_account_are_its_record_and_nothing_else_is(
    session: AsyncSession,
) -> None:
    """§19.6: a designation grants an account sight of every seat holder's address and usage, so
    the provisioning that made the subject the first admin and the designation that took it away
    are in its archive — while the institution's other history, and a designation between two other
    accounts, are not."""
    user_id = await seed(session)
    other = User(email="registrar@example.edu.jo", email_verified_at=datetime.now(UTC))
    stranger = User(email="dean@example.edu.jo", email_verified_at=datetime.now(UTC))
    institution = Institution(
        name="University",
        tier=Tier.PLUS,
        billing_interval=BillingInterval.YEAR,
        seat_count=1,
        discount=Decimal(0),
        status=InstitutionStatus.ACTIVE,
    )
    session.add_all([other, stranger, institution])
    await session.flush()
    start = datetime.now(UTC)

    def event(
        kind: InstitutionEventKind,
        minutes: int,
        admin: uuid.UUID | None = None,
        previous: uuid.UUID | None = None,
    ) -> InstitutionEvent:
        return InstitutionEvent(
            institution_id=institution.id,
            kind=kind,
            from_status=InstitutionStatus.ACTIVE,
            to_status=InstitutionStatus.ACTIVE,
            actor="ops@aimware.test",
            evidence="Order form",
            admin_user_id=admin,
            previous_admin_user_id=previous,
            at=start + timedelta(minutes=minutes),
        )

    session.add_all(
        [
            event(InstitutionEventKind.PROVISIONED, 0, admin=user_id),
            event(InstitutionEventKind.ADMIN_DESIGNATED, 2, admin=other.id, previous=user_id),
            event(InstitutionEventKind.ADMIN_DESIGNATED, 3, admin=stranger.id, previous=other.id),
            event(InstitutionEventKind.RENEWED, 4),
        ]
    )
    await session.flush()

    files = entries((await account_export.assemble(session, user_id, ACCOUNT_ROWS)).as_zip())

    exported = rows(files["institution_events.jsonl"])
    assert [
        (row["kind"], row["admin_user_id"], row["previous_admin_user_id"]) for row in exported
    ] == [
        ("provisioned", str(user_id), None),
        ("admin_designated", str(other.id), str(user_id)),
    ]
    # The founders' decision of 2026-12-13: what concerns the student, and none of the operator's
    # own record — who acted, on what evidence, and the processor's identifiers.
    for row in exported:
        assert set(row) == {
            "id",
            "institution_id",
            "kind",
            "from_status",
            "to_status",
            "paid_through",
            "admin_user_id",
            "previous_admin_user_id",
            "at",
            "created_at",
        }
        assert "actor" not in row
        assert "evidence" not in row


async def test_soft_deleted_messages_and_superseded_memories_are_included(
    session: AsyncSession,
) -> None:
    """§25.4 names both explicitly, and both are the interesting half of an investigation.

    A quality complaint about "what Eulen said before I deleted it" is unanswerable from an
    archive that honoured the soft delete.
    """
    user_id = await seed(session)

    files = entries((await account_export.assemble(session, user_id, ACCOUNT_ROWS)).as_zip())

    assert any(row["deleted_at"] is not None for row in rows(files["messages.jsonl"]))
    assert any(row["status"] == "superseded" for row in rows(files["user_memories.jsonl"]))


async def test_messages_written_in_another_students_shared_thread_are_the_subjects(
    session: AsyncSession,
) -> None:
    """§16.5: a student's turns in a thread someone else shared with them are part of their
    record — their `generations` point at those messages — while the other participants'
    words in that thread are not."""
    subject_id = await seed(session)
    creator = User(email="creator@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(creator)
    await session.flush()
    theirs = Thread(user_id=creator.id, shared_thread_id=uuid.uuid4())
    session.add(theirs)
    await session.flush()
    opener = Message(
        thread_id=theirs.id,
        role=MessageRole.USER,
        author_user_id=creator.id,
        content="The creator's own question",
        branch_root_id=uuid.uuid4(),
        sequence=0,
    )
    session.add(opener)
    await session.flush()
    session.add(
        Message(
            thread_id=theirs.id,
            parent_message_id=opener.id,
            role=MessageRole.USER,
            author_user_id=subject_id,
            content="The subject's turn in a shared thread",
            branch_root_id=opener.branch_root_id,
            sequence=1,
        )
    )
    await session.commit()

    files = entries((await account_export.assemble(session, subject_id, ACCOUNT_ROWS)).as_zip())
    exported = {row["content"] for row in rows(files["messages.jsonl"])}

    assert "The subject's turn in a shared thread" in exported
    assert "The creator's own question" not in exported
    assert "What is enthalpy?" in exported, "their own threads are still whole"


async def test_another_members_words_in_the_subjects_shared_thread_are_not(
    session: AsyncSession,
) -> None:
    """The other direction, and the one that leaked.

    Once a thread is shared (§16.5) the subject's own thread holds other members' turns and
    the answers produced for them. Those are theirs — `Message.author_user_id` records the
    participant whose action wrote the row, and the archive of the thread's owner is not
    the archive of everyone in it. `thread_id in subject_threads` on its own put another
    student's `content`, `reasoning_content` and `deleted_at` in this account's record.
    """
    subject_id = await seed(session)
    member = User(email="member@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(member)
    await session.flush()

    shared = Thread(user_id=subject_id, title="Shared", shared_thread_id=uuid.uuid4())
    session.add(shared)
    await session.flush()
    session.add_all(
        [
            Message(
                thread_id=shared.id,
                role=MessageRole.USER,
                author_user_id=subject_id,
                content="The subject's own words",
                branch_root_id=uuid.uuid4(),
                sequence=1,
            ),
            Message(
                thread_id=shared.id,
                role=MessageRole.USER,
                author_user_id=member.id,
                content="Another member's private words",
                branch_root_id=uuid.uuid4(),
                sequence=2,
            ),
            Message(
                thread_id=shared.id,
                role=MessageRole.ASSISTANT,
                author_user_id=member.id,
                content="An answer produced for the member's turn",
                branch_root_id=uuid.uuid4(),
                sequence=3,
            ),
        ]
    )
    await session.commit()

    files = entries((await account_export.assemble(session, subject_id, ACCOUNT_ROWS)).as_zip())
    exported = {row["content"] for row in rows(files["messages.jsonl"])}

    assert "The subject's own words" in exported
    assert "Another member's private words" not in exported
    assert "An answer produced for the member's turn" not in exported


async def test_what_the_subject_queued_is_theirs_even_if_it_never_became_a_message(
    session: AsyncSession,
) -> None:
    """§7.9: a queued message was readable by everyone in its thread while it waited, so a
    withdrawn one is still part of what the student said. Another participant's is not the
    subject's."""
    subject_id = await seed(session)
    other = User(email="other@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(other)
    await session.flush()
    thread = Thread(user_id=other.id, shared_thread_id=uuid.uuid4())
    session.add(thread)
    await session.flush()
    for author, content in ((subject_id, "Withdrawn before its turn"), (other.id, "Not theirs")):
        session.add(
            TurnRequest(
                thread_id=thread.id,
                author_user_id=author,
                kind=TurnRequestKind.SEND,
                mode=TurnRequestMode.QUEUE,
                status=TurnRequestStatus.WITHDRAWN,
                content=content,
                refusal={"code": "withdrawn_by_author", "details": None},
            )
        )
    await session.commit()

    files = entries((await account_export.assemble(session, subject_id, ACCOUNT_ROWS)).as_zip())

    assert [row["content"] for row in rows(files["turn_requests.jsonl"])] == [
        "Withdrawn before its turn"
    ]


async def test_the_subjects_part_in_a_study_group_is_exported_and_nobody_elses(
    session: AsyncSession,
) -> None:
    """§16.5: an abuse investigation needs to know who was in a group, who invited and who
    removed them — and a departed member's row is gone, so the history is where that lives.
    Another member's membership is theirs, and an invite's token hash is never exported."""
    subject_id = await seed(session)
    other = User(email="other@example.edu.jo", email_verified_at=datetime.now(UTC))
    stranger = User(email="stranger@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add_all([other, stranger])
    await session.flush()
    kept = StudyGroup(owner_user_id=other.id, name="The other's group")
    left = StudyGroup(owner_user_id=other.id, name="One the subject left")
    unrelated = StudyGroup(owner_user_id=stranger.id, name="Nothing to do with them")
    session.add_all([kept, left, unrelated])
    await session.flush()
    session.add_all(
        [
            StudyGroupMember(group_id=kept.id, user_id=other.id, role=GroupRole.OWNER),
            StudyGroupMember(group_id=kept.id, user_id=subject_id, role=GroupRole.READER),
            StudyGroupInvite(
                group_id=kept.id,
                token_hash="a" * 64,
                role=GroupRole.READER,
                created_by=other.id,
                expires_at=datetime.now(UTC) + timedelta(days=1),
                redeemed_by=subject_id,
                redeemed_at=datetime.now(UTC),
            ),
            StudyGroupEvent(
                group_id=left.id,
                kind=StudyGroupEventKind.REMOVED,
                actor_user_id=other.id,
                subject_user_id=subject_id,
            ),
            StudyGroupEvent(
                group_id=unrelated.id, kind=StudyGroupEventKind.CREATED, actor_user_id=stranger.id
            ),
        ]
    )
    await session.commit()

    files = entries((await account_export.assemble(session, subject_id, ACCOUNT_ROWS)).as_zip())

    assert {row["name"] for row in rows(files["study_groups.jsonl"])} == {
        "The other's group",
        "One the subject left",
    }
    assert [row["user_id"] for row in rows(files["study_group_members.jsonl"])] == [str(subject_id)]
    [invite] = rows(files["study_group_invites.jsonl"])
    assert invite["token_hash"] == REDACTED
    assert [row["kind"] for row in rows(files["study_group_events.jsonl"])] == ["removed"]


async def test_the_manifest_references_object_keys_rather_than_inlining_objects(
    session: AsyncSession,
) -> None:
    """§25.4: "a manifest of object-storage keys rather than the objects themselves".

    The archive references a 200 MB lecture recording; it does not contain one.
    """
    user_id = await seed(session)

    archive = await account_export.assemble(session, user_id, ACCOUNT_ROWS)

    assert set(archive.manifest["object_storage_keys"]) == {
        "attachments",
        "library_uploads",
        "exports",
        "profile_pictures",
    }
    assert "tables" in archive.manifest


async def test_the_archive_is_deterministic_for_unchanged_data(session: AsyncSession) -> None:
    """Two exports of unchanged data produce identical bytes, manifest included.

    Which matters because §32.22 content-addresses what is stored: a nondeterministic
    archive would store a new object on every re-run of an investigation that changed
    nothing.

    The comparison is over **every** entry, and that is the assertion that has teeth: the
    manifest once carried `assembled_at`, so the archive differed on a re-run by the
    instant of the run rather than by anything about the account. A test that skipped the
    manifest, as this one did, could not see that. Nothing in the manifest is about the
    run; when it was assembled is on the audit row.
    """
    user_id = await seed(session)

    first = await account_export.assemble(session, user_id, ACCOUNT_ROWS)
    second = await account_export.assemble(session, user_id, ACCOUNT_ROWS)

    assert first.as_zip() == second.as_zip()


# --------------------------------------------------------------- credential exclusion ---


async def test_credential_shaped_columns_are_redacted(session: AsyncSession) -> None:
    """§25.4's fourth control, using §21.1's own predicate rather than a second list.

    Deliberately over-inclusive: `generations.idempotency_key` is not a secret, and it is
    redacted anyway — which costs a diagnostic field and cannot cost a credential.
    """
    user_id = await seed(session)

    files = entries((await account_export.assemble(session, user_id, ACCOUNT_ROWS)).as_zip())
    generation = rows(files["generations.jsonl"])[0]

    assert generation["idempotency_key"] == REDACTED
    # And content is *not* redacted: removing it would produce an archive that cannot
    # answer the question the capability exists for.
    assert rows(files["messages.jsonl"])[0]["content"] == "What is enthalpy?"


async def test_embeddings_are_replaced_by_the_fact_that_there_was_one(
    session: AsyncSession,
) -> None:
    """A vector is a regenerable index artifact, not a record of anything that happened."""
    user_id = await seed(session)

    files = entries((await account_export.assemble(session, user_id, ACCOUNT_ROWS)).as_zip())
    memory = rows(files["user_memories.jsonl"])[0]

    assert "embedding" not in memory
    assert memory["has_embedding"] is True


def test_every_omitted_column_is_a_column_of_a_carried_table() -> None:
    """An omission naming a column that does not exist omits nothing, and one on a table the
    archive does not carry decides nothing; both would read as a decision that was not made."""
    import eulen.main  # noqa: F401 — registers every mapped table, as the app does
    from eulen.data.base import Base

    carried = {name for name, _ in account_export.extracts(uuid.uuid4(), ACCOUNT_ROWS)}
    for table, columns in account_export.OMITTED_COLUMNS.items():
        assert table in carried
        assert columns <= set(Base.metadata.tables[table].columns.keys())


def test_the_archive_names_every_table_the_schema_has() -> None:
    """**The guard against the defect this whole file just had.**

    The archive's table list was hand-kept, so it silently omitted every table a later phase
    added — eight of them by the time anyone looked, including the cards, the reviews and the
    references this module's own docstring now names. Nothing failed; the archive was simply
    incomplete, and an investigation would have discovered that the hard way.

    So the two halves are required to partition the schema: every table is either carried by
    `extracts` or excluded by `OUT_OF_SCOPE` **with a reason written down**. A phase that adds a
    table now fails this test until somebody decides which it is — which is the same rule `row_of`
    applies to a table's columns, one level up, and it is checkable without a database.
    """
    import eulen.main  # noqa: F401 — registers every mapped table, as the app does
    from eulen.data.base import Base

    carried = {name for name, _ in account_export.extracts(uuid.uuid4(), ACCOUNT_ROWS)}
    decided = carried | set(account_export.OUT_OF_SCOPE)

    assert carried == set(EXPECTED_TABLES)
    assert set(Base.metadata.tables) - decided == set(), (
        "every table must be carried by `extracts` or named in `OUT_OF_SCOPE` with a reason"
    )
    assert carried & set(account_export.OUT_OF_SCOPE) == set(), (
        "a table cannot be both carried and excluded"
    )
    assert all(reason.strip() for reason in account_export.OUT_OF_SCOPE.values())


def test_every_contributed_table_is_the_contributing_blocks_own() -> None:
    """D6(a): `agent`, `workspace`, `billing` and `retention` hand in their own rows, so a block
    contributes only tables its own models map — never one it would have had to reach sideways
    for."""
    owner = {
        mapper.class_.__tablename__: mapper.class_.__module__.split(".")[1]
        for mapper in Base.registry.mappers
    }
    subject = uuid.uuid4()

    for block in ACCOUNT_ROWS:
        name = type(block).__module__.split(".")[1]
        assert {owner[table] for table in block.tables(subject)} == {name}, name


class _Rows:
    """A contribution of fixed tables, to drive the composition checks."""

    def __init__(self, tables: dict[str, Any]) -> None:
        self._tables = tables

    def tables(self, subject_user_id: uuid.UUID) -> dict[str, Any]:
        return self._tables

    def storage_keys(self, subject_user_id: uuid.UUID) -> dict[str, Any]:
        return {}


def test_a_table_no_block_contributes_is_refused_by_name() -> None:
    """Without `billing`'s contribution the archive would silently lack its three tables; the
    export refuses instead, naming the first one it could not place."""
    without_billing = tuple(
        rows for rows in ACCOUNT_ROWS if type(rows).__module__ != "eulen.billing.account_rows"
    )

    with pytest.raises(account_export.ContributionError, match="no block contributed"):
        account_export.extracts(uuid.uuid4(), without_billing)


def test_a_table_contributed_twice_is_refused() -> None:
    subject = uuid.uuid4()
    first = next(iter(ACCOUNT_ROWS[0].tables(subject).items()))

    with pytest.raises(account_export.ContributionError, match="two blocks"):
        account_export.extracts(subject, (*ACCOUNT_ROWS, _Rows(dict([first]))))


def test_a_contribution_the_archive_does_not_place_is_refused() -> None:
    """A block adding a table the export's list does not place would put rows in the archive no
    one reviewed; refused, so the list stays the decision `OUT_OF_SCOPE`'s rule makes it."""
    stray = _Rows({"an_unreviewed_table": select(User)})

    with pytest.raises(account_export.ContributionError, match="placed nowhere"):
        account_export.extracts(uuid.uuid4(), (*ACCOUNT_ROWS, stray))


async def test_a_connection_secret_never_reaches_the_archive(session: AsyncSession) -> None:
    """§25.4's fourth control, on the table that made it necessary to check: a reference-manager
    connection is the one row in a person's record that *is* a credential.

    The token is redacted by §21.1's predicate rather than by a list here, and the assertion is
    the one that matters — the secret's own bytes appear nowhere in the archive — rather than a
    column name being present with a placeholder in it.
    """
    user_id = await seed(session)
    secret = "mendeley-token-that-must-not-travel"
    session.add(
        ReferenceManagerConnection(
            user_id=user_id,
            vendor=ReferenceManagerVendor.MENDELEY,
            access_token=secret,
            refresh_token=f"{secret}-refresh",
            external_account_id="acct-4471",
        )
    )
    await session.commit()

    files = entries((await account_export.assemble(session, user_id, ACCOUNT_ROWS)).as_zip())
    [connection] = rows(files["reference_manager_connections.jsonl"])
    whole_archive = b"".join(files.values())

    assert connection["access_token"] == REDACTED
    assert connection["refresh_token"] == REDACTED
    # What is left is the part a complaint needs: which vendor, and whose account.
    assert connection["vendor"] == "mendeley"
    assert connection["external_account_id"] == "acct-4471"
    assert secret.encode() not in whole_archive


async def test_the_card_reference_and_writer_tables_are_the_subjects_own(
    session: AsyncSession,
) -> None:
    """Ownership, on the tables this line added (§16.2, §16.3).

    An archive is a bulk read of one person's record, so its leak is a leak of everything; each
    of these tables is reached through the subject rather than by a column it may not have, and
    a second account's rows — the same shapes, one id apart — must not appear.
    """
    subject_id = await seed(session)
    other = User(email="other@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(other)
    await session.flush()
    document = Document(
        user_id=subject_id, kind=EditorKind.DOC, title="Essay", content={"blocks": []}
    )
    session.add(document)
    await session.flush()

    for owner, marker in ((subject_id, "mine"), (other.id, "theirs")):
        card_set = CardSet(
            user_id=owner,
            title=f"{marker} set",
            kind=CardSetKind.FLASHCARDS,
            created_by=CardSetCreator.GENERATED,
        )
        session.add(card_set)
        await session.flush()
        card = Card(
            card_set_id=card_set.id,
            order_index=0,
            kind=CardKind.FLASHCARD,
            prompt=f"{marker} prompt",
            answer=f"{marker} answer",
        )
        session.add(card)
        await session.flush()
        attempt = CardSetAttempt(user_id=owner, card_set_id=card_set.id, score=1, total=1)
        session.add(attempt)
        await session.flush()
        session.add(CardAttempt(attempt_id=attempt.id, card_id=card.id, answer=None, correct=True))
        session.add(
            CardSchedule(
                card_id=card.id,
                user_id=owner,
                state=CardScheduleState.LEARNING,
                step=1,
                due_at=datetime.now(UTC),
                last_reviewed_at=datetime.now(UTC),
                reps=1,
                lapses=0 if owner == subject_id else 7,
            )
        )
        session.add(
            ReferenceImportRecord(
                user_id=owner,
                vendor=ReferenceManagerVendor.ZOTERO,
                normalised_title=f"{marker} reference",
                title=f"{marker} reference",
                authors=[f"{marker} author"],
            )
        )
    session.add(
        DocumentEditRequest(
            user_id=subject_id,
            document_id=document.id,
            instruction="says it in one sentence",
            status=EditRequestStatus.APPLIED,
        )
    )
    # `other`'s document, to prove the edit requests are not reached through documents.
    their_document = Document(
        user_id=other.id, kind=EditorKind.DOC, title="Theirs", content={"blocks": []}
    )
    session.add(their_document)
    await session.flush()
    session.add(
        DocumentEditRequest(
            user_id=other.id,
            document_id=their_document.id,
            instruction="theirs",
            status=EditRequestStatus.APPLIED,
        )
    )
    await session.commit()

    files = entries((await account_export.assemble(session, subject_id, ACCOUNT_ROWS)).as_zip())

    assert [row["title"] for row in rows(files["card_sets.jsonl"])] == ["mine set"]
    assert [row["prompt"] for row in rows(files["cards.jsonl"])] == ["mine prompt"]
    assert [row["score"] for row in rows(files["card_set_attempts.jsonl"])] == [1]
    assert [row["correct"] for row in rows(files["card_attempts.jsonl"])] == [True]
    assert [row["lapses"] for row in rows(files["card_schedules.jsonl"])] == [0]
    assert [row["normalised_title"] for row in rows(files["reference_import_records.jsonl"])] == [
        "mine reference"
    ]
    assert [row["instruction"] for row in rows(files["document_edit_requests.jsonl"])] == [
        "says it in one sentence"
    ]
    # And the authorship that the credential predicate used to swallow is legible again.
    assert [row["authors"] for row in rows(files["reference_import_records.jsonl"])] == [
        ["mine author"]
    ]


async def test_a_librarys_passages_are_exported_without_the_text_index(
    session: AsyncSession,
) -> None:
    """The Library's own material: the document a Library item points at, and the passages a turn
    could ground on.

    `corpus_chunks.search_vector` is a `tsvector` — the archive's one column that is not JSON at
    all — so it is carried as the fact that it exists, exactly as an embedding is. Without that
    the export would raise `TypeError` on the first account whose Library had been indexed, which
    is every account that has ever asked a grounded question.
    """
    subject_id = await seed(session)
    document = CorpusDocument(
        kind=DocumentKind.USER_UPLOAD,
        title="Lecture 4",
        language="en",
        owner_user_id=subject_id,
    )
    session.add(document)
    await session.flush()
    stored = CorpusChunk(
        document_id=document.id,
        text="Enthalpy is the heat content of a system.",
        token_count=9,
        order_index=0,
    )
    session.add(stored)
    await session.flush()
    # A real `tsvector`, not a null one: the column is written by whatever inserts a chunk rather
    # than generated, so a row inserted without one would leave the very value this test exists to
    # check absent, and the export would pass for the wrong reason.
    await session.execute(
        text(
            "UPDATE corpus_chunks SET search_vector = to_tsvector('english', :text) WHERE id = :id"
        ),
        {"text": stored.text, "id": stored.id},
    )
    # The row is in this session's identity map, and a later select hands back the instance it
    # already has rather than refreshing it — so without this the archive would be assembled from
    # the stale in-memory row, with a null `search_vector`, and the assertion below would pass for
    # the wrong reason.
    await session.refresh(stored, ["search_vector"])
    await session.commit()

    files = entries((await account_export.assemble(session, subject_id, ACCOUNT_ROWS)).as_zip())

    assert [row["title"] for row in rows(files["corpus_documents.jsonl"])] == ["Lecture 4"]
    [chunk] = rows(files["corpus_chunks.jsonl"])
    assert chunk["text"] == "Enthalpy is the heat content of a system."
    assert "search_vector" not in chunk
    assert chunk["has_search_vector"] is True


async def test_a_students_reading_positions_are_theirs_and_nobody_elses(
    session: AsyncSession,
) -> None:
    """The page the subject was last on in each of their files is their record (§16.1); another
    account's place in its own file is not, though the shape is the same one id apart."""
    subject_id = await seed(session)
    other = User(email="reader@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(other)
    await session.flush()
    for owner, page in ((subject_id, 12), (other.id, 40)):
        document = CorpusDocument(
            kind=DocumentKind.USER_UPLOAD, title="Lecture 5", language="en", owner_user_id=owner
        )
        session.add(document)
        await session.flush()
        session.add(
            ReadingPosition(
                user_id=owner, document_id=document.id, page=page, read_at=datetime.now(UTC)
            )
        )
        session.add(
            PageRead(user_id=owner, document_id=document.id, page=page, read_at=datetime.now(UTC))
        )
    await session.commit()

    files = entries((await account_export.assemble(session, subject_id, ACCOUNT_ROWS)).as_zip())

    [position] = rows(files["reading_positions.jsonl"])
    assert (position["page"], position["user_id"]) == (12, str(subject_id))
    [read] = rows(files["page_reads.jsonl"])
    assert (read["page"], read["user_id"]) == (12, str(subject_id))


async def test_a_students_ratings_of_answers_are_theirs_and_nobody_elses(
    session: AsyncSession,
) -> None:
    """How the subject rated an answer, with their reasons and note, is their record (§7.10);
    another reader's rating of the very same answer is not."""
    subject_id = await seed(session)
    other = User(email="classmate@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(other)
    await session.flush()
    answer_id = (
        await session.execute(
            select(Message.id).where(Message.role == MessageRole.ASSISTANT).limit(1)
        )
    ).scalar_one()
    session.add(
        AnswerFeedback(
            message_id=answer_id,
            user_id=subject_id,
            rating=AnswerRating.NOT_HELPFUL,
            reasons=["incorrect"],
            note="The second step is wrong.",
        )
    )
    session.add(AnswerFeedback(message_id=answer_id, user_id=other.id, rating=AnswerRating.HELPFUL))
    await session.commit()

    files = entries((await account_export.assemble(session, subject_id, ACCOUNT_ROWS)).as_zip())

    [rated] = rows(files["answer_feedback.jsonl"])
    assert (rated["user_id"], rated["rating"], rated["reasons"], rated["note"]) == (
        str(subject_id),
        "not_helpful",
        ["incorrect"],
        "The second step is wrong.",
    )


# ------------------------------------------------------------- audit before execution ---


async def test_the_audit_row_exists_before_anything_runs(session: AsyncSession) -> None:
    """§25.4's second control: "the audit row is written *before* the export runs, so an
    abandoned export still leaves a trace"."""
    user_id = await seed(session)

    row = await account_export.request(
        session, subject_user_id=user_id, requested_by="ops@aimware", reason="quality complaint"
    )

    assert row.status is AccountExportStatus.REQUESTED
    assert row.storage_key is None
    assert row.requested_by == "ops@aimware"
    assert row.reason == "quality complaint"


async def test_the_audit_trail_answers_who_exported_whom_and_why(session: AsyncSession) -> None:
    """The question somebody eventually asks, answerable without a log archive."""
    user_id = await seed(session)
    await account_export.request(
        session, subject_user_id=user_id, requested_by="ops@aimware", reason="abuse investigation"
    )
    await session.flush()

    listed = await account_export.listing(session, subject_user_id=user_id)

    assert [row.reason for row in listed] == ["abuse investigation"]


async def test_an_unknown_subject_is_an_error_rather_than_an_empty_archive(
    session: AsyncSession,
) -> None:
    """An empty archive would look like an account with no activity."""
    with pytest.raises(account_export.SubjectNotFoundError):
        await account_export.assemble(session, uuid.uuid4(), ACCOUNT_ROWS)


# ------------------------------------------------------- soft-deleted, and flagged ---


async def test_a_soft_deleted_account_is_exported_and_flagged(session: AsyncSession) -> None:
    """§25.4's fifth control, and both halves of it.

    "§4.6 retains their data, so an export that silently omitted them would misrepresent
    the record, while one that included them unmarked would misrepresent their status."
    """
    user_id = await seed(session)
    user = await session.get(User, user_id)
    assert user is not None
    user.deleted_at = datetime.now(UTC)
    await session.flush()

    archive = await account_export.assemble(session, user_id, ACCOUNT_ROWS)

    assert archive.subject_deleted is True
    assert archive.manifest["subject_deleted"] is True
    assert rows(entries(archive.as_zip())["users.jsonl"])[0]["deleted_at"] is not None


async def test_the_account_row_carries_the_students_preferences(session: AsyncSession) -> None:
    """The `users` row is built from the mapper's columns, so a stored preference is in the
    archive as the student set it — `sounds_enabled` (D4) and `reduce_motion` (D10) among
    them, beside `web_search_enabled` and whether that was their own choice (§32.160) — with no
    per-table field list to fall behind."""
    user_id = await seed(session)
    user = await session.get(User, user_id)
    assert user is not None
    user.sounds_enabled = False
    user.reduce_motion = True
    user.study_reminder_time = time(18, 30)
    await session.flush()

    archive = await account_export.assemble(session, user_id, ACCOUNT_ROWS)

    account = rows(entries(archive.as_zip())["users.jsonl"])[0]
    assert account["sounds_enabled"] is False
    assert account["reduce_motion"] is True
    assert account["web_search_enabled"] is False
    assert account["web_search_chosen"] is False
    assert account["study_reminder_time"] == "18:30:00"


# --------------------------------------------------------------- artifact retention ---


def test_the_archive_lands_under_its_own_short_lived_prefix() -> None:
    """§25.4: "its own storage prefix... deleted after 7 days, matching §4.3's `exp/`
    lifecycle".

    Its **own** prefix rather than `exp/`: one is an artifact a student may download
    through an ownership check, the other is a complete record of one person that no
    student token may reach.
    """
    # Through `__members__`, which keeps aliases: a member spelled with another's value is
    # not a second prefix but the first one under a second name.
    members = StoragePrefix.__members__
    assert members["ACCOUNT_EXPORT"] is not members["EXPORT"]
    retention = RETENTION[StoragePrefix.ACCOUNT_EXPORT]
    assert retention is not None
    assert retention.days == 7


def test_an_archive_is_offered_until_its_retention_runs_out() -> None:
    """The row outlives the object it names, so the row alone cannot say whether a link
    still leads anywhere (§4.3, §25.4).

    The bucket deletes the archive after seven days and keeps the audit row, which is the
    right way round — the trail is the durable part. What a surface has to decide is
    narrower: whether there is still an object to point at. Deciding it a margin ahead of
    the bucket's own rule keeps a link from being offered for an object about to vanish.
    """
    from eulen.analytics.models import AccountExport

    completed = datetime(2026, 10, 1, tzinfo=UTC)
    row = AccountExport(
        subject_user_id=uuid.uuid4(),
        requested_by="ops@aimware",
        reason="investigation",
        status=AccountExportStatus.READY,
        storage_key=StoragePrefix.ACCOUNT_EXPORT.value + "archive.zip",
        completed_at=completed,
        created_at=completed,
    )

    assert account_export.expiry_of(row) == (
        completed + timedelta(days=7) - account_export.EXPIRY_MARGIN
    )
    assert not account_export.is_expired(row, completed + timedelta(days=6))
    assert account_export.is_expired(row, completed + timedelta(days=7))

    # Before a run and after one that failed: nothing was stored, so nothing can expire,
    # and the surfaces answer from `storage_key` being null instead.
    row.storage_key = None
    assert not account_export.is_expired(row, completed + timedelta(days=30))


def test_the_audit_table_is_not_user_scoped() -> None:
    """`subject_user_id` means "this row is *about* that student", not "this is their data".

    Naming it `user_id` would put internal audit records inside every user-scoped read the
    product performs — the same reasoning `due_work.owner_user_id` records.
    """
    from eulen.analytics.models import AccountExport

    columns = {column.name for column in AccountExport.__table__.columns}

    assert "subject_user_id" in columns
    assert "user_id" not in columns


# --------------------------------------------------- the whole run, against a bucket ---


async def test_a_run_stores_the_archive_and_closes_the_audit_row(
    session: AsyncSession, storage: ObjectStorage
) -> None:
    """The complete path, against the real private bucket (§29.3).

    `run` is what turns the audit row §25.4 required *before* the work into a finished one:
    it assembles, stores under §4.3's own prefix, flags a soft-deleted subject, and records
    the key. Everything it wrote is readable back, because an archive that could not be
    read is not an export.
    """
    user_id = await seed(session)
    row = await account_export.request(
        session, subject_user_id=user_id, requested_by="ops@aimware", reason="investigation"
    )
    at = datetime.now(UTC)

    completed = await account_export.run(session, storage, row, at=at, rows=ACCOUNT_ROWS)

    assert completed.status is AccountExportStatus.READY
    assert completed.completed_at == at
    assert completed.storage_key is not None
    assert completed.storage_key.startswith(StoragePrefix.ACCOUNT_EXPORT.value)
    assert completed.subject_deleted is False

    stored = entries(await storage.get(completed.storage_key))
    assert account_export.MANIFEST_NAME in stored
    await storage.delete(completed.storage_key)


async def test_a_second_run_returns_the_finished_row_untouched(
    session: AsyncSession, storage: ObjectStorage
) -> None:
    """Idempotent in the way §24.3 requires: a retried job neither re-assembles a completed
    archive nor reopens a closed audit row."""
    user_id = await seed(session)
    row = await account_export.request(
        session, subject_user_id=user_id, requested_by="ops@aimware", reason="investigation"
    )
    first = await account_export.run(session, storage, row, at=datetime.now(UTC), rows=ACCOUNT_ROWS)
    key = first.storage_key
    completed_at = first.completed_at

    second = await account_export.run(
        session, storage, row, at=datetime.now(UTC) + timedelta(hours=1), rows=ACCOUNT_ROWS
    )

    assert second.storage_key == key
    assert second.completed_at == completed_at
    assert key is not None
    await storage.delete(key)


async def test_a_failure_closes_the_audit_row_with_its_reason(session: AsyncSession) -> None:
    """§24.3: a job that cannot complete writes a durable failure record.

    An audit row stuck at `running` forever is indistinguishable from an export still in
    flight.
    """
    row = await account_export.request(
        session, subject_user_id=uuid.uuid4(), requested_by="ops@aimware", reason="why"
    )
    at = datetime.now(UTC)

    failed = await account_export.fail(session, row, reason="subject_not_found", at=at)

    assert failed.status is AccountExportStatus.FAILED
    assert failed.error_reason == "subject_not_found"
    assert failed.completed_at == at


async def test_workspace_records_are_included_and_a_connections_tokens_are_redacted(
    session: AsyncSession,
) -> None:
    """§16's Library, Writer, cards and reference connections are part of the account's
    record, and a connection's OAuth tokens are scrubbed by §21.1's own predicate (§25.4)."""
    user_id = await seed(session)
    session.add(
        ReferenceManagerConnection(
            id=uuid.uuid4(),
            user_id=user_id,
            vendor=ReferenceManagerVendor.ZOTERO,
            access_token="z-access-secret",
            access_token_secret="z-token-secret",
            external_account_id="4242",
        )
    )
    card_set = CardSet(
        id=uuid.uuid4(),
        user_id=user_id,
        title="Cell biology",
        kind=CardSetKind.FLASHCARDS,
        created_by=CardSetCreator.USER,
    )
    session.add(card_set)
    await session.flush()
    session.add(
        Card(
            id=uuid.uuid4(),
            card_set_id=card_set.id,
            order_index=0,
            kind=CardKind.FLASHCARD,
            prompt="What is mitosis?",
            answer="Cell division.",
        )
    )
    await session.commit()

    files = entries((await account_export.assemble(session, user_id, ACCOUNT_ROWS)).as_zip())

    (connection,) = rows(files["reference_manager_connections.jsonl"])
    assert connection["external_account_id"] == "4242"
    assert connection["access_token"] == REDACTED
    assert connection["access_token_secret"] == REDACTED
    (card,) = rows(files["cards.jsonl"])
    assert card["prompt"] == "What is mitosis?"
    assert "library_uploads" in json.loads(files["manifest.json"])["object_storage_keys"]


async def test_the_announcements_the_subject_closed_are_exported_and_nobody_elses(
    session: AsyncSession,
) -> None:
    """D28: an account's dismissals are its record; another account's are not, and the notices
    themselves are platform content the archive names as out of scope."""
    subject = await seed(session)
    other = User(email="other@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(other)
    await session.flush()
    notice = await announcements.publish(
        session,
        title=announcements.Wording(
            en="Sources now open in place", ar="المصادر تفتح الآن في مكانها"
        ),
        body=None,
        operator="ops",
        evidence="release note",
    )
    await announcements.dismiss(session, subject, notice.id)
    await announcements.dismiss(session, other.id, notice.id)
    await session.commit()

    files = entries((await account_export.assemble(session, subject, ACCOUNT_ROWS)).as_zip())

    exported = rows(files["announcement_dismissals.jsonl"])
    assert [(row["user_id"], row["announcement_id"]) for row in exported] == [
        (str(subject), str(notice.id))
    ]
    assert "announcements.jsonl" not in files
    assert "announcements" in account_export.OUT_OF_SCOPE
