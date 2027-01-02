"""The operator's erasure of a deleted account (§4.6, §32.150).

Two people are given a row in **every** mapped table, built from the schema itself, so a table added
later is covered here the day it is mapped. One is erased; the other must not lose anything.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR

import eulen.main
import eulen.worker  # noqa: F401 — with the app, every mapped table
from config import Environment, load_settings
from eulen.accounts import payment_events
from eulen.accounts.models import User
from eulen.agent import presence
from eulen.analytics import account_erasure
from eulen.analytics.account_erasure import (
    KEPT,
    NOT_ACCOUNT_DATA,
    STEPS,
    AccountNotErasableError,
    Erasure,
    erase_account,
)
from eulen.analytics.models import AccountErasure
from eulen.billing import service as billing
from eulen.chat import compaction, streaming
from eulen.data.base import Base
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key

SERVICE = Path(billing.__file__)
OPERATOR = "ops@aimware.test"
REASON = "Request E-7"
TABLES = Base.metadata.tables
ERASED = {step.table for step in STEPS}


class RecordingStorage:
    """The bucket as an erasure sees it: deletes are recorded, and a key can refuse."""

    def __init__(self) -> None:
        self.refusing: set[str] = set()
        self.deleted: list[str] = []
        self.pages_written = datetime.now(UTC) - timedelta(days=30)

    async def written_at(self, _key: str) -> datetime:
        return self.pages_written

    async def delete(self, key: str) -> None:
        if key in self.refusing:
            raise OSError("the store refused the delete")
        self.deleted.append(key)


def _digest(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def _value(column: sa.Column[Any]) -> Any:
    """Something the column accepts, unique where it is text."""
    kind: Any = column.type
    if isinstance(kind, sa.TypeDecorator):
        kind = kind.impl_instance
    if isinstance(kind, sa.Enum):
        return kind.enum_class(kind.enums[0]) if kind.enum_class else kind.enums[0]
    if isinstance(kind, ARRAY):
        return []
    if isinstance(kind, JSONB):
        return {}
    if isinstance(kind, sa.Uuid):
        return uuid.uuid4()
    if isinstance(kind, sa.Boolean):
        return True
    if isinstance(kind, sa.DateTime):
        return datetime.now(UTC)
    if isinstance(kind, sa.Date):
        return date(2026, 12, 26)
    if isinstance(kind, sa.Time):
        return time(9)
    if isinstance(kind, sa.Numeric):
        return Decimal(1)
    if isinstance(kind, sa.Integer):
        return 1
    if isinstance(kind, sa.LargeBinary):
        return uuid.uuid4().bytes
    if isinstance(kind, sa.String):
        return uuid.uuid4().hex
    if hasattr(kind, "dim"):
        return [0.0] * kind.dim
    raise AssertionError(f"{column} has a type this test cannot fill: {kind!r}")


OWNER_COLUMNS = ("user_id", "owner_user_id", "subject_user_id", "observed_user_id")


def _special(table: str, person: uuid.UUID, rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """What a table's own rules ask for beyond a value of the right type."""
    match table:
        case "courses":
            return {"name_en": "Statics"}
        case "exports":
            return {"subject_id": uuid.uuid4(), "subject_ids": None}
        case "institution_events":
            return {
                "kind": "admin_designated",
                "actor": OPERATOR,
                "evidence": "order",
                "stripe_event_id": None,
                "seats": None,
                "discount": None,
            }
        case "outbound_events":
            return {"payload": {"user_id": str(person)}}
        case "stripe_events":
            return {
                "payload": {
                    "data": {
                        "object": {
                            "object": "checkout.session",
                            "customer": f"cus_{person.hex}",
                            "amount_total": 900,
                            "customer_details": {"email": "person@example.com", "name": "Lina"},
                        }
                    }
                }
            }
        case "subscriptions":
            return {"stripe_customer_id": f"cus_{person.hex}"}
        case "ocr_page_results":
            return {"scope_id": rows["attachments"]["id"]}
        case "library_items":
            return {
                "kind": "upload",
                "bookmarked_document_id": None,
                "storage_key": f"att/{_digest(f'item-{person}')}",
            }
        case "attachments":
            return {"storage_key": f"att/{_digest(f'file-{person}')}"}
        case "kit_requests":
            # One piece of work at most.
            return {"turn_request_id": None, "deep_research_run_id": None}
        case "corpus_page_images":
            return {"storage_key": f"page/{_digest(f'page-{person}')}"}
        case "account_exports":
            return {"storage_key": f"acct/{uuid.uuid4()}"}
        case _:
            return {}


