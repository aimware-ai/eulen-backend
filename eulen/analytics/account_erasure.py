"""Erase everything one deleted account left: the operator's act, on a verified request (§4.6).

    python -m eulen.analytics.account_erasure --operator NAME --reason TEXT --account ID
    python -m eulen.analytics.account_erasure --operator NAME --reason TEXT --account ID --erase

Deleting an account hides it and keeps what it held. The Privacy Policy promises more to a person
who then asks for it: that what is held is erased within the period the law gives. This is that
erasure.

**Without `--erase` it is a dry run**: it counts what would go and changes nothing. Both print the
references other companies know the account by, because they cannot be read back afterwards.

**The account must have been deleted first.** Deleting ends its plan, takes it out of its study
groups and gives every other member their copy of what they shared (`eulen.agent.study_groups`), so
what is left under its id is its own.

**Three things stay**, and they are the ones the policy names:

- *Records the law requires* (`KEPT`): plans, purchases and the charges behind a seat.
- *What others hold*: a conversation in someone else's account, including what this person wrote in
  it. This person's own conversations go whole, whoever else wrote there.
- *What no longer names anyone*: the `users` row, emptied. The rows above point at it.

**Every table is placed by hand** in `STEPS`, `KEPT` or `NOT_ACCOUNT_DATA`, and a test fails when a
new one is not (`tests/eulen/analytics/test_account_erasure.py`).

**It can be stopped and run again.** The rows go in one transaction, together with the list of
stored objects they named; the objects go after it commits, because a bucket cannot be rolled back.
A run that stopped between the two is finished by the next one, which reads that list. Running it on
an erased account erases nothing more.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple

from sqlalchemy import (
    Text,
    Uuid,
    bindparam,
    column,
    delete,
    func,
    literal,
    select,
    table,
    text,
    union,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import TextClause

from config import get_settings
from eulen.accounts.models import ProfilePicture, User, UserIdentity
from eulen.accounts.pictures import object_keys as picture_keys
from eulen.analytics.models import AccountErasure
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, named_key
from eulen.inference.client import provider_user_id
from eulen.observability import configure_observability

logger = logging.getLogger(__name__)

# What belongs to the account, each as a subquery on the account's id. A step below names them.
_THREADS: Final = "(SELECT id FROM threads WHERE user_id = :account)"
_MESSAGES: Final = f"(SELECT id FROM messages WHERE thread_id IN {_THREADS})"
_GENERATIONS: Final = f"(SELECT id FROM generations WHERE message_id IN {_MESSAGES})"
_COUNCILS: Final = "(SELECT id FROM council_sessions WHERE user_id = :account)"
_RESEARCH: Final = (
    f"(SELECT id FROM deep_research_runs WHERE user_id = :account OR thread_id IN {_THREADS})"
)
_UPLOADS: Final = (
    "(SELECT id FROM attachments WHERE owner_user_id = :account"
    " UNION SELECT id FROM library_items WHERE user_id = :account)"
)
_SOURCES: Final = "(SELECT id FROM corpus_documents WHERE owner_user_id = :account)"
_CHUNKS: Final = f"(SELECT id FROM corpus_chunks WHERE document_id IN {_SOURCES})"
_DOCUMENTS: Final = "(SELECT id FROM documents WHERE user_id = :account)"
_CARD_SETS: Final = "(SELECT id FROM card_sets WHERE user_id = :account)"
_CARDS: Final = f"(SELECT id FROM cards WHERE card_set_id IN {_CARD_SETS})"
_ATTEMPTS: Final = (
    f"(SELECT id FROM card_set_attempts WHERE user_id = :account OR card_set_id IN {_CARD_SETS})"
)
_GROUPS: Final = "(SELECT id FROM study_groups WHERE owner_user_id = :account)"


class Step(NamedTuple):
    """One table's rows that go, in an order the foreign keys allow."""

    table: str
    where: str


