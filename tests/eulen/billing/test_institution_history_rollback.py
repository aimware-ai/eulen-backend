"""An institution's history stays readable after a rollback past a new event kind (the
founders' decision of 2026-12-12).

**The failure this guards against.** `institution_event_kind` is a native Postgres enum, and a
value Postgres has cannot be taken back out of it (migration 0079's note). Once a later release
records a row of a kind this one does not know and is then rolled back, this release reads that
row — and an ORM that refuses an unknown value takes the institution's whole history page down
with it: the read, and the lapse, the renewal and the designation, whose responses carry it.

**So the value is made genuinely unknown, in Postgres.** A database of its own is migrated to
head and then given a kind no release has (`ALTER TYPE ... ADD VALUE`), exactly what a later
release's migration would leave behind; a row of that kind is written as that release would have
written it, and this release reads it — through the ORM, and through the signed operator route.
A database of its own because the value can never be dropped again, and the suite's shared one
must keep the type every other test expects.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import cast

import httpx2
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import create_async_engine

from config.base import AppSettings
from eulen.accounts.institutions import (
    InstitutionEvent,
    InstitutionEventKind,
    InstitutionStatus,
    provision,
)
from eulen.accounts.subscriptions import Tier
from eulen.data.base import ReadTolerantEnum, UnknownEnumValue
from eulen.data.engine import Database, normalise_database_url
from eulen.main import create_app
from tests.conftest import (
    AMBIENT_ENVIRONMENT,
    admin_signature,
    create_empty_database,
    drop_database,
)
from tests.eulen.accounts.institution_terms import EVIDENCE, OPERATOR, contract
from tests.eulen.data.test_migrations import _run

FUTURE_KIND = "seat_transferred"
"""A kind a later release might add. Any value this release does not know serves."""


@pytest.fixture
async def rolled_back_settings(api_settings: AppSettings) -> AsyncIterator[AppSettings]:
    """The suite's application settings, pointed at a database of its own that a later release
    has left a new `institution_event_kind` value in."""
    configured = AMBIENT_ENVIRONMENT.get("DATABASE_URL")
    if not configured:
        pytest.skip("DATABASE_URL is not set; skipping the tests that need real Postgres.")
    name = f"eulen_rollback_{uuid.uuid4().hex}"
    url = await create_empty_database(configured, name)
    _, connect_args = normalise_database_url(configured)
    engine = create_async_engine(url, connect_args=connect_args)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run, "head")
        # Committed on its own: Postgres refuses a new value inside the transaction that added it.
        async with engine.begin() as connection:
            await connection.execute(
                text(f"ALTER TYPE institution_event_kind ADD VALUE '{FUTURE_KIND}'")
            )
    finally:
        await engine.dispose()
    try:
        yield api_settings.model_copy(update={"database_url": url})
    finally:
        await drop_database(configured, name)


async def _institution_with_a_future_event(settings: AppSettings) -> uuid.UUID:
    """A provisioned institution whose history ends in a row of `FUTURE_KIND`, written by hand as
    the later release would have written it: an operator's kind, so with its actor and evidence."""
    database = Database(settings)
    try:
        async with database.session() as session:
            provisioned = await provision(
                session, **contract(), name="University of Jordan", tier=Tier.PLUS, seats=1
            )
            institution_id = provisioned.institution.id
        async with database.session() as session:
            await session.execute(
                text(
                    "INSERT INTO institution_events "
                    "(id, institution_id, kind, from_status, to_status, actor, evidence, at) "
                    "VALUES (:id, :institution_id, :kind, 'active', 'active', :actor, "
                    ":evidence, :at)"
                ),
                {
                    "id": uuid.uuid4(),
                    "institution_id": institution_id,
                    "kind": FUTURE_KIND,
                    "actor": OPERATOR,
                    "evidence": EVIDENCE,
                    "at": datetime.now(UTC),
                },
            )
    finally:
        await database.dispose()
    return institution_id


