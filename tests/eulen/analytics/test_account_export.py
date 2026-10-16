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
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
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
from eulen.data.objects import RETENTION, ObjectStorage, StoragePrefix
from eulen.memory.models import (
    EMBEDDING_DIMENSIONS,
    MemoryCategory,
    MemoryStatus,
    UserMemory,
)
from eulen.observability.redaction import REDACTED
from eulen.retention.models import Notification, NotificationCategory
from eulen.workspace.models import (
    Card,
    CardKind,
    CardSet,
    CardSetCreator,
    CardSetKind,
    ReferenceManagerConnection,
    ReferenceManagerVendor,
)

EXPECTED_TABLES = {
    "users",
    "threads",
    "messages",
    "turn_requests",
    "generations",
    "message_citations",
    "user_memories",
    "library_items",
    "documents",
    "document_revisions",
    "document_citations",
    "reference_import_records",
    "reference_manager_connections",
    "card_sets",
    "cards",
    "scheduled_tasks",
    "task_runs",
    "deep_research_runs",
    "council_sessions",
    "council_takes",
    "skills",
    "skill_publications",
    "credit_ledger",
    "ledger_lines",
    "notifications",
    "study_groups",
    "study_group_members",
    "study_group_invites",
    "study_group_reports",
    "study_group_events",
}
"""§25.4's own list plus §16's Workspace records, restated as the assertion it is.

"`users` minus credentials, `threads`, `messages` including soft-deleted rows,
`turn_requests` (every submission, including those withdrawn or refused), `generations`,
`message_citations`, `user_memories` including superseded rows,
`library_items`, `documents` with revisions and their `document_citations`, the imported
`reference_import_records` and the `reference_manager_connections` behind them,
`card_sets` with their `cards`, `scheduled_tasks` and runs, `credit_ledger` with its
`ledger_lines`, `notifications`, and the account's part in its study groups."

Plus §12–§15's agentic records, which the first cut of this archive omitted: a student's
Deep Research runs, their Council sessions and takes, and the skills they authored with
their publication rows. The record is incomplete without them — "what a turn actually saw"
is the archive's whole purpose, and a research run is a turn's worth of it.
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

    archive = await account_export.assemble(session, user_id)
    files = entries(archive.as_zip())

    assert account_export.MANIFEST_NAME in files
    extracted = {name.removesuffix(".jsonl") for name in files if name.endswith(".jsonl")}
    assert extracted == EXPECTED_TABLES


async def test_soft_deleted_messages_and_superseded_memories_are_included(
    session: AsyncSession,
) -> None:
    """§25.4 names both explicitly, and both are the interesting half of an investigation.

    A quality complaint about "what Eulen said before I deleted it" is unanswerable from an
    archive that honoured the soft delete.
    """
    user_id = await seed(session)

    files = entries((await account_export.assemble(session, user_id)).as_zip())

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

    files = entries((await account_export.assemble(session, subject_id)).as_zip())
    exported = {row["content"] for row in rows(files["messages.jsonl"])}

    assert "The subject's turn in a shared thread" in exported
    assert "The creator's own question" not in exported
    assert "What is enthalpy?" in exported, "their own threads are still whole"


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

    files = entries((await account_export.assemble(session, subject_id)).as_zip())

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

    files = entries((await account_export.assemble(session, subject_id)).as_zip())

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

    archive = await account_export.assemble(session, user_id)

    assert set(archive.manifest["object_storage_keys"]) == {
        "attachments",
        "library_uploads",
        "exports",
    }
    assert "tables" in archive.manifest


async def test_the_archive_is_deterministic_for_unchanged_data(session: AsyncSession) -> None:
    """Two exports of unchanged data produce identical bytes.

    Which matters because §32.22 content-addresses what is stored: a nondeterministic
    archive would store a new object on every re-run of an investigation that changed
    nothing.
    """
    user_id = await seed(session)

    first = await account_export.assemble(session, user_id)
    second = await account_export.assemble(session, user_id)

    # The manifests differ only by their assembly instant, which is a fact about the run
    # rather than about the account — so the comparison is over the table sections.
    def tables(archive: account_export.Archive) -> dict[str, bytes]:
        return {
            name: payload
            for name, payload in entries(archive.as_zip()).items()
            if name != account_export.MANIFEST_NAME
        }

    assert tables(first) == tables(second)


# --------------------------------------------------------------- credential exclusion ---


async def test_credential_shaped_columns_are_redacted(session: AsyncSession) -> None:
    """§25.4's fourth control, using §21.1's own predicate rather than a second list.

    Deliberately over-inclusive: `generations.idempotency_key` is not a secret, and it is
    redacted anyway — which costs a diagnostic field and cannot cost a credential.
    """
    user_id = await seed(session)

    files = entries((await account_export.assemble(session, user_id)).as_zip())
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

    files = entries((await account_export.assemble(session, user_id)).as_zip())
    memory = rows(files["user_memories.jsonl"])[0]

    assert "embedding" not in memory
    assert memory["has_embedding"] is True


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
        await account_export.assemble(session, uuid.uuid4())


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

    archive = await account_export.assemble(session, user_id)

    assert archive.subject_deleted is True
    assert archive.manifest["subject_deleted"] is True
    assert rows(entries(archive.as_zip())["users.jsonl"])[0]["deleted_at"] is not None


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

    completed = await account_export.run(session, storage, row, at=at)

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
    first = await account_export.run(session, storage, row, at=datetime.now(UTC))
    key = first.storage_key
    completed_at = first.completed_at

    second = await account_export.run(
        session, storage, row, at=datetime.now(UTC) + timedelta(hours=1)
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

    files = entries((await account_export.assemble(session, user_id)).as_zip())

    (connection,) = rows(files["reference_manager_connections.jsonl"])
    assert connection["external_account_id"] == "4242"
    assert connection["access_token"] == REDACTED
    assert connection["access_token_secret"] == REDACTED
    (card,) = rows(files["cards.jsonl"])
    assert card["prompt"] == "What is mitosis?"
    assert "library_uploads" in json.loads(files["manifest.json"])["object_storage_keys"]