STEPS: Final[tuple[Step, ...]] = (
    # Conversations. Whoever else wrote in one holds their own copy of it (§16.5.1).
    Step(
        "answer_feedback",
        f"user_id = :account OR message_id IN {_MESSAGES}",
    ),
    Step(
        "message_citations",
        f"message_id IN {_MESSAGES} OR chunk_id IN {_CHUNKS}",
    ),
    Step(
        "message_attachments",
        f"message_id IN {_MESSAGES}"
        " OR attachment_id IN (SELECT id FROM attachments WHERE owner_user_id = :account)",
    ),
    Step(
        "study_group_reports",
        "reporter_user_id = :account OR reported_user_id = :account"
        f" OR message_id IN {_MESSAGES} OR group_id IN {_GROUPS}",
    ),
    Step("work_records", f"thread_id IN {_THREADS}"),
    Step(
        "turn_requests",
        f"author_user_id = :account OR thread_id IN {_THREADS}",
    ),
    Step("retrieval_events", f"generation_id IN {_GENERATIONS}"),
    Step("generations", f"message_id IN {_MESSAGES}"),
    Step("council_takes", f"session_id IN {_COUNCILS}"),
    Step("council_trail_items", f"session_id IN {_COUNCILS}"),
    Step("council_sessions", "user_id = :account"),
    Step("deep_research_trail_items", f"run_id IN {_RESEARCH}"),
    Step("deep_research_runs", f"user_id = :account OR thread_id IN {_THREADS}"),
    Step("messages", f"thread_id IN {_THREADS}"),
    # Study groups it owned. Deleting the account ended them; a group others own keeps its
    # history, in which this account is an id.
    Step(
        "study_group_card_sets",
        f"shared_by = :account OR card_set_id IN {_CARD_SETS} OR group_id IN {_GROUPS}",
    ),
    Step("study_group_invites", f"created_by = :account OR group_id IN {_GROUPS}"),
    Step("study_group_events", f"group_id IN {_GROUPS}"),
    Step("study_group_members", f"user_id = :account OR group_id IN {_GROUPS}"),
    Step("study_groups", "owner_user_id = :account"),
    Step("threads", "user_id = :account"),
    # Files: chat uploads and the Library, with everything read out of them.
    Step("corpus_chunk_embeddings", f"chunk_id IN {_CHUNKS}"),
    Step("corpus_chunks", f"document_id IN {_SOURCES}"),
    Step("corpus_document_pages", f"document_id IN {_SOURCES}"),
    Step("corpus_document_references", f"document_id IN {_SOURCES}"),
    Step("corpus_page_embeddings", f"document_id IN {_SOURCES}"),
    Step("corpus_page_images", f"document_id IN {_SOURCES}"),
    Step("ocr_page_results", f"scope_id IN {_SOURCES} OR scope_id IN {_UPLOADS}"),
    Step("page_reads", f"user_id = :account OR document_id IN {_SOURCES}"),
    Step("reading_positions", f"user_id = :account OR document_id IN {_SOURCES}"),
    # Before the documents: a bookmark is an item that points at one.
    Step("library_items", "user_id = :account"),
    Step("corpus_documents", "owner_user_id = :account"),
    Step("attachments", "owner_user_id = :account"),
    Step("reference_import_records", "user_id = :account"),
    Step("reference_file_imports", "user_id = :account"),
    Step("reference_manager_connections", "user_id = :account"),
    # Writer.
    Step("document_citations", f"document_id IN {_DOCUMENTS}"),
    Step(
        "document_edit_requests",
        f"user_id = :account OR document_id IN {_DOCUMENTS}",
    ),
    Step(
        "document_feedback",
        f"user_id = :account OR document_id IN {_DOCUMENTS}",
    ),
    Step("document_revisions", f"document_id IN {_DOCUMENTS}"),
    Step("documents", "user_id = :account"),
    Step("exports", "user_id = :account"),
    # Study: cards, exams, tasks, activity.
    Step("card_attempts", f"attempt_id IN {_ATTEMPTS} OR card_id IN {_CARDS}"),
    Step("card_schedules", f"user_id = :account OR card_id IN {_CARDS}"),
    Step(
        "card_set_attempts",
        f"user_id = :account OR card_set_id IN {_CARD_SETS}",
    ),
    Step("cards", f"card_set_id IN {_CARD_SETS}"),
    Step("card_sets", "user_id = :account"),
    Step("exams", "user_id = :account"),
    Step(
        "task_runs",
        "task_id IN (SELECT id FROM scheduled_tasks WHERE user_id = :account)",
    ),
    Step("scheduled_tasks", "user_id = :account"),
    Step("daily_activity", "user_id = :account"),
    Step("recaps", "user_id = :account"),
    Step("notifications", "user_id = :account"),
    Step("notification_preferences", "user_id = :account"),
    Step("announcement_dismissals", "user_id = :account"),
    # Memory, replaced facts included.
    Step("user_memories", "user_id = :account"),
    Step("memory_event_outbox", "subject_user_id = :account"),
    # What each answer used. The payments behind it are kept; this is what was done with them.
    Step("balance_movements", "user_id = :account"),
    Step("call_exposures", "user_id = :account"),
    Step("ledger_lines", "user_id = :account"),
    Step("credit_ledger", "user_id = :account"),
    Step("credit_buckets", "user_id = :account"),
    Step("web_search_quota", "user_id = :account"),
    # The account itself. `users` is emptied rather than deleted (`_empty_user`).
    Step("profile_pictures", "user_id = :account"),
    Step("picture_moderations", "user_id = :account"),
    Step("device_signals", "observed_user_id = :account"),
    Step("consents", "user_id = :account"),
    Step("user_identities", "user_id = :account"),
    Step("due_work", "owner_user_id = :account"),
    Step("outbound_events", "payload ->> 'user_id' = CAST(:account AS text)"),
)
"""Every row that goes, children before what they reference.

A row another person's account holds goes only where it cannot stand without one of these: a
citation of a file, a schedule for a card, a report about a message.
"""