async def _person(database: Database) -> dict[str, dict[str, Any]]:
    """A deleted account with one row in every table, each pointing at the others."""
    rows: dict[str, dict[str, Any]] = {}
    async with database.session() as session:
        # These two first: other tables name them without a foreign key.
        first = {"users": 0, "attachments": 1}
        for table in sorted(
            Base.metadata.sorted_tables, key=lambda table: first.get(table.name, len(first))
        ):
            if table.name == "account_erasures":
                continue
            values: dict[str, Any] = {}
            person = rows["users"]["id"] if "users" in rows else None
            for column in table.columns:
                parents = [key.column for key in column.foreign_keys]
                if column.computed is not None or isinstance(column.type, TSVECTOR):
                    continue
                if parents:
                    parent = rows.get(parents[0].table.name)
                    if parent is not None:
                        values[column.name] = parent[parents[0].name]
                elif column.name in OWNER_COLUMNS:
                    values[column.name] = person
                elif not column.nullable and column.server_default is None:
                    values[column.name] = _value(column)
            if table.name == "users":
                values |= {"deleted_at": datetime.now(UTC), "display_name": "Lina"}
            elif person is not None:
                values |= _special(table.name, person, rows)
            inserted = await session.execute(
                table.insert().values(values).returning(*table.columns)
            )
            rows[table.name] = dict(inserted.mappings().one())
    return rows


async def _present(database: Database, table: str, row: dict[str, Any]) -> bool:
    columns = TABLES[table].primary_key.columns
    async with database.session() as session:
        return bool(
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(TABLES[table])
                .where(*(column == row[column.name] for column in columns))
            )
        )


async def _erase(
    database: Database,
    redis: RedisConnection,
    account: uuid.UUID,
    objects: RecordingStorage,
    *,
    dry_run: bool = False,
) -> Erasure:
    return await erase_account(
        database,
        cast(ObjectStorage, objects),
        redis,
        operator=OPERATOR,
        reason=REASON,
        account=account,
        dry_run=dry_run,
    )


def test_every_table_is_placed() -> None:
    """A new table fails here until somebody decides what erasing an account does to it."""
    assert set(TABLES) - ERASED - set(KEPT) - NOT_ACCOUNT_DATA == set()
    assert (ERASED | set(KEPT) | NOT_ACCOUNT_DATA) - set(TABLES) == set()
    assert not ERASED & set(KEPT)
    assert not NOT_ACCOUNT_DATA & (ERASED | set(KEPT))
    assert all(reason.strip() for reason in KEPT.values())


def test_a_table_said_to_hold_no_account_names_none() -> None:
    for name in NOT_ACCOUNT_DATA:
        for column in TABLES[name].columns:
            assert "user_id" not in column.name, f"{name}.{column.name}"
            assert all(key.column.table.name != "users" for key in column.foreign_keys)


