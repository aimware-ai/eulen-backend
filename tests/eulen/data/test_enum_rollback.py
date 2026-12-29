"""History stays readable after a rollback past new enum values, and what a business rule reads
fails closed (the founders' decision of 2026-12-14).

`test_enum_tolerance` pins which columns are which. This module proves both behaviours against a
genuinely unknown value in Postgres: a database of its own is migrated to head and then given
values no release has (`ALTER TYPE ... ADD VALUE`), exactly what a later release's migration would
leave behind, and rows holding them are written as that release would have written them. It is a
database of its own because a value can never be dropped again, and the suite's shared one must
keep the types every other test expects.

Three reading paths are what matter for a tolerant column, and each is read here: the ORM itself,
an operator's view (which says `unknown` and carries the stored label), and the account's export
(which carries the label as stored). The last test is the other side of the decision: an unknown
value in a strict column still fails the export — closed, with a durable reason — rather than
being read and mistaken for something it is not.
"""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx2
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from config.base import AppSettings
from eulen.accounts.institutions import (
    InstitutionEvent,
    InstitutionEventKind,
    InstitutionStatus,
    provision,
)
from eulen.accounts.models import PictureModeration, User
from eulen.accounts.subscriptions import EntitlementSnapshot, Tier
from eulen.analytics import account_export
from eulen.analytics import jobs as analytics_jobs
from eulen.analytics.models import AccountExport, AccountExportStatus
from eulen.data.base import UnknownEnumValue
from eulen.data.engine import Database, normalise_database_url
from eulen.main import create_app
from eulen.worker import ACCOUNT_ROWS
from tests.conftest import (
    AMBIENT_ENVIRONMENT,
    admin_signature,
    create_empty_database,
    drop_database,
)
from tests.eulen.accounts.institution_terms import EVIDENCE, OPERATOR, contract
from tests.eulen.analytics.test_jobs import collaborators, context
from tests.eulen.data.test_migrations import _run

FUTURE: dict[str, str] = {
    "institution_status": "winding_down",
    "subscription_tier": "ultra",
    "subscription_status": "grace",
    "entitlement_transition_reason": "plan_merged",
    "picture_moderation_action": "blurred",
    "notification_category": "weekly_digest",
}
"""For each enum type, a value a later release might add. Any value this release does not know
serves; `notification_category` is strict (`test_enum_tolerance.STRICT`), the rest tolerant."""


@pytest.fixture
async def rolled_back_settings(api_settings: AppSettings) -> AsyncIterator[AppSettings]:
    """The suite's application settings, pointed at a database of its own that a later release
    has left a new value in each of `FUTURE`'s types."""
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
            for type_name, value in FUTURE.items():
                await connection.execute(text(f"ALTER TYPE {type_name} ADD VALUE '{value}'"))
    finally:
        await engine.dispose()
    try:
        yield api_settings.model_copy(update={"database_url": url})
    finally:
        await drop_database(configured, name)