KEPT: Final[dict[str, str]] = {
    "users": "Emptied, not deleted: the rows kept here and other people's conversations name it.",
    "subscriptions": "The plan that was paid for (Commercial Law 10 years, Income Tax Law 4).",
    "entitlement_snapshots": "When each plan began and ended: the same record.",
    "overage_purchases": "What was bought: the same record.",
    "overage_balances": "What is left of what was bought, which a refund is worked out from.",
    "seat_fallback_consents": "The person's agreement to be charged, behind the charges below.",
    "seat_fallback_charges": "What was charged: the same record.",
    "institution_seats": "The seat an institution paid for; it names the account only by id.",
    "institutions": "An institution's contract; it names its administrator only by id.",
    "institution_events": "That contract's history; the same.",
    "institution_exports": "Who drew an institution's usage report; the same.",
    "stripe_events": "The payment events themselves, with the person's details taken out of them.",
    "account_exports": "That a copy was drawn, by whom and when; its reason and its file go.",
    "account_erasures": "The record of this act.",
}
"""Every table that still holds a row about the account afterwards, and why it may."""

NOT_ACCOUNT_DATA: Final[frozenset[str]] = frozenset(
    {
        "announcements",
        "catalogue_imports",
        "corpus_lexeme_frequencies",
        "corpus_lexeme_totals",
        "courses",
        "disposable_domains",
        "majors",
        "programme_courses",
        "programmes",
        "source_records",
        "universities",
        "web_cache",
    }
)
"""Reference data and shared caches, with no account in them. The lexeme counts cover only documents
that belong to no one (`knowledge.corpus.retire_chunk_lexemes`)."""

ELSEWHERE: Final[tuple[tuple[str, str], ...]] = (
    ("Sign-in service", "Delete its user record: the email, the password and linked sign-ins."),
    ("Stripe", "Delete the customer's personal data. Invoices stay for the period the law sets."),
    ("Resend", "Delete the emails sent to the address."),
    ("Tinybird", "Delete the rows that carry the account's id from every data source."),
    ("DeepSeek", "Erase what is held under the answering id."),
    ("OpenRouter", "Erase what is held of requests made for the account."),
    ("Azure AI Document Intelligence", "Confirm the results of scanned pages have expired."),
    (
        "Firecrawl, Brave, Tavily and the scholarly catalogues",
        "Searches carry no account id, so there is nothing to name. Say so if asked.",
    ),
    ("Sentry", "Delete the events that carry the account's id."),
    (
        "Railway",
        "Logs and database backups that hold the account's data: confirm when they expire.",
    ),
    ("Cloudflare", "Storage versions, if the bucket keeps any, and security logs."),
    ("Aimware's own platform", "Erase the events it received that carry the account's id."),
)
"""Who else must be asked, since none of it can be erased from here (`OPERATIONS.md`). For the
operator only: nothing a person reads names a company."""