async def test_everything_of_the_account_goes_and_nobody_elses(
    database: Database, redis: RedisConnection
) -> None:
    person, other = await _person(database), await _person(database)
    account = person["users"]["id"]
    storage = RecordingStorage()

    counted = await _erase(database, redis, account, storage, dry_run=True)
    assert set(counted.rows) == ERASED | {"stripe_events"}, (
        "the fixture must give every erased table a row"
    )
    assert all([await _present(database, table, row) for table, row in person.items()])
    assert storage.deleted == []

    result = await _erase(database, redis, account, storage)

    assert result.complete
    assert result.rows == counted.rows
    for table, row in person.items():
        assert await _present(database, table, row) is (table not in ERASED), table
    for table, row in other.items():
        assert await _present(database, table, row), table
    assert set(storage.deleted) >= {
        person["attachments"]["storage_key"],
        person["library_items"]["storage_key"],
        person["corpus_page_images"]["storage_key"],
        person["account_exports"]["storage_key"],
        f"pic/{person['profile_pictures']['id']}/96",
        f"tmp/{person['attachments']['id']}",
    }
    assert result.objects == counted.objects == len(storage.deleted)


async def test_what_is_kept_no_longer_describes_the_person(
    database: Database, redis: RedisConnection
) -> None:
    person = await _person(database)
    account = person["users"]["id"]
    before = await _erase(database, redis, account, RecordingStorage(), dry_run=True)
    assert before.references.email == person["users"]["email"]
    assert before.references.customer == (f"cus_{account.hex}",)
    assert before.references.sign_in == (person["user_identities"]["provider_subject"],)

    await _erase(database, redis, account, RecordingStorage())

    async with database.session() as session:
        user = await session.get(User, account)
        assert user is not None
        assert user.email == f"{account}@erased.invalid"
        assert user.display_name is None
        assert user.deleted_at == person["users"]["deleted_at"]
        kept: list[str] = []
        for name in KEPT:
            found = await session.execute(
                sa.select(sa.cast(sa.literal_column(f"{name}.*"), sa.Text)).select_from(
                    TABLES[name]
                )
            )
            kept += [str(value) for value in found.scalars()]
        payload = await session.scalar(
            sa.select(TABLES["stripe_events"].c.payload).where(
                TABLES["stripe_events"].c.stripe_event_id
                == person["stripe_events"]["stripe_event_id"]
            )
        )
        reason = await session.scalar(
            sa.select(TABLES["account_exports"].c.reason).where(
                TABLES["account_exports"].c.id == person["account_exports"]["id"]
            )
        )
    assert payload is not None
    everything = "\n".join(kept)
    assert person["users"]["email"] not in everything
    assert "person@example.com" not in everything
    assert payload["data"]["object"]["amount_total"] == 900
    assert "customer_details" not in payload["data"]["object"]
    assert reason == "Erased with the account"


async def test_other_people_keep_the_conversations_they_hold(
    database: Database, redis: RedisConnection
) -> None:
    """What was said between two people is in both accounts, and leaves only one (§16.5.1)."""
    person, other = await _person(database), await _person(database)
    account, friend = person["users"]["id"], other["users"]["id"]
    threads, messages = TABLES["threads"], TABLES["messages"]
    async with database.session() as session:
        # The friend's copy of a conversation the two had, citing a file only the person had.
        copy = await session.scalar(
            threads.insert()
            .values(user_id=friend, snapshot_of_thread_id=person["threads"]["id"])
            .returning(threads.c.id)
        )
        said = await session.scalar(
            messages.insert()
            .values(
                thread_id=copy,
                author_user_id=account,
                role=person["messages"]["role"],
                content="What the person said to the friend",
                sequence=1,
                branch_root_id=uuid.uuid4(),
            )
            .returning(messages.c.id)
        )
        citation = {key: value for key, value in person["message_citations"].items() if key != "id"}
        await session.execute(
            TABLES["message_citations"].insert().values(citation | {"message_id": said})
        )
        # The friend's own work, in the person's conversation.
        for name in ("council_sessions", "deep_research_runs"):
            await session.execute(
                TABLES[name]
                .update()
                .where(TABLES[name].c.id == other[name]["id"])
                .values(thread_id=person["threads"]["id"])
            )

    result = await _erase(database, redis, account, RecordingStorage())

    assert result.complete
    async with database.session() as session:
        assert (
            await session.scalar(sa.select(messages.c.content).where(messages.c.id == said))
            == "What the person said to the friend"
        )
        council, research = TABLES["council_sessions"], TABLES["deep_research_runs"]
        assert (
            await session.execute(
                sa.select(council.c.thread_id).where(
                    council.c.id == other["council_sessions"]["id"]
                )
            )
        ).one() == (None,)
        assert (
            await session.scalar(
                sa.select(research.c.thread_id).where(
                    research.c.id == other["deep_research_runs"]["id"]
                )
            )
            == copy
        )