async def _account(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo", email_verified_at=datetime.now(UTC))
        session.add(user)
        await session.flush()
        return user.id


async def _future_history(database: Database, user_id: uuid.UUID) -> None:
    """An entitlement snapshot and a picture act, each of a value this release does not know,
    written by hand as the later release would have written them."""
    async with database.session() as session:
        await session.execute(
            text(
                "INSERT INTO entitlement_snapshots "
                "(id, user_id, from_tier, to_tier, from_status, to_status, reason, at) "
                "VALUES (:id, :user_id, 'plus', :tier, 'active', :status, :reason, :at)"
            ),
            {
                "id": uuid.uuid4(),
                "user_id": user_id,
                "tier": FUTURE["subscription_tier"],
                "status": FUTURE["subscription_status"],
                "reason": FUTURE["entitlement_transition_reason"],
                "at": datetime.now(UTC),
            },
        )
        await session.execute(
            text(
                "INSERT INTO picture_moderations (id, user_id, action, operator, evidence) "
                "VALUES (:id, :user_id, :action, :operator, :evidence)"
            ),
            {
                "id": uuid.uuid4(),
                "user_id": user_id,
                "action": FUTURE["picture_moderation_action"],
                "operator": OPERATOR,
                "evidence": EVIDENCE,
            },
        )


async def _institution_with_a_future_status(settings: AppSettings) -> uuid.UUID:
    """A provisioned institution whose history passed through a status this release does not
    know and came back: the institution itself is `active` again, so only its history holds the
    unknown value."""
    database = Database(settings)
    try:
        async with database.session() as session:
            provisioned = await provision(
                session, **contract(), name="University of Jordan", tier=Tier.PLUS, seats=1
            )
            institution_id = provisioned.institution.id
        async with database.session() as session:
            for kind, from_status, to_status in (
                ("lapsed", "active", FUTURE["institution_status"]),
                ("renewed", FUTURE["institution_status"], "active"),
            ):
                await session.execute(
                    text(
                        "INSERT INTO institution_events "
                        "(id, institution_id, kind, from_status, to_status, actor, evidence, at) "
                        "VALUES (:id, :institution_id, :kind, :from_status, :to_status, "
                        ":actor, :evidence, :at)"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "institution_id": institution_id,
                        "kind": kind,
                        "from_status": from_status,
                        "to_status": to_status,
                        "actor": OPERATOR,
                        "evidence": EVIDENCE,
                        "at": datetime.now(UTC),
                    },
                )
    finally:
        await database.dispose()
    return institution_id


def _archive_rows(archive: bytes, table: str) -> list[dict[str, object]]:
    with zipfile.ZipFile(io.BytesIO(archive)) as opened:
        payload = opened.read(f"{table}.jsonl")
    return [json.loads(line) for line in payload.decode("utf-8").splitlines() if line.strip()]


async def test_the_orm_reads_values_this_release_does_not_know_in_a_history(
    rolled_back_settings: AppSettings,
) -> None:
    """Each tolerant column hands its row back with the stored label as an `UnknownEnumValue`,
    beside the known values on the same row — not dropped, not raised on."""
    database = Database(rolled_back_settings)
    try:
        user_id = await _account(database)
        await _future_history(database, user_id)
        async with database.session() as session:
            snapshot = (
                await session.execute(
                    select(EntitlementSnapshot).where(EntitlementSnapshot.user_id == user_id)
                )
            ).scalar_one()
            act = (
                await session.execute(
                    select(PictureModeration).where(PictureModeration.user_id == user_id)
                )
            ).scalar_one()
    finally:
        await database.dispose()

    assert snapshot.from_tier is Tier.PLUS
    assert snapshot.to_tier == UnknownEnumValue(FUTURE["subscription_tier"])
    assert snapshot.to_status == UnknownEnumValue(FUTURE["subscription_status"])
    assert snapshot.reason == UnknownEnumValue(FUTURE["entitlement_transition_reason"])
    assert act.action == UnknownEnumValue(FUTURE["picture_moderation_action"])
    assert (act.operator, act.evidence) == (OPERATOR, EVIDENCE)

    institution_id = await _institution_with_a_future_status(rolled_back_settings)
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

    provisioned, away, back = events
    assert provisioned.kind is InstitutionEventKind.PROVISIONED
    assert away.to_status == UnknownEnumValue(FUTURE["institution_status"])
    assert back.from_status == UnknownEnumValue(FUTURE["institution_status"])
    assert back.to_status is InstitutionStatus.ACTIVE


async def _signed_get(settings: AppSettings, path: str) -> httpx2.Response:
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        return await client.get(
            path,
            headers={"X-Eulen-Admin-Signature": admin_signature(b"", method="GET", target=path)},
        )


async def test_the_operators_institution_history_shows_statuses_this_release_does_not_know(
    rolled_back_settings: AppSettings,
) -> None:
    """The signed read answers with every row in order: an unknown status as `unknown`, the
    stored label beside it, and the known ones as they always were."""
    institution_id = await _institution_with_a_future_status(rolled_back_settings)

    response = await _signed_get(
        rolled_back_settings, f"/internal/v1/admin/institutions/{institution_id}"
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "active"
    provisioned, away, back = body["events"]
    assert (provisioned["to_status"], provisioned["unknown_to_status"]) == ("active", None)
    assert (away["from_status"], away["unknown_from_status"]) == ("active", None)
    assert (away["to_status"], away["unknown_to_status"]) == (
        "unknown",
        FUTURE["institution_status"],
    )
    assert (back["from_status"], back["unknown_from_status"]) == (
        "unknown",
        FUTURE["institution_status"],
    )
    assert (back["to_status"], back["unknown_to_status"]) == ("active", None)


async def test_the_operators_picture_history_shows_an_act_this_release_does_not_know(
    rolled_back_settings: AppSettings,
) -> None:
    """The same for an account's picture moderation: the act is shown, as `unknown` with what
    was stored, beside its operator and evidence."""
    database = Database(rolled_back_settings)
    try:
        user_id = await _account(database)
        await _future_history(database, user_id)
    finally:
        await database.dispose()

    response = await _signed_get(
        rolled_back_settings, f"/internal/v1/admin/accounts/{user_id}/picture"
    )

    assert response.status_code == 200, response.text
    (act,) = response.json()["history"]
    assert (act["action"], act["unknown_action"]) == (
        "unknown",
        FUTURE["picture_moderation_action"],
    )
    assert (act["operator"], act["evidence"]) == (OPERATOR, EVIDENCE)


async def test_the_staff_view_of_an_account_shows_a_plan_change_this_release_does_not_know(
    rolled_back_settings: AppSettings,
) -> None:
    """§19.7's overview carries the plan's history, and a row a later release wrote is in it:
    each value it does not know as `unknown`, with what was stored beside it."""
    database = Database(rolled_back_settings)
    try:
        user_id = await _account(database)
        await _future_history(database, user_id)
    finally:
        await database.dispose()

    response = await _signed_get(rolled_back_settings, f"/internal/v1/admin/accounts/{user_id}")

    assert response.status_code == 200, response.text
    (change,) = response.json()["plan_history"]
    assert (change["from_tier"], change["unknown_from_tier"]) == ("plus", None)
    assert (change["to_tier"], change["unknown_to_tier"]) == (
        "unknown",
        FUTURE["subscription_tier"],
    )
    assert (change["from_status"], change["unknown_from_status"]) == ("active", None)
    assert (change["to_status"], change["unknown_to_status"]) == (
        "unknown",
        FUTURE["subscription_status"],
    )
    assert (change["reason"], change["unknown_reason"]) == (
        "unknown",
        FUTURE["entitlement_transition_reason"],
    )


async def test_the_export_carries_a_tolerant_columns_unknown_value_as_stored(
    rolled_back_settings: AppSettings,
) -> None:
    """§25.4's archive is the account's whole record, so a history row of a later release's
    value is in it, with the label exactly as Postgres holds it."""
    database = Database(rolled_back_settings)
    try:
        user_id = await _account(database)
        await _future_history(database, user_id)
        async with database.session() as session:
            archive = (await account_export.assemble(session, user_id, ACCOUNT_ROWS)).as_zip()
    finally:
        await database.dispose()

    (snapshot,) = _archive_rows(archive, "entitlement_snapshots")
    assert (snapshot["from_tier"], snapshot["to_tier"]) == ("plus", FUTURE["subscription_tier"])
    assert snapshot["to_status"] == FUTURE["subscription_status"]
    assert snapshot["reason"] == FUTURE["entitlement_transition_reason"]
    (act,) = _archive_rows(archive, "picture_moderations")
    assert act["action"] == FUTURE["picture_moderation_action"]


async def test_the_export_fails_closed_on_a_strict_columns_unknown_value(
    rolled_back_settings: AppSettings,
) -> None:
    """`notifications.category` is strict: delivery branches on it. An archive cannot be built
    from a row this release cannot read, and it is not built from part of one either — the job
    raises for the queue, and its last attempt closes the audit row as `failed` with the reason
    (`LookupError`, what a strict column raises) for the operator."""
    database = Database(rolled_back_settings)
    try:
        user_id = await _account(database)
        async with database.session() as session:
            await session.execute(
                text(
                    "INSERT INTO notifications (id, user_id, category, payload) "
                    "VALUES (:id, :user_id, :category, '{}'::jsonb)"
                ),
                {
                    "id": uuid.uuid4(),
                    "user_id": user_id,
                    "category": FUTURE["notification_category"],
                },
            )
            row = AccountExport(
                subject_user_id=user_id,
                requested_by="ops@aimware",
                reason="investigation",
                status=AccountExportStatus.REQUESTED,
            )
            session.add(row)
        export_id = row.id

        async with database.session() as session:
            with pytest.raises(LookupError):
                await account_export.assemble(session, user_id, ACCOUNT_ROWS)

        jobs = collaborators(database, rolled_back_settings)
        with pytest.raises(LookupError):
            await analytics_jobs.run_account_export(
                {**context(jobs), "job_try": jobs.max_tries}, str(export_id)
            )

        async with database.session() as session:
            stored = await session.get(AccountExport, export_id)
            assert stored is not None
            assert stored.status is AccountExportStatus.FAILED
            assert stored.error_reason == "LookupError"
            assert stored.storage_key is None
    finally:
        await database.dispose()