_REDACTED_FIELDS: Final = frozenset(
    {
        "address",
        "billing_details",
        "customer_address",
        "customer_details",
        "customer_email",
        "customer_name",
        "customer_phone",
        "customer_shipping",
        "email",
        "phone",
        "receipt_email",
        "shipping",
    }
)
"""What a Stripe event says about the person. Its amounts, dates and ids are the record."""

_USERS_KEPT: Final = frozenset({"id", "created_at", "deleted_at"})


class AccountNotErasableError(ValueError):
    """The named account does not exist, or has not been deleted by the person."""


@dataclass(frozen=True, slots=True)
class References:
    """What other companies know the account by, read before it is gone."""

    account: str
    email: str
    sign_in: tuple[str, ...]
    customer: tuple[str, ...]
    answering: str


@dataclass(frozen=True, slots=True)
class Erasure:
    """What one run found or did."""

    references: References
    rows: dict[str, int]
    """Rows per table, those with none left out."""

    objects: int
    """Stored files deleted, or named by the account in a dry run."""

    objects_kept: int
    """Files another account also holds, which stay for it."""

    objects_failed: tuple[str, ...]
    """Files the store would not delete. The next run tries them again."""

    remaining: int
    """Rows written after the erasure, by work that was still running. Run it again."""

    dry_run: bool

    @property
    def complete(self) -> bool:
        return not self.objects_failed and not self.remaining


def _where(clause: str, account: uuid.UUID) -> TextClause:
    return text(clause).bindparams(bindparam("account", account, type_=Uuid()))


async def _count(session: AsyncSession, account: uuid.UUID) -> dict[str, int]:
    found: dict[str, int] = {}
    for step in STEPS:
        rows = await session.scalar(
            select(func.count()).select_from(table(step.table)).where(_where(step.where, account))
        )
        if rows:
            found[step.table] = rows
    return found


async def _references(session: AsyncSession, user: User) -> References:
    subscriptions = table("subscriptions", column("user_id"), column("stripe_customer_id", Text()))
    return References(
        account=str(user.id),
        email=user.email,
        sign_in=tuple(
            await session.scalars(
                select(UserIdentity.provider_subject).where(UserIdentity.user_id == user.id)
            )
        ),
        customer=tuple(
            await session.scalars(
                select(subscriptions.c.stripe_customer_id)
                .distinct()
                .where(
                    subscriptions.c.user_id == user.id,
                    subscriptions.c.stripe_customer_id.is_not(None),
                )
            )
        ),
        answering=provider_user_id(user.id),
    )


async def _objects(session: AsyncSession, account: uuid.UUID) -> set[str]:
    """Every stored object the account's rows name, and those an earlier run could not delete."""
    uploads = table(
        "attachments", column("id"), column("owner_user_id"), column("storage_key", Text())
    )
    items = table("library_items", column("id"), column("user_id"), column("storage_key", Text()))
    pages = table("corpus_page_images", column("storage_key", Text()))
    exports = table("exports", column("user_id"), column("storage_key", Text()))
    archives = table("account_exports", column("subject_user_id"), column("storage_key", Text()))
    named = union(
        select(uploads.c.storage_key).where(uploads.c.owner_user_id == account),
        select(items.c.storage_key).where(items.c.user_id == account),
        select(pages.c.storage_key).where(_where(f"document_id IN {_SOURCES}", account)),
        select(exports.c.storage_key).where(exports.c.user_id == account),
        select(archives.c.storage_key).where(archives.c.subject_user_id == account),
    )
    keys = {key for key in await session.scalars(named) if key is not None}
    # The copy each upload was sent as, which lives for a day.
    keys.update(
        named_key(StoragePrefix.TEMPORARY, str(upload))
        for upload in await session.scalars(
            union(
                select(uploads.c.id).where(uploads.c.owner_user_id == account),
                select(items.c.id).where(
                    items.c.user_id == account, items.c.storage_key.is_not(None)
                ),
            )
        )
    )
    for picture in await session.scalars(
        select(ProfilePicture.id).where(ProfilePicture.user_id == account)
    ):
        keys.update(picture_keys(picture))
    for pending in await session.scalars(
        select(AccountErasure.pending_objects).where(AccountErasure.subject_user_id == account)
    ):
        keys.update(pending)
    return keys


