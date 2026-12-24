"""A reference-manager connection: sealed at rest, healed on read, healthy or not, and gone when
the student says so (§16.1, §21, §4.6).

The first group is pure — what an open token prints, what it is bound to, what a revocation may
and may not claim, and how the account-deletion hooks compose. The rest run against real Postgres
(§29.3) and look at the *stored* column, because "encrypted" is a claim about the database, not
about what the service hands back.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import service as accounts_service
from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.security import secretbox
from eulen.security.secretbox import SecretBox, SecretBoxError
from eulen.workspace.models import ReferenceManagerConnection, ReferenceManagerVendor
from eulen.workspace.reference_manager import connections, rotate
from eulen.workspace.reference_manager.connections import (
    ConnectionStatus,
    SyncOutcome,
    Tokens,
    VendorApplication,
)

NOW = datetime(2026, 10, 13, 12, 0, tzinfo=UTC)
ZOTERO = ReferenceManagerVendor.ZOTERO
MENDELEY = ReferenceManagerVendor.MENDELEY
APPLICATION = VendorApplication(zotero_client_id="z-id", zotero_client_secret="z-secret")


def _box(*identifiers: str) -> SecretBox:
    keys = {identifier: secrets.token_bytes(secretbox.KEY_BYTES) for identifier in identifiers}
    return SecretBox(keys=keys, primary=identifiers[0])


def _row(user_id: uuid.UUID, vendor: ReferenceManagerVendor = ZOTERO, **fields: Any) -> Any:
    return ReferenceManagerConnection(
        id=uuid.uuid4(), user_id=user_id, vendor=vendor, access_token="plain-at", **fields
    )


# ------------------------------------------------------------------------ pure ---


def test_open_tokens_never_print_themselves() -> None:
    tokens = Tokens(
        access_token="at-VALUE", access_token_secret="ats-VALUE", refresh_token="rt-VALUE"
    )

    shown = f"{tokens!r} {tokens}"

    assert "VALUE" not in shown


def test_a_value_is_bound_to_its_student_vendor_and_column() -> None:
    user = uuid.uuid4()

    contexts = {
        connections.context_for(user, ZOTERO, "access_token"),
        connections.context_for(user, ZOTERO, "refresh_token"),
        connections.context_for(user, MENDELEY, "access_token"),
        connections.context_for(uuid.uuid4(), ZOTERO, "access_token"),
    }

    assert len(contexts) == 4


def test_an_access_token_is_refreshed_before_it_lapses_and_when_its_expiry_is_unknown() -> None:
    soon = _row(uuid.uuid4(), MENDELEY, token_expires_at=NOW + connections.ACCESS_TOKEN_SKEW / 2)
    later = _row(uuid.uuid4(), MENDELEY, token_expires_at=NOW + timedelta(minutes=30))
    unknown = _row(uuid.uuid4(), MENDELEY, token_expires_at=None)
    lapsed = _row(uuid.uuid4(), MENDELEY, token_expires_at=NOW - timedelta(minutes=1))

    assert connections.needs_refresh(soon, NOW)
    assert not connections.needs_refresh(later, NOW)
    assert connections.needs_refresh(unknown, NOW)
    assert connections.needs_refresh(lapsed, NOW)


def test_a_legacy_plain_token_is_read_as_it_is() -> None:
    row = _row(uuid.uuid4(), access_token_secret="plain-secret", refresh_token="plain-rt")

    for box in (None, _box("k1")):
        tokens = connections.open_tokens(box, row)
        assert (tokens.access_token, tokens.access_token_secret, tokens.refresh_token) == (
            "plain-at",
            "plain-secret",
            "plain-rt",
        )


def test_a_sealed_token_is_opened_with_the_key_and_refused_without_one() -> None:
    box = _box("k1")
    user = uuid.uuid4()
    row = _row(user)
    row.access_token = box.seal(
        "the-at", context=connections.context_for(user, ZOTERO, "access_token")
    )

    assert connections.open_tokens(box, row).access_token == "the-at"
    with pytest.raises(SecretBoxError):
        connections.open_tokens(None, row)


def test_a_sealed_token_moved_to_another_students_row_does_not_open() -> None:
    box = _box("k1")
    thief, victim = uuid.uuid4(), uuid.uuid4()
    stolen = box.seal("victims-at", context=connections.context_for(victim, ZOTERO, "access_token"))
    row = _row(thief)
    row.access_token = stolen

    with pytest.raises(SecretBoxError):
        connections.open_tokens(box, row)


async def test_only_zotero_can_be_revoked_and_only_with_its_application() -> None:
    calls: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(204)

    tokens = Tokens(access_token="key", access_token_secret="secret")
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        mendeley = await connections.revoke(
            http, MENDELEY, Tokens(access_token="a", refresh_token="r"), APPLICATION
        )
        unconfigured = await connections.revoke(
            http,
            ZOTERO,
            tokens,
            VendorApplication(zotero_client_id=None, zotero_client_secret=None),
        )
        unreadable = await connections.revoke(http, ZOTERO, Tokens(access_token=""), APPLICATION)
        zotero = await connections.revoke(http, ZOTERO, tokens, APPLICATION)

    # Mendeley documents no revocation endpoint, so it is never claimed and never called.
    assert (mendeley, unconfigured, unreadable, zotero) == (False, False, False, True)
    assert [request.method for request in calls] == ["DELETE"]


@pytest.mark.parametrize(("counted", "status"), [((3, 0), 0), ((0, 0), 0), ((2, 1), 1)])
def test_the_rotation_command_fails_while_a_connection_cannot_be_opened(
    monkeypatch: pytest.MonkeyPatch, counted: tuple[int, int], status: int
) -> None:
    async def run() -> tuple[int, int]:
        return counted

    monkeypatch.setattr(rotate, "run", run)
    monkeypatch.setattr(rotate, "configure_observability", lambda _settings: None)

    with pytest.raises(SystemExit) as ended:
        rotate.main()

    assert ended.value.code == status


async def test_deletion_hooks_compose_and_one_failure_does_not_skip_the_rest() -> None:
    ran: list[str] = []

    def hook(name: str, *, fails: bool = False) -> accounts_service.AccountDeparture:
        async def leave(_session: AsyncSession, _user: uuid.UUID, _at: datetime) -> Any:
            ran.append(f"{name}:work")

            async def after() -> None:
                ran.append(f"{name}:after")
                if fails:
                    raise RuntimeError("the vendor did not answer")

            return after

        return leave

    composed = accounts_service.compose_departures(
        hook("groups"), hook("zotero", fails=True), hook("last")
    )
    after = await composed(None, uuid.uuid4(), NOW)  # type: ignore[arg-type]

    assert ran == ["groups:work", "zotero:work", "last:work"]  # all in the deletion's transaction
    await after()
    assert ran[3:] == ["groups:after", "zotero:after", "last:after"]  # the failure skipped nobody


# ------------------------------------------------------------------------ stored ---


async def _student(database: Database, *, deleted: bool = False) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo", deleted_at=NOW if deleted else None)
        session.add(user)
        await session.flush()
        return user.id


async def _stored(
    database: Database, user_id: uuid.UUID, vendor: ReferenceManagerVendor
) -> dict[str, Any]:
    """The columns exactly as the database holds them."""
    async with database.session() as session:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT access_token, access_token_secret, refresh_token, status "
                        "FROM reference_manager_connections WHERE user_id = :u AND vendor = :v"
                    ),
                    {"u": user_id, "v": vendor.value},
                )
            )
            .mappings()
            .first()
        )
        assert row is not None
        return dict(row)


async def _save(
    database: Database, box: SecretBox, user_id: uuid.UUID, **overrides: Any
) -> Tokens | None:
    arguments: dict[str, Any] = {
        "vendor": ZOTERO,
        "tokens": Tokens(access_token="the-access", access_token_secret="the-secret"),
        "external_account_id": "4242",
    }
    arguments.update(overrides)
    async with database.session() as session:
        return await connections.save(session, box, user_id=user_id, **arguments)


async def test_tokens_are_stored_encrypted_and_come_back_whole(database: Database) -> None:
    box, user = _box("k1"), await _student(database)

    await _save(database, box, user)

    stored = await _stored(database, user, ZOTERO)
    assert stored["access_token"].startswith(secretbox.PREFIX)
    assert stored["access_token_secret"].startswith(secretbox.PREFIX)
    assert stored["refresh_token"] is None
    assert "the-access" not in str(stored) and "the-secret" not in str(stored)
    async with database.session() as session:
        loaded = await connections.load(session, box, user, ZOTERO)
    assert loaded is not None
    assert loaded[1].access_token == "the-access"
    assert loaded[1].access_token_secret == "the-secret"


async def test_connecting_again_renews_the_one_connection_and_clears_what_was_wrong(
    database: Database,
) -> None:
    box, user = _box("k1"), await _student(database)
    old = Tokens("old-at", refresh_token="old-rt")
    assert await _save(database, box, user, vendor=MENDELEY, tokens=old) is None
    async with database.session() as session:
        await connections.record_sync(session, user, MENDELEY, SyncOutcome.UNAUTHORIZED, now=NOW)
    assert (await _stored(database, user, MENDELEY))["status"] == "reauthorization_required"

    replaced = await _save(
        database, box, user, vendor=MENDELEY, tokens=Tokens("new-at", refresh_token="new-rt")
    )

    assert replaced == old

    async with database.session() as session:
        rows = list((await session.execute(select(ReferenceManagerConnection))).scalars())
    assert len(rows) == 1
    assert (rows[0].status, rows[0].last_sync_outcome) == ("connected", None)
    async with database.session() as session:
        loaded = await connections.load(session, box, user, MENDELEY)
    assert loaded is not None and loaded[1].refresh_token == "new-rt"


async def test_a_plain_token_from_before_encryption_is_sealed_the_next_time_it_is_read(
    database: Database,
) -> None:
    """A rolling deploy, or a row the migration did not reach, never stays plain."""
    box, user = _box("k1"), await _student(database)
    async with database.session() as session:
        session.add(_row(user, access_token_secret="plain-secret"))

    async with database.session() as session:
        loaded = await connections.load(session, box, user, ZOTERO)

    assert loaded is not None and loaded[1].access_token == "plain-at"
    stored = await _stored(database, user, ZOTERO)
    assert stored["access_token"].startswith(secretbox.PREFIX)
    assert "plain-secret" not in str(stored)


async def test_a_heal_writes_what_the_row_holds_now_not_what_was_read_before(
    database: Database,
) -> None:
    """Healing writes the tokens back. Read without the row's lock it sealed the copy it had read
    — so a refresh token another transaction had rotated in meanwhile was overwritten by the
    spent one. It now locks the row and reads it again before it writes."""
    box, user = _box("k1"), await _student(database)
    async with database.session() as session:
        session.add(_row(user, MENDELEY, refresh_token="spent-rt"))

    async with database.session() as session:
        stale = await connections.find(session, user, MENDELEY)
        assert stale is not None and stale.refresh_token == "spent-rt"
        # A Mendeley refresh elsewhere rotates the refresh token while this session holds the
        # old copy — written plain here, so the row still needs a heal when it is read again.
        async with database.session() as other:
            await other.execute(
                text(
                    "UPDATE reference_manager_connections SET refresh_token = 'rotated-rt' "
                    "WHERE user_id = :u AND vendor = :v"
                ),
                {"u": user, "v": MENDELEY.value},
            )

        loaded = await connections.load(session, box, user, MENDELEY)

    assert loaded is not None and loaded[1].refresh_token == "rotated-rt"
    async with database.session() as session:
        reread = await connections.load(session, box, user, MENDELEY)
    assert reread is not None and reread[1].refresh_token == "rotated-rt"
    assert (await _stored(database, user, MENDELEY))["refresh_token"].startswith(secretbox.PREFIX)


async def test_reading_a_token_sealed_under_an_older_key_reseals_it_under_the_current_one(
    database: Database,
) -> None:
    old = _box("old")
    user = await _student(database)
    await _save(database, old, user)
    rotated = SecretBox(keys={"new": secrets.token_bytes(32), **old.keys}, primary="new")

    async with database.session() as session:
        await connections.load(session, rotated, user, ZOTERO)

    assert (await _stored(database, user, ZOTERO))["access_token"].startswith(
        secretbox.PREFIX + "new:"
    )


async def test_a_token_copied_between_students_does_not_open(database: Database) -> None:
    box = _box("k1")
    victim, thief = await _student(database), await _student(database)
    await _save(database, box, victim)
    await _save(database, box, thief, tokens=Tokens(access_token="thiefs-own"))
    stolen = (await _stored(database, victim, ZOTERO))["access_token"]
    async with database.session() as session:
        await session.execute(
            text("UPDATE reference_manager_connections SET access_token = :v WHERE user_id = :u"),
            {"v": stolen, "u": thief},
        )

    async with database.session() as session:
        with pytest.raises(SecretBoxError):
            await connections.load(session, box, thief, ZOTERO)


async def test_a_sync_leaves_its_outcome_where_the_student_can_read_it(database: Database) -> None:
    box, user = _box("k1"), await _student(database)
    await _save(database, box, user)

    async with database.session() as session:
        await connections.record_sync(
            session, user, ZOTERO, SyncOutcome.OK, now=NOW, imported=7, skipped=3
        )
    async with database.session() as session:
        row = await connections.find(session, user, ZOTERO)
    assert row is not None
    assert (row.status, row.last_sync_outcome, row.last_sync_imported, row.last_sync_skipped) == (
        "connected",
        "ok",
        7,
        3,
    )
    assert row.last_sync_at == NOW


async def test_a_refused_grant_marks_the_connection_until_the_student_connects_again(
    database: Database,
) -> None:
    box, user = _box("k1"), await _student(database)
    await _save(database, box, user)

    async with database.session() as session:
        await connections.record_sync(session, user, ZOTERO, SyncOutcome.UNAUTHORIZED, now=NOW)
    async with database.session() as session:
        await connections.record_sync(session, user, ZOTERO, SyncOutcome.PROVIDER_ERROR, now=NOW)

    # A later transient failure does not talk the connection back into health.
    row = await _stored(database, user, ZOTERO)
    assert row["status"] == ConnectionStatus.REAUTHORIZATION_REQUIRED.value


async def test_recording_a_sync_for_a_removed_connection_is_a_no_op(database: Database) -> None:
    user = await _student(database)

    async with database.session() as session:
        await connections.record_sync(session, user, ZOTERO, SyncOutcome.OK, now=NOW)


async def test_removing_a_connection_returns_its_tokens_for_revocation(database: Database) -> None:
    box, user = _box("k1"), await _student(database)
    other = await _student(database)
    await _save(database, box, user)
    await _save(database, box, other)

    async with database.session() as session:
        tokens = await connections.remove(session, box, user, ZOTERO)
        nothing = await connections.remove(session, box, user, MENDELEY)

    assert tokens is not None and tokens.access_token == "the-access"
    assert nothing is None
    async with database.session() as session:
        assert await connections.find(session, user, ZOTERO) is None
        assert await connections.find(session, other, ZOTERO) is not None


async def test_an_unreadable_connection_is_still_removed(database: Database) -> None:
    """The student's decision comes first: a key we no longer hold is no reason to keep a grant."""
    user = await _student(database)
    await _save(database, _box("gone"), user)

    async with database.session() as session:
        tokens = await connections.remove(session, _box("other"), user, ZOTERO)

    assert tokens is not None and tokens.access_token == ""
    async with database.session() as session:
        assert await connections.find(session, user, ZOTERO) is None