async def test_a_file_someone_else_also_holds_stays_for_them(
    database: Database, redis: RedisConnection
) -> None:
    person, other = await _person(database), await _person(database)
    shared = person["attachments"]["storage_key"]
    async with database.session() as session:
        await session.execute(
            TABLES["attachments"]
            .update()
            .where(TABLES["attachments"].c.id == other["attachments"]["id"])
            .values(storage_key=shared)
        )
    storage = RecordingStorage()

    result = await _erase(database, redis, person["users"]["id"], storage)

    assert result.complete
    assert result.objects_kept == 1
    assert shared not in storage.deleted


async def test_a_run_that_could_not_finish_is_finished_by_the_next(
    database: Database, redis: RedisConnection
) -> None:
    person = await _person(database)
    account = person["users"]["id"]
    key = person["attachments"]["storage_key"]
    storage = RecordingStorage()
    storage.refusing.add(key)

    first = await _erase(database, redis, account, storage)
    assert not first.complete
    assert first.objects_failed == (key,)

    storage.refusing.clear()
    second = await _erase(database, redis, account, storage)
    assert second.complete
    assert key in storage.deleted
    assert second.rows == {}

    third = await _erase(database, redis, account, storage)
    assert third.complete
    assert third.objects == 0
    async with database.session() as session:
        runs = (
            await session.scalars(
                sa.select(AccountErasure)
                .where(AccountErasure.subject_user_id == account)
                .order_by(AccountErasure.created_at)
            )
        ).all()
    assert [run.completed_at is not None for run in runs] == [False, True, True]
    assert all(run.pending_objects == [] for run in runs)
    assert (runs[0].operator, runs[0].reason) == (OPERATOR, REASON)
    assert runs[0].rows["messages"] == 1


async def _payment(database: Database, obj: dict[str, Any]) -> str:
    event = f"evt_{uuid.uuid4().hex}"
    async with database.session() as session:
        await session.execute(
            TABLES["stripe_events"]
            .insert()
            .values(stripe_event_id=event, event_type="x", payload={"data": {"object": obj}})
        )
    return event


async def _payload(database: Database, event: str) -> Any:
    events = TABLES["stripe_events"]
    async with database.session() as session:
        return await session.scalar(
            sa.select(events.c.payload).where(events.c.stripe_event_id == event)
        )


# A dispute as Stripe documents it (docs.stripe.com/api/disputes/object).
EVIDENCE = {
    "customer_email_address": "person@example.com",
    "customer_name": "Lina",
    "customer_purchase_ip": "203.0.113.9",
    "billing_address": "1 Rainbow Street",
}