async def _still_named(session: AsyncSession, key: str) -> bool:
    """Whether another account's row names `key`: a file two people uploaded is stored once."""
    for name in ("attachments", "library_items", "corpus_page_images"):
        named = table(name, column("storage_key", Text()))
        if await session.scalar(
            select(literal(1)).select_from(named).where(named.c.storage_key == key).limit(1)
        ):
            return True
    return False


def _without_person(value: Any) -> Any:
    """`value` with every field that describes the customer emptied."""
    if isinstance(value, list):
        return [_without_person(entry) for entry in value]
    if not isinstance(value, dict):
        return value
    customer = value.get("object") == "customer"
    return {
        key: None
        if key in _REDACTED_FIELDS or (customer and key in ("name", "description"))
        else _without_person(entry)
        for key, entry in value.items()
    }


async def _redact_payments(session: AsyncSession, references: References) -> int:
    """Take the person out of the payment events kept for the law. Returns how many changed."""
    events = table("stripe_events", column("stripe_event_id"), column("payload", JSONB()))
    changed = 0
    for reference in (references.account, *references.customer):
        found = await session.execute(
            select(events.c.stripe_event_id, events.c.payload).where(
                events.c.payload.cast(Text()).contains(reference, autoescape=True)
            )
        )
        for event_id, payload in found.all():
            redacted = _without_person(payload)
            if redacted != payload:
                await session.execute(
                    update(events)
                    .where(events.c.stripe_event_id == event_id)
                    .values(payload=redacted)
                )
                changed += 1
    return changed


def _empty_user(user: User) -> None:
    """Take everything about the person off the row others still point at."""
    for field in User.__table__.columns:
        if field.name in _USERS_KEPT:
            continue
        if field.name == "email":
            user.email = f"{user.id}@erased.invalid"
        elif field.nullable:
            setattr(user, field.name, None)
        else:
            setattr(user, field.name, field.server_default.arg if field.server_default else None)


async def _erase_rows(session: AsyncSession, user: User, references: References) -> dict[str, int]:
    # Another member's Council in one of these conversations is that member's: only its place
    # goes. Their research moves to their own copy, and one with no copy ends with the
    # conversation (`_RESEARCH`).
    await session.execute(
        _where(
            f"UPDATE council_sessions SET thread_id = NULL WHERE user_id <> :account"
            f" AND thread_id IN {_THREADS}",
            user.id,
        )
    )
    await session.execute(
        _where(
            "UPDATE deep_research_runs AS run SET thread_id = copy.id FROM threads AS copy"
            " WHERE copy.snapshot_of_thread_id = run.thread_id AND copy.user_id = run.user_id"
            f" AND run.user_id <> :account AND run.thread_id IN {_THREADS}",
            user.id,
        )
    )
    # A group's history outlives a conversation shared with it, and a conversation the group.
    await session.execute(
        _where(
            f"UPDATE study_group_events SET thread_id = NULL WHERE thread_id IN {_THREADS}",
            user.id,
        )
    )
    await session.execute(
        _where(
            "UPDATE threads SET shared_thread_id = NULL"
            f" WHERE user_id <> :account AND shared_thread_id IN {_GROUPS}",
            user.id,
        )
    )
    rows: dict[str, int] = {}
    for step in STEPS:
        result = await session.execute(delete(table(step.table)).where(_where(step.where, user.id)))
        gone = int(getattr(result, "rowcount", 0) or 0)
        if gone:
            rows[step.table] = gone
    await session.execute(
        _where(
            "UPDATE account_exports SET storage_key = NULL, reason = 'Erased with the account'"
            " WHERE subject_user_id = :account",
            user.id,
        )
    )
    redacted = await _redact_payments(session, references)
    if redacted:
        rows["stripe_events"] = redacted
    return rows