async def test_the_orm_reads_a_kind_this_release_does_not_know(
    rolled_back_settings: AppSettings,
) -> None:
    """The row is read, not dropped and not raised on, and it says plainly that its kind is not
    one this release knows — with the value as stored, for the operator reading it."""
    institution_id = await _institution_with_a_future_event(rolled_back_settings)

    database = Database(rolled_back_settings)
    try:
        async with database.session() as session:
            events = (
                (
                    await session.execute(
                        select(InstitutionEvent)
                        .where(InstitutionEvent.institution_id == institution_id)
                        .order_by(InstitutionEvent.at, InstitutionEvent.created_at)
                    )
                )
                .scalars()
                .all()
            )
    finally:
        await database.dispose()

    provisioned, future = events
    assert provisioned.kind is InstitutionEventKind.PROVISIONED
    assert future.kind == UnknownEnumValue(FUTURE_KIND)
    assert (future.actor, future.evidence) == (OPERATOR, EVIDENCE)


async def test_the_operators_history_shows_a_kind_this_release_does_not_know(
    rolled_back_settings: AppSettings,
) -> None:
    """The signed read answers, with every row in order: the unknown one as `unknown`, carrying
    the stored value as it is, beside its operator and evidence."""
    institution_id = await _institution_with_a_future_event(rolled_back_settings)
    path = f"/internal/v1/admin/institutions/{institution_id}"

    app = create_app(rolled_back_settings)
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        response = await client.get(
            path,
            headers={"X-Eulen-Admin-Signature": admin_signature(b"", method="GET", target=path)},
        )

    assert response.status_code == 200, response.text
    provisioned, future = response.json()["events"]
    assert (provisioned["kind"], provisioned["unknown_kind"]) == ("provisioned", None)
    assert (future["kind"], future["unknown_kind"]) == ("unknown", FUTURE_KIND)
    assert (future["actor"], future["evidence"]) == (OPERATOR, EVIDENCE)


@pytest.mark.parametrize(
    "kind", [UnknownEnumValue(FUTURE_KIND), FUTURE_KIND], ids=["as read", "as a string"]
)
async def test_a_kind_this_release_does_not_know_is_never_written(
    rolled_back_settings: AppSettings, kind: UnknownEnumValue | str
) -> None:
    """Reading is tolerant; writing is not. Even where Postgres would accept the value, this
    release refuses to write one it does not know — the value a read handed back, or the bare
    label an untyped caller might pass."""
    institution_id = await _institution_with_a_future_event(rolled_back_settings)

    database = Database(rolled_back_settings)
    try:
        with pytest.raises(
            StatementError, match=r"is not a valid InstitutionEventKind|this release knows"
        ):
            async with database.session() as session:
                session.add(
                    InstitutionEvent(
                        institution_id=institution_id,
                        # The bare label is what an untyped caller would pass; the column's type
                        # is what refuses it, so the annotation is set aside here on purpose.
                        kind=cast("InstitutionEventKind", kind),
                        from_status=InstitutionStatus.ACTIVE,
                        to_status=InstitutionStatus.ACTIVE,
                        actor=OPERATOR,
                        evidence=EVIDENCE,
                        at=datetime.now(UTC),
                    )
                )
                await session.flush()
        async with database.session() as session:
            stored = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM institution_events "
                        "WHERE institution_id = :id AND kind = :kind"
                    ),
                    {"id": institution_id, "kind": FUTURE_KIND},
                )
            ).scalar_one()
    finally:
        await database.dispose()

    assert stored == 1, "only the row the later release wrote"


def test_the_tolerant_type_names_the_python_enum_it_reads() -> None:
    """`python_type` is what SQLAlchemy and its tooling ask a column's type for; it is the enum
    this release knows, not the impl's guess."""
    assert ReadTolerantEnum(InstitutionEventKind, "institution_event_kind").python_type is (
        InstitutionEventKind
    )
    kind_column = InstitutionEvent.__table__.c.kind
    assert kind_column.type.python_type is InstitutionEventKind