async def test_a_credit_purchase_with_no_customer_is_redacted_too(
    database: Database, redis: RedisConnection
) -> None:
    """Its refund and its dispute name only the payment."""
    person, other = await _person(database), await _person(database)
    payment, theirs = f"pi_{uuid.uuid4().hex}", f"pi_{uuid.uuid4().hex}"
    purchases = TABLES["overage_purchases"]
    async with database.session() as session:
        for row, intent in ((person, payment), (other, theirs)):
            await session.execute(
                purchases.update()
                .where(purchases.c.id == row["overage_purchases"]["id"])
                .values(stripe_payment_intent_id=intent)
            )
    dispute = {"object": "dispute", "amount": 900, "status": "lost", "evidence": EVIDENCE}
    event = await _payment(database, dispute | {"payment_intent": payment})
    untouched = await _payment(database, dispute | {"payment_intent": theirs})

    result = await _erase(database, redis, person["users"]["id"], RecordingStorage())

    assert result.rows["stripe_events"] == 2
    assert await _payload(database, event) == {
        "data": {
            "object": {
                "object": "dispute",
                "amount": 900,
                "status": "lost",
                "payment_intent": payment,
            }
        }
    }
    assert (await _payload(database, untouched))["data"]["object"]["evidence"] == EVIDENCE


async def test_a_payment_event_that_came_during_the_erasure_is_counted_and_then_taken(
    database: Database, redis: RedisConnection
) -> None:
    person = await _person(database)
    account = person["users"]["id"]
    late = {"object": "invoice", "customer": f"cus_{account.hex}", "customer_name": "Lina"}

    class Arriving(RecordingStorage):
        async def delete(self, key: str) -> None:
            if not self.deleted:
                await _payment(database, late)
            await super().delete(key)

    first = await _erase(database, redis, account, Arriving())
    assert (first.remaining, first.complete) == (1, False)

    second = await _erase(database, redis, account, RecordingStorage())
    assert second.complete
    assert second.rows == {"stripe_events": 1}


def test_an_event_keeps_every_field_the_processor_reads() -> None:
    """An event is processed after it is stored, so what is kept must still be enough."""
    read = set(
        re.findall(r'\.get\(\s*"([a-z_]+)"|payload\["([a-z_]+)"\]', SERVICE.read_text("utf-8"))
    )
    fields = {name for pair in read for name in pair if name}
    assert len(fields) > 15
    assert fields <= payment_events.KEPT_FIELDS
    assert {
        value for name, value in vars(billing).items() if name.startswith("METADATA_")
    } <= payment_events.KEPT_FIELDS


async def test_what_redis_holds_of_the_account_goes(
    database: Database, redis: RedisConnection
) -> None:
    person, other = await _person(database), await _person(database)

    def keys(rows: dict[str, dict[str, Any]]) -> set[str]:
        account = rows["users"]["id"]
        thread = str(rows["threads"]["id"])
        return {
            namespaced_key(KeyRole.CACHE, compaction.CACHE_SEGMENT, thread),
            streaming.ThreadActivity.key(thread),
            streaming.NotificationStream.key(str(account)),
            *(
                streaming.GenerationStream.key(str(rows[name]["id"]))
                for name in ("generations", "council_sessions", "deep_research_runs")
            ),
            presence._lease_key(account),
            presence._active_key(account),
            presence._mode_key(account),
            presence._shown_key(account),
            presence._participating_key(account),
            presence.inbox_key(account),
        }

    for key in keys(person) | keys(other):
        await redis.client.set(key, "what was said", ex=600)

    counted = await _erase(database, redis, person["users"]["id"], RecordingStorage(), dry_run=True)
    assert await redis.client.exists(*keys(person)) == len(keys(person))

    result = await _erase(database, redis, person["users"]["id"], RecordingStorage())

    assert result.complete
    assert result.keys == counted.keys == len(keys(person))
    assert await redis.client.exists(*keys(person)) == 0
    assert await redis.client.exists(*keys(other)) == len(keys(other))


async def test_redis_keys_that_could_not_go_are_taken_by_the_next_run(
    database: Database, redis: RedisConnection
) -> None:
    person = await _person(database)
    account = person["users"]["id"]
    summary = namespaced_key(KeyRole.CACHE, compaction.CACHE_SEGMENT, str(person["threads"]["id"]))
    await redis.client.set(summary, "what was said", ex=600)

    unreachable = RedisConnection(
        load_settings(Environment.TEST).model_copy(update={"redis_url": "redis://127.0.0.1:1/0"})
    )
    first = await _erase(database, unreachable, account, RecordingStorage())
    assert first.keys_failed > 0
    assert not first.complete

    second = await _erase(database, redis, account, RecordingStorage())
    assert second.complete
    assert second.keys == 1
    assert await redis.client.exists(summary) == 0