async def test_rotation_reseals_everything_and_then_finds_nothing_left(database: Database) -> None:
    old = _box("old")
    user = await _student(database)
    await _save(database, old, user)
    await _save(database, old, user, vendor=MENDELEY, tokens=Tokens("at", refresh_token="rt"))
    async with database.session() as session:
        session.add(_row(await _student(database), access_token_secret="plain"))
    rotated = SecretBox(keys={"new": secrets.token_bytes(32), **old.keys}, primary="new")

    async with database.session() as session:
        first = await connections.rotate(session, rotated)
    async with database.session() as session:
        second = await connections.rotate(session, rotated)

    assert (first, second) == ((3, 0), (0, 0))
    only_new = SecretBox(keys={"new": rotated.keys["new"]}, primary="new")
    async with database.session() as session:
        loaded = await connections.load(session, only_new, user, MENDELEY)
    assert loaded is not None and loaded[1].refresh_token == "rt"  # the old key is no longer needed


async def test_a_row_no_key_opens_is_counted_and_holds_back_no_other(database: Database) -> None:
    old = _box("old")
    unreadable, user = await _student(database), await _student(database)
    await _save(database, _box("lost"), unreadable)
    await _save(database, old, user)
    before = await _stored(database, unreadable, ZOTERO)
    rotated = SecretBox(keys={"new": secrets.token_bytes(32), **old.keys}, primary="new")

    async with database.session() as session:
        assert await connections.rotate(session, rotated) == (1, 1)

    assert await _stored(database, unreadable, ZOTERO) == before
    assert (await _stored(database, user, ZOTERO))["access_token"].startswith(
        secretbox.PREFIX + "new:"
    )