async def erase_account(
    database: Database,
    storage: ObjectStorage,
    *,
    operator: str,
    reason: str,
    account: uuid.UUID,
    dry_run: bool,
) -> Erasure:
    """Erase one deleted account, or count what that would erase."""
    if not operator.strip() or not reason.strip():
        raise ValueError("an erasure records who ran it and why; both are required")
    async with database.session() as session:
        user = await session.get(User, account, with_for_update=not dry_run)
        if user is None:
            raise AccountNotErasableError("there is no such account")
        if user.deleted_at is None:
            raise AccountNotErasableError("the account has not been deleted; delete it first")
        references = await _references(session, user)
        keys = await _objects(session, account)
        if dry_run:
            return Erasure(
                references=references,
                rows=await _count(session, account),
                objects=len(keys),
                objects_kept=0,
                objects_failed=(),
                remaining=0,
                dry_run=True,
            )
        rows = await _erase_rows(session, user, references)
        _empty_user(user)
        await session.execute(
            update(AccountErasure)
            .where(AccountErasure.subject_user_id == account)
            .values(pending_objects=[])
        )
        record = AccountErasure(
            subject_user_id=account,
            operator=operator,
            reason=reason,
            rows=rows,
            pending_objects=sorted(keys),
        )
        session.add(record)
        await session.flush()
        record_id = record.id

    deleted = kept = 0
    failed: list[str] = []
    for key in sorted(keys):
        async with database.session() as session:
            shared = await _still_named(session, key)
        if shared:
            kept += 1
            continue
        try:
            await storage.delete(key)
        except Exception:
            logger.error("An erased account's stored object could not be deleted", exc_info=True)
            failed.append(key)
        else:
            deleted += 1

    async with database.session() as session:
        remaining = sum((await _count(session, account)).values())
        await session.execute(
            update(AccountErasure)
            .where(AccountErasure.id == record_id)
            .values(
                pending_objects=failed,
                completed_at=datetime.now(UTC) if not failed and not remaining else None,
            )
        )
    return Erasure(
        references=references,
        rows=rows,
        objects=deleted,
        objects_kept=kept,
        objects_failed=tuple(failed),
        remaining=remaining,
        dry_run=False,
    )


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m eulen.analytics.account_erasure",
        description="Erase what a deleted account left, on that person's verified request.",
    )
    parser.add_argument("--operator", required=True, help="who is running this erasure")
    parser.add_argument("--reason", required=True, help="the request it answers, by its number")
    parser.add_argument("--account", required=True, type=uuid.UUID, help="the account's id")
    parser.add_argument(
        "--erase", action="store_true", help="erase; without this, count and change nothing"
    )
    return parser.parse_args(argv)


async def run(arguments: argparse.Namespace) -> Erasure:
    settings = get_settings()
    storage = ObjectStorage(settings)
    if not storage.is_configured():
        raise SystemExit("Object storage is not configured; erasing would leave the files behind.")
    database = Database(settings)
    try:
        return await erase_account(
            database,
            storage,
            operator=arguments.operator,
            reason=arguments.reason,
            account=arguments.account,
            dry_run=not arguments.erase,
        )
    finally:
        await database.dispose()


def report(result: Erasure) -> str:
    """What the operator needs, as JSON: it names the person, so it is printed and never logged."""
    return json.dumps(
        {
            "dry_run": result.dry_run,
            "complete": result.complete,
            "rows": result.rows,
            "objects": result.objects,
            "objects_kept_for_others": result.objects_kept,
            "objects_failed": list(result.objects_failed),
            "rows_remaining": result.remaining,
            "references": {
                "account": result.references.account,
                "email": result.references.email,
                "sign_in": list(result.references.sign_in),
                "customer": list(result.references.customer),
                "answering": result.references.answering,
            },
            "ask_elsewhere": dict(ELSEWHERE),
        },
        ensure_ascii=False,
        indent=2,
    )


def main(argv: Sequence[str] | None = None) -> None:
    configure_observability(get_settings())
    arguments = _arguments(argv)
    try:
        result = asyncio.run(run(arguments))
    except ValueError as error:
        raise SystemExit(str(error)) from error
    logger.info(
        "Account erasure finished",
        extra={
            "operator": arguments.operator,
            "erasure_reason": arguments.reason,
            "subject_user_id": result.references.account,
            "dry_run": result.dry_run,
            "rows_erased": sum(result.rows.values()),
            "objects_failed": len(result.objects_failed),
            "rows_remaining": result.remaining,
        },
    )
    sys.stdout.write(report(result) + "\n")
    sys.exit(0 if result.complete else 1)


__all__ = [
    "ELSEWHERE",
    "KEPT",
    "NOT_ACCOUNT_DATA",
    "STEPS",
    "AccountNotErasableError",
    "Erasure",
    "erase_account",
]


if __name__ == "__main__":
    main()