async def test_a_page_written_lately_waits_for_a_later_run(
    database: Database, redis: RedisConnection
) -> None:
    """Someone reading the same file stores the same page before any row names it."""
    person = await _person(database)
    page = person["corpus_page_images"]["storage_key"]
    storage = RecordingStorage()
    storage.pages_written = datetime.now(UTC) - timedelta(days=13)

    result = await _erase(database, redis, person["users"]["id"], storage)

    assert page not in storage.deleted
    assert person["attachments"]["storage_key"] in storage.deleted
    assert (result.objects_waiting, result.complete) == (1, False)
    assert result.objects_waiting_until == storage.pages_written + timedelta(days=14)

    storage.pages_written -= timedelta(days=1, minutes=1)
    later = await _erase(database, redis, person["users"]["id"], storage)

    assert page in storage.deleted
    assert (later.objects_waiting, later.objects_waiting_until, later.complete) == (0, None, True)


async def test_an_upload_being_written_and_an_erasure_do_not_lock_each_other(
    database: Database, redis: RedisConnection
) -> None:
    """The reader holds its upload and then needs the account, which its rows point at. The erasure
    waits for the upload without holding the account."""
    person = await _person(database)
    account = person["users"]["id"]
    async with database.session() as reader:
        await reader.execute(
            sa.text("SELECT id FROM attachments WHERE owner_user_id = :account FOR NO KEY UPDATE"),
            {"account": account},
        )
        erasing = asyncio.create_task(_erase(database, redis, account, RecordingStorage()))
        async with asyncio.timeout(10), database.session() as looking:
            while not await looking.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
                    " AND datname = current_database()"
                )
            ):
                await looking.rollback()
                await asyncio.sleep(0.05)
        await reader.execute(
            sa.text("SELECT id FROM users WHERE id = :account FOR KEY SHARE"), {"account": account}
        )

    assert (await erasing).complete


async def test_only_a_deleted_account_can_be_erased(
    database: Database, redis: RedisConnection
) -> None:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.com")
        session.add(user)
        await session.flush()
        account = user.id
    for dry_run in (True, False):
        with pytest.raises(AccountNotErasableError, match="has not been deleted"):
            await _erase(database, redis, account, RecordingStorage(), dry_run=dry_run)
        with pytest.raises(AccountNotErasableError, match="no such account"):
            await _erase(database, redis, uuid.uuid4(), RecordingStorage(), dry_run=dry_run)


async def test_an_erasure_names_who_and_why(database: Database, redis: RedisConnection) -> None:
    with pytest.raises(ValueError, match="who ran it and why"):
        await erase_account(
            database,
            cast(ObjectStorage, RecordingStorage()),
            redis,
            operator=OPERATOR,
            reason=" ",
            account=uuid.uuid4(),
            dry_run=False,
        )


async def test_the_operator_is_told_whom_else_to_ask(
    database: Database, redis: RedisConnection
) -> None:
    person = await _person(database)
    result = await _erase(database, redis, person["users"]["id"], RecordingStorage(), dry_run=True)

    printed = json.loads(account_erasure.report(result))

    assert printed["dry_run"] is True
    assert printed["references"]["email"] == person["users"]["email"]
    assert set(printed["ask_elsewhere"]) == {name for name, _ in account_erasure.ELSEWHERE}


def test_nothing_is_erased_unless_asked() -> None:
    arguments = ["--operator", "x", "--reason", "y", "--account", str(uuid.uuid4())]
    assert account_erasure._arguments(arguments).erase is False
    assert account_erasure._arguments([*arguments, "--erase"]).erase is True