# --------------------------------------------------------------- account deletion ---


def _vendor_that_records(deleted: list[httpx2.Request]) -> httpx2.AsyncClient:
    def respond(request: httpx2.Request) -> httpx2.Response:
        deleted.append(request)
        return httpx2.Response(204)

    return httpx2.AsyncClient(transport=httpx2.MockTransport(respond))


async def test_deleting_an_account_removes_its_connections_and_revokes_the_zotero_key(
    database: Database,
) -> None:
    box, leaver = _box("k1"), await _student(database)
    stays = await _student(database)
    await _save(database, box, leaver)
    await _save(database, box, leaver, vendor=MENDELEY, tokens=Tokens("at", refresh_token="rt"))
    await _save(database, box, stays)
    requests: list[httpx2.Request] = []

    hook = connections.departure(box, _vendor_that_records(requests), APPLICATION)
    async with database.session() as session:
        aftermath = await hook(session, leaver, NOW)
    # Gone with the deletion's transaction; the vendor has not been asked yet.
    async with database.session() as session:
        assert await connections.find(session, leaver, ZOTERO) is None
        assert await connections.find(session, leaver, MENDELEY) is None
        assert await connections.find(session, stays, ZOTERO) is not None
    assert requests == []

    await aftermath()

    assert [(request.method, request.url.path) for request in requests] == [
        ("DELETE", "/keys/the-secret")
    ]


async def test_a_vendor_that_will_not_answer_cannot_fail_an_account_deletion(
    database: Database,
) -> None:
    box, leaver = _box("k1"), await _student(database)
    await _save(database, box, leaver)

    def respond(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("down", request=request)

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    async with database.session() as session:
        aftermath = await connections.departure(box, http, APPLICATION)(session, leaver, NOW)

    await aftermath()  # does not raise


async def test_the_departure_removes_a_connection_it_has_no_key_for(database: Database) -> None:
    leaver = await _student(database)
    await _save(database, _box("gone"), leaver)

    async with database.session() as session:
        await connections.departure(None, httpx2.AsyncClient(), APPLICATION)(session, leaver, NOW)

    async with database.session() as session:
        assert await connections.find(session, leaver, ZOTERO) is None
