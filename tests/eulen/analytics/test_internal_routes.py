"""§23.4's reconciliation counterpart and §25.4's export surface, over the real API.

**Two surfaces, two credentials, and the separation is the point.** The reconciliation
endpoint is authenticated by Track A's own shared secret, because its counterparty is
Track A; the export is authenticated by the operator secret §19.6's provisioning surface
already uses. Sharing one would hand Track A the ability to assemble a student's complete
record — which is what `test_track_as_secret_does_not_open_the_export_surface` holds.

**Envelopes come back verbatim** (§23.4, §32.64): "a reconciliation source that reshapes
its data cannot be reconciled against". Nothing here maps, renames or filters a field, and
the test compares against the stored payload rather than against a re-derived one.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import httpx2
import pytest
from fastapi import FastAPI

from config import Environment, load_settings
from eulen.accounts.events.outbox import EventType, Outbox
from eulen.analytics.router import ADMIN_SIGNATURE_HEADER
from eulen.analytics.runtime import STATE_ATTRIBUTE as ANALYTICS_STATE
from eulen.analytics.runtime import AnalyticsRuntime
from eulen.analytics.signing import SIGNATURE_HEADER
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key
from eulen.security.ratelimit import RateLimiter
from tests.conftest import ADMIN_API_SECRET, admin_signature

TRACK_A_SECRET = "track-a-shared-secret-for-the-suite"
EVENTS = "/internal/v1/events"
EXPORTS = "/internal/v1/exports/accounts"


def signed(secret: str, *, url: httpx2.URL, method: str = "GET", body: bytes = b"") -> str:
    """The bound request signature, built here rather than imported.

    `f"{t}.{METHOD} {target}." + body`, where `target` is the path and the raw query string
    exactly as `httpx2` will send them (§23.4, `eulen.security.signed_requests`). Written out
    for the reason `test_sender.py`'s receiver is: reusing Eulen's own signer would make the
    route pass if both halves were wrong in the same way.
    """
    issued = int(time.time())
    target = url.raw_path.decode("ascii")
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{issued}.{method.upper()} {target}.".encode() + body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={issued},v1={digest}"


def reading(**params: str) -> httpx2.URL:
    """The reconciliation URL a test will request, and sign."""
    return httpx2.URL(EVENTS, params={**window(), **params})


def reading_recorded(**params: str) -> httpx2.URL:
    """The recorded-axis URL a test will request, and sign."""
    return httpx2.URL(EVENTS, params={**recorded_window(), **params})


@pytest.fixture
def internal_app(api_app: FastAPI) -> FastAPI:
    """The real application with a Track A secret configured.

    Swapped onto the assembled runtime rather than into settings, so what is exercised is
    the wiring `create_app` produced (the suite's `api_settings` deliberately carries no
    Track A secret — §29.3 keeps every outbound integration unreachable in CI).
    """
    from dataclasses import replace

    runtime = getattr(api_app.state, ANALYTICS_STATE)
    assert isinstance(runtime, AnalyticsRuntime)
    setattr(api_app.state, ANALYTICS_STATE, replace(runtime, track_a_secret=TRACK_A_SECRET))
    return api_app


@pytest.fixture
async def internal(internal_app: FastAPI) -> AsyncIterator[httpx2.AsyncClient]:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=internal_app), base_url="http://testserver"
    ) as client:
        yield client


@pytest.fixture
async def clean_windows(internal_app: FastAPI) -> AsyncIterator[None]:
    """Empty both surfaces' counters before and after a test.

    The counters live in the shared Redis under fixed keys — one per credential and surface
    — so a test that spends a window would leave the next one starting mid-window and make
    the assertions depend on test order.
    """
    connection = internal_app.state.redis
    keys = [
        namespaced_key(KeyRole.CACHE, "ratelimit", "analytics", identity, surface)
        for identity, surface in (("track_a", "reconciliation"), ("operator", "account_export"))
    ]
    for key in keys:
        await connection.client.delete(key)
    yield
    for key in keys:
        await connection.client.delete(key)


def analytics_of(app: FastAPI) -> AnalyticsRuntime:
    """The runtime `create_app` assembled, for a test that has to change one field of it."""
    runtime = getattr(app.state, ANALYTICS_STATE)
    assert isinstance(runtime, AnalyticsRuntime)
    return runtime


def with_limits(app: FastAPI, *, reads: int) -> AnalyticsRuntime:
    """The assembled runtime with a tighter read window, for a test that must reach it."""
    swapped = replace(analytics_of(app), reconciliation_rate_limit_per_minute=reads)
    setattr(app.state, ANALYTICS_STATE, swapped)
    return swapped


async def queue_events(app: FastAPI, count: int) -> list[dict[str, object]]:
    """Write `count` outbox rows and return their stored envelopes."""
    runtime = getattr(app.state, ANALYTICS_STATE)
    assert isinstance(runtime, AnalyticsRuntime)
    payloads: list[dict[str, object]] = []
    async with runtime.database.session() as session:
        outbox = Outbox(session)
        for index in range(count):
            event = await outbox.record(
                EventType.USER_REGISTERED,
                datetime(2026, 9, 1, tzinfo=UTC) + timedelta(seconds=index),
                {"user_id": str(uuid.uuid4()), "institutional_email_detected": False},
            )
            # A minted id is globally unique, so this write cannot collide with an existing
            # row — `None` is the answer to a supplied id that already exists, not to this.
            assert event is not None
            payloads.append(dict(event.payload))
        await session.commit()
    return payloads


def window() -> dict[str, str]:
    return {"since": "2026-08-31T00:00:00Z", "until": "2026-09-02T00:00:00Z"}


def recorded_window() -> dict[str, str]:
    """The day the late row was *recorded*, not the day it occurred in (§23.4)."""
    return {"recorded_since": "2026-09-05T00:00:00Z", "recorded_until": "2026-09-06T00:00:00Z"}


async def stamp_recorded_at(
    app: FastAPI, when: datetime, payloads: list[dict[str, object]]
) -> None:
    """Give queued rows one `created_at`, for a test that must query a known recorded instant.

    `Outbox.record` leaves `created_at` to the database's `clock_timestamp()` — the real
    behaviour, and the axis's whole semantics — so a test sets the clock afterwards rather than
    faking the write. A subset stamps only those rows, which is how one test puts two populations in
    one table.
    """
    from sqlalchemy import update

    from eulen.accounts.events.outbox import OutboundEvent

    runtime = getattr(app.state, ANALYTICS_STATE)
    assert isinstance(runtime, AnalyticsRuntime)
    async with runtime.database.session() as session:
        await session.execute(
            update(OutboundEvent)
            .where(OutboundEvent.event_id.in_([str(payload["event_id"]) for payload in payloads]))
            .values(created_at=when)
        )
        await session.commit()


# ------------------------------------------------------------- the reconciliation ---


async def test_the_reconciliation_endpoint_refuses_an_unsigned_request(
    internal: httpx2.AsyncClient,
) -> None:
    """A bearer token is not the mechanism here; a signed request is (§23.4)."""
    assert (await internal.get(EVENTS, params=window())).status_code == 401


async def test_it_refuses_a_signature_from_the_wrong_secret(
    internal: httpx2.AsyncClient,
) -> None:
    """The operator secret is not Track A's, and neither opens the other's surface."""
    url = reading()
    response = await internal.get(
        url, headers={SIGNATURE_HEADER: signed(ADMIN_API_SECRET, url=url)}
    )

    assert response.status_code == 401


async def test_it_returns_the_stored_envelopes_verbatim(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """§23.4: "exactly what was or should have been sent — never a differently-shaped
    summary"."""
    stored = await queue_events(internal_app, 3)

    url = reading()
    response = await internal.get(url, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=url)})

    assert response.status_code == 200
    assert response.json()["events"] == stored


async def test_every_event_is_returned_whatever_its_delivery_status(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """A reconciliation asks what Track A *should* have received.

    An endpoint that returned only the rows Eulen believes it delivered would agree with
    Eulen's own bookkeeping by construction — the exact failure a backstop exists to catch.
    """
    await queue_events(internal_app, 2)
    runtime = getattr(internal_app.state, ANALYTICS_STATE)
    async with runtime.database.session() as session:
        from sqlalchemy import update

        from eulen.accounts.events.outbox import DeliveryStatus, OutboundEvent

        await session.execute(update(OutboundEvent).values(status=DeliveryStatus.FAILED.value))
        await session.commit()

    url = reading()
    response = await internal.get(url, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=url)})

    assert len(response.json()["events"]) == 2


async def test_the_cursor_resumes_without_skipping_or_repeating(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """Cursor-based, as §26.3 requires everywhere — and over `(occurred_at, event_id)`,
    because two events written in one transaction share an instant."""
    stored = await queue_events(internal_app, 5)
    first_url = reading(limit="2")
    first = (
        await internal.get(
            first_url, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=first_url)}
        )
    ).json()
    second_url = reading(limit="2", cursor=first["next_cursor"])
    second = (
        await internal.get(
            second_url, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=second_url)}
        )
    ).json()
    third_url = reading(limit="2", cursor=second["next_cursor"])
    third = (
        await internal.get(
            third_url, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=third_url)}
        )
    ).json()

    walked = first["events"] + second["events"] + third["events"]
    assert walked == stored
    assert third["next_cursor"] is None


async def test_a_malformed_cursor_is_a_validation_error_rather_than_a_500(
    internal: httpx2.AsyncClient,
) -> None:
    """A client bug, answered as one."""
    url = reading(cursor="not-a-cursor")
    response = await internal.get(url, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=url)})

    assert response.status_code == 422

    # A tagged token that names no position is the same client bug in a newer costume.
    tagged = reading(cursor=base64.urlsafe_b64encode(b"o|junk|x").decode("ascii"))
    broken = await internal.get(
        tagged, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=tagged)}
    )

    assert broken.status_code == 422


async def test_an_unconfigured_track_a_refuses_every_read(
    api: httpx2.AsyncClient,
) -> None:
    """Absent secret means unavailable, never open (§32.44).

    The suite's own application carries no Track A secret, which is the state §29.3
    describes: the one integration with no live counterparty.
    """
    url = reading()
    response = await api.get(url, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=url)})

    assert response.status_code == 401


# --------------------------------------------------------------- the export surface ---


async def test_the_export_surface_is_refused_without_the_operator_signature(
    internal: httpx2.AsyncClient,
) -> None:
    """§25.4's first control: service-authenticated, never reachable with a student JWT —
    and not reachable without a signature either."""
    assert (await internal.get(EXPORTS)).status_code == 401
    assert (
        await internal.post(EXPORTS, json={"subject_user_id": str(uuid.uuid4())})
    ).status_code == 401


async def test_track_as_secret_does_not_open_the_export_surface(
    internal: httpx2.AsyncClient,
) -> None:
    """One secret for both would hand Track A the ability to assemble a student's complete
    record."""
    response = await internal.get(
        EXPORTS,
        headers={
            ADMIN_SIGNATURE_HEADER: admin_signature(
                b"", method="GET", target=EXPORTS, secret=TRACK_A_SECRET
            )
        },
    )

    assert response.status_code == 401


async def test_a_requested_export_is_audited_before_it_runs(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """§25.4's ordering, over the wire: `202`, and an audit row already in `requested`.

    The archive is assembled asynchronously — a complete account record is not a
    request-time operation — and the trace exists whether or not the job ever runs.
    """
    runtime = getattr(internal_app.state, ANALYTICS_STATE)
    async with runtime.database.session() as session:
        from eulen.accounts.models import User

        user = User(email="student@example.edu.jo", email_verified_at=datetime.now(UTC))
        session.add(user)
        await session.flush()
        subject = user.id
        await session.commit()

    body = {
        "subject_user_id": str(subject),
        "requested_by": "ops@aimware",
        "reason": "quality complaint",
    }
    import json

    raw = json.dumps(body).encode("utf-8")
    response = await internal.post(
        EXPORTS,
        content=raw,
        headers={
            ADMIN_SIGNATURE_HEADER: admin_signature(raw, method="POST", target=EXPORTS),
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 202
    assert response.json()["status"] == "requested"
    assert response.json()["download_url"] is None
    assert response.json()["reason"] == "quality complaint"


async def test_the_export_request_requires_a_stated_reason(
    internal: httpx2.AsyncClient,
) -> None:
    """§25.4 names the control "Purpose and audit", and a purpose nobody has to state is a
    purpose nobody states."""
    import json

    raw = json.dumps(
        {"subject_user_id": str(uuid.uuid4()), "requested_by": "ops@aimware", "reason": ""}
    ).encode("utf-8")
    response = await internal.post(
        EXPORTS,
        content=raw,
        headers={
            ADMIN_SIGNATURE_HEADER: admin_signature(raw, method="POST", target=EXPORTS),
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 422


async def test_neither_internal_surface_is_in_the_published_schema(
    internal: httpx2.AsyncClient,
) -> None:
    """Neither is product API: one is Track A's, one is an operator's (§26.1)."""
    documented = set((await internal.get("/openapi.json")).json()["paths"])

    assert EVENTS not in documented
    assert EXPORTS not in documented


async def test_an_export_can_be_read_back_and_listed(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """The audit trail is readable, which is the reason it exists (§25.4).

    "Who assembled a complete record of this person, and why" is a question somebody
    eventually asks, and it must be answerable without reading a log archive that has since
    rotated.
    """
    import json

    runtime = getattr(internal_app.state, ANALYTICS_STATE)
    async with runtime.database.session() as session:
        from eulen.accounts.models import User

        user = User(email="student@example.edu.jo", email_verified_at=datetime.now(UTC))
        session.add(user)
        await session.flush()
        subject = user.id
        await session.commit()

    raw = json.dumps(
        {
            "subject_user_id": str(subject),
            "requested_by": "ops@aimware",
            "reason": "reconstructing a turn",
        }
    ).encode("utf-8")
    created = (
        await internal.post(
            EXPORTS,
            content=raw,
            headers={
                ADMIN_SIGNATURE_HEADER: admin_signature(raw, method="POST", target=EXPORTS),
                "Content-Type": "application/json",
            },
        )
    ).json()

    one = f"{EXPORTS}/{created['id']}"
    read = await internal.get(
        one, headers={ADMIN_SIGNATURE_HEADER: admin_signature(b"", method="GET", target=one)}
    )
    listed = await internal.get(
        EXPORTS,
        params={"subject_user_id": str(subject)},
        headers={
            ADMIN_SIGNATURE_HEADER: admin_signature(
                b"", method="GET", target=f"{EXPORTS}?subject_user_id={subject}"
            )
        },
    )

    assert read.status_code == 200
    assert read.json()["reason"] == "reconstructing a turn"
    assert [row["id"] for row in listed.json()] == [created["id"]]


async def test_an_expired_archive_is_not_offered_for_download(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """The row still says `ready`; the object it names is gone (§4.3, §25.4).

    The bucket deletes an archive after seven days and the audit row stays, so a row that
    was `ready` seven days ago is still `ready` today. A presigned URL is built from the
    key alone — it cannot tell a live object from an expired one — so the row's own record
    has to decide, or the operator is handed a dead link that looks like a download.
    """
    from dataclasses import replace
    from typing import cast

    from eulen.analytics.models import AccountExport, AccountExportStatus
    from eulen.data.objects import ObjectStorage

    asked: list[str] = []

    class Recording:
        """A bucket that records what it was asked to sign.

        The suite's real bucket is unreachable (§29.3), and the question here is only
        whether it was asked at all.
        """

        def is_configured(self) -> bool:
            return True

        async def presigned_read_url(self, key: str) -> str:
            asked.append(key)
            return f"https://object-storage.invalid/{key}"

    runtime = getattr(internal_app.state, ANALYTICS_STATE)
    assert isinstance(runtime, AnalyticsRuntime)
    wired = replace(runtime, storage=cast(ObjectStorage, Recording()))
    setattr(internal_app.state, ANALYTICS_STATE, wired)

    now = datetime.now(UTC)
    async with wired.database.session() as session:
        live = AccountExport(
            subject_user_id=uuid.uuid4(),
            requested_by="ops@aimware",
            reason="investigation",
            status=AccountExportStatus.READY,
            storage_key="account-export/live.zip",
            completed_at=now - timedelta(days=1),
            created_at=now - timedelta(days=1),
        )
        expired = AccountExport(
            subject_user_id=uuid.uuid4(),
            requested_by="ops@aimware",
            reason="investigation",
            status=AccountExportStatus.READY,
            storage_key="account-export/expired.zip",
            completed_at=now - timedelta(days=8),
            created_at=now - timedelta(days=8),
        )
        session.add_all([live, expired])
        await session.flush()
        live_id, expired_id = live.id, expired.id
        await session.commit()

    # An operator signature covers the method and the path it was made for (#31), so each
    # read is signed for its own archive.
    live_path, expired_path = f"{EXPORTS}/{live_id}", f"{EXPORTS}/{expired_id}"
    fetched = await internal.get(
        live_path,
        headers={ADMIN_SIGNATURE_HEADER: admin_signature(b"", method="GET", target=live_path)},
    )
    gone = await internal.get(
        expired_path,
        headers={ADMIN_SIGNATURE_HEADER: admin_signature(b"", method="GET", target=expired_path)},
    )

    assert (
        fetched.json()["download_url"] == "https://object-storage.invalid/account-export/live.zip"
    )
    assert gone.json()["download_url"] is None
    assert asked == ["account-export/live.zip"]


async def test_an_unknown_export_is_not_found(internal: httpx2.AsyncClient) -> None:
    unknown = f"{EXPORTS}/{uuid.uuid4()}"
    assert (
        await internal.get(
            unknown,
            headers={ADMIN_SIGNATURE_HEADER: admin_signature(b"", method="GET", target=unknown)},
        )
    ).status_code == 404


async def test_a_signed_read_of_one_export_cannot_read_another(
    internal: httpx2.AsyncClient,
) -> None:
    """The export's id is in its path, so a signature over the body alone — empty, on a GET —
    was a read of any export for the rest of its window. The target is signed now
    (`eulen.security.signed_requests`)."""
    signed_for = f"{EXPORTS}/{uuid.uuid4()}"
    headers = {ADMIN_SIGNATURE_HEADER: admin_signature(b"", method="GET", target=signed_for)}

    replayed = await internal.get(f"{EXPORTS}/{uuid.uuid4()}", headers=headers)

    assert replayed.status_code == 401


def test_the_default_reconciliation_window_is_yesterday() -> None:
    """Exported so the contract test double and the reconciliation harness agree on what
    "yesterday" means without either of them choosing."""
    from eulen.analytics.router import default_window

    since, until = default_window(datetime(2026, 9, 7, 3, 30, tzinfo=UTC))

    assert since == datetime(2026, 9, 6, tzinfo=UTC)
    assert until == datetime(2026, 9, 7, tzinfo=UTC)


def test_a_cursor_round_trips_and_a_foreign_one_does_not() -> None:
    """Opaque on purpose: a cursor a caller can construct is a cursor a caller will
    construct, and then its encoding is API surface. What the route must still read off it
    is the axis — so it rides inside the token, and a token from before it did decodes as
    an occurred cursor, which is what every cursor then was."""
    from eulen.analytics.router import Axis, Cursor

    occurred = Cursor(at=datetime(2026, 9, 6, 12, tzinfo=UTC), event_id="e-1", axis=Axis.OCCURRED)
    recorded = Cursor(at=datetime(2026, 9, 6, 12, tzinfo=UTC), event_id="e-1", axis=Axis.RECORDED)

    assert Cursor.decode(occurred.encode()) == occurred
    assert Cursor.decode(recorded.encode()) == recorded
    assert occurred.encode() != recorded.encode()
    legacy = base64.urlsafe_b64encode(b"2026-09-06T12:00:00+00:00|e-1").decode("ascii")
    assert Cursor.decode(legacy) == occurred
    assert Cursor.decode("!!!not-base64!!!") is None
    assert Cursor.decode("") is None
    # Tagged but not parseable: a broken instant, a missing instant, an empty id, and an
    # unknown tag — none of them may be leniently accepted as a position.
    for broken in (
        base64.urlsafe_b64encode(b"o|junk|x").decode("ascii"),
        base64.urlsafe_b64encode(b"o|x").decode("ascii"),
        base64.urlsafe_b64encode(b"r|2026-09-06T12:00:00+00:00|").decode("ascii"),
        base64.urlsafe_b64encode(b"x|2026-09-06T12:00:00+00:00|e-1").decode("ascii"),
    ):
        assert Cursor.decode(broken) is None


# ------------------------------------------------------------- the recorded axis ---


async def test_the_recorded_axis_reads_the_rows_a_swept_occurrence_window_misses(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """The gap this axis closes, asserted both ways (§23.4).

    An event that occurred on the 1st but was recorded on the 5th — a backlog caught up
    late — is invisible to the 5th's `since`/`until` sweep for ever, because that sweep
    filters on when the event happened. The recorded axis finds it, because it filters on
    when Eulen recorded it. The 1st's occurrence sweep still finds it too: the old axis
    keeps exactly the semantics it had.
    """
    stored = await queue_events(internal_app, 1)
    await stamp_recorded_at(internal_app, datetime(2026, 9, 5, 12, tzinfo=UTC), stored)

    on_record = (await internal.get(reading_recorded(), headers=_signed_recorded())).json()[
        "events"
    ]
    swept = (
        await internal.get(
            reading(since="2026-09-05T00:00:00Z", until="2026-09-06T00:00:00Z"),
            headers=_signed_reading(since="2026-09-05T00:00:00Z", until="2026-09-06T00:00:00Z"),
        )
    ).json()["events"]
    on_occurrence = (await internal.get(reading(), headers=_signed_reading())).json()["events"]

    assert on_record == stored
    assert swept == []
    assert on_occurrence == stored


async def test_the_recorded_window_includes_its_lower_bound_and_excludes_its_upper(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """`recorded_since` includes the instant it names and `recorded_until` excludes it,
    exactly as `since`/`until` always have.

    The half-open pair is what lets a sweep advance its window to its old upper bound
    without repeating or dropping the boundary row — and the inclusive lower bound is
    what keeps that boundary row, which is the one a regression drops first.
    """
    stored = await queue_events(internal_app, 2)
    # One row at each edge: exactly `recorded_since`, and exactly `recorded_until`.
    await stamp_recorded_at(internal_app, datetime(2026, 9, 5, tzinfo=UTC), [stored[0]])
    await stamp_recorded_at(internal_app, datetime(2026, 9, 6, tzinfo=UTC), [stored[1]])

    response = await internal.get(reading_recorded(), headers=_signed_recorded())

    assert response.json()["events"] == [stored[0]]


async def test_a_created_at_tie_across_a_page_boundary_skips_nothing(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """Events can share a recorded instant — two inserts landing in one microsecond — and
    that tie is what `(created_at, event_id)` exists to break. A page boundary inside the tie
    must neither drop a row nor repeat one."""
    stored = await queue_events(internal_app, 5)
    # A collision is too rare to wait for, so the shared instant is made explicit.
    await stamp_recorded_at(internal_app, datetime(2026, 9, 5, 12, tzinfo=UTC), stored)

    first = (
        await internal.get(reading_recorded(limit="2"), headers=_signed_recorded(limit="2"))
    ).json()
    assert first["next_cursor"] is not None
    second = (
        await internal.get(
            reading_recorded(limit="2", cursor=first["next_cursor"]),
            headers=_signed_recorded(limit="2", cursor=first["next_cursor"]),
        )
    ).json()
    assert second["next_cursor"] is not None
    third = (
        await internal.get(
            reading_recorded(limit="2", cursor=second["next_cursor"]),
            headers=_signed_recorded(limit="2", cursor=second["next_cursor"]),
        )
    ).json()

    walked = [event["event_id"] for event in first["events"] + second["events"] + third["events"]]
    assert sorted(walked) == sorted(str(event["event_id"]) for event in stored)
    assert len(walked) == len(set(walked))
    assert third["next_cursor"] is None


async def test_the_recorded_cursor_pages_over_distinct_instants(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """The recorded walk over rows recorded at separate instants: the ordinary case, and
    the one the sweep runs all night."""
    stored = await queue_events(internal_app, 5)
    for index, payload in enumerate(stored):
        await stamp_recorded_at(
            internal_app, datetime(2026, 9, 5, 12, tzinfo=UTC) + timedelta(seconds=index), [payload]
        )

    first = (
        await internal.get(reading_recorded(limit="2"), headers=_signed_recorded(limit="2"))
    ).json()
    assert first["next_cursor"] is not None
    second = (
        await internal.get(
            reading_recorded(limit="2", cursor=first["next_cursor"]),
            headers=_signed_recorded(limit="2", cursor=first["next_cursor"]),
        )
    ).json()
    assert second["next_cursor"] is not None
    third = (
        await internal.get(
            reading_recorded(limit="2", cursor=second["next_cursor"]),
            headers=_signed_recorded(limit="2", cursor=second["next_cursor"]),
        )
    ).json()

    walked = first["events"] + second["events"] + third["events"]
    assert walked == stored
    assert third["next_cursor"] is None


async def test_a_read_with_no_time_pair_is_a_validation_error(
    internal: httpx2.AsyncClient,
) -> None:
    """Exactly one pair names the axis; none names no axis, and the read must not guess."""
    url = httpx2.URL(EVENTS)
    response = await internal.get(url, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=url)})

    assert response.status_code == 422


async def test_an_unsigned_caller_is_refused_before_it_can_learn_the_parameter_shape(
    internal: httpx2.AsyncClient,
) -> None:
    """Auth resolves before validation, so a request with no pair at all still earns
    `401` — never the `422` that would describe the parameters to a caller with no
    credential (§23.4)."""
    assert (await internal.get(EVENTS)).status_code == 401


async def test_a_half_stated_time_pair_is_a_validation_error(
    internal: httpx2.AsyncClient,
) -> None:
    """Half a pair is half a request — on either axis, and however it is halved."""
    for shape in (
        {"since": "2026-08-31T00:00:00Z"},
        {"until": "2026-09-02T00:00:00Z"},
        {"recorded_since": "2026-09-05T00:00:00Z"},
        {"recorded_until": "2026-09-06T00:00:00Z"},
        # One of each is still not one complete pair — on either crossing.
        {"since": "2026-08-31T00:00:00Z", "recorded_since": "2026-09-05T00:00:00Z"},
        {"since": "2026-08-31T00:00:00Z", "recorded_until": "2026-09-06T00:00:00Z"},
        {"until": "2026-09-02T00:00:00Z", "recorded_since": "2026-09-05T00:00:00Z"},
        {"until": "2026-09-02T00:00:00Z", "recorded_until": "2026-09-06T00:00:00Z"},
    ):
        url = httpx2.URL(EVENTS, params=shape)
        response = await internal.get(
            url, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=url)}
        )

        assert response.status_code == 422, shape


async def test_both_time_pairs_at_once_are_a_validation_error(
    internal: httpx2.AsyncClient,
) -> None:
    """Two pairs is a request nobody can answer without guessing which axis was meant —
    and the refusal must not stop either pair working alone."""
    both = httpx2.URL(EVENTS, params={**window(), **recorded_window()})
    refused = await internal.get(both, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=both)})

    occurred = await internal.get(reading(), headers=_signed_reading())
    recorded = await internal.get(reading_recorded(), headers=_signed_recorded())

    assert refused.status_code == 422
    assert occurred.status_code == 200
    assert recorded.status_code == 200


async def test_a_cursor_never_walks_the_other_axis(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """A cursor resumed on the wrong axis would be a silently misread page — the rows
    after it on that axis are the wrong rows. Refusing is the honest answer (§23.4)."""
    stored = await queue_events(internal_app, 4)
    await stamp_recorded_at(internal_app, datetime(2026, 9, 5, 12, tzinfo=UTC), stored)

    on_occurrence = (
        await internal.get(reading(limit="2"), headers=_signed_reading(limit="2"))
    ).json()
    on_record = (
        await internal.get(reading_recorded(limit="2"), headers=_signed_recorded(limit="2"))
    ).json()
    assert on_occurrence["next_cursor"] is not None
    assert on_record["next_cursor"] is not None

    recorded_walk = await internal.get(
        reading_recorded(cursor=on_occurrence["next_cursor"]),
        headers=_signed_recorded(cursor=on_occurrence["next_cursor"]),
    )
    occurred_walk = await internal.get(
        reading(cursor=on_record["next_cursor"]),
        headers=_signed_reading(cursor=on_record["next_cursor"]),
    )

    assert recorded_walk.status_code == 422
    assert occurred_walk.status_code == 422


async def test_a_cursor_from_before_the_axes_still_resumes_an_occurred_walk(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """A walk that predates this change keeps walking: an untagged token is an
    occurred-axis cursor, because that was the only axis there was. On the recorded axis
    it is refused like any other foreign cursor — a walk cannot switch axes by accident."""
    stored = await queue_events(internal_app, 3)
    # The cursor the previous encoding produced: `occurred_at|event_id`, untagged.
    legacy = base64.urlsafe_b64encode(
        f"{stored[1]['occurred_at']}|{stored[1]['event_id']}".encode()
    ).decode("ascii")

    resumed = await internal.get(
        reading(cursor=legacy, limit="2"), headers=_signed_reading(cursor=legacy, limit="2")
    )
    refused = await internal.get(
        reading_recorded(cursor=legacy), headers=_signed_recorded(cursor=legacy)
    )

    assert resumed.json()["events"] == [stored[2]]
    assert refused.status_code == 422


# -------------------------------------------- what Track A's real client sends ---

# The literal request targets `aimware.reporting.eulen_client` builds, captured from Track A's
# own `_request_page` at aimware-backend 50a8a79 (2026-10-26) rather than composed here. A
# request built by this suite's helpers proves the route accepts what the suite writes; these
# prove it accepts what the other repository writes — its parameter order, its `%3A` colons and
# `%3D` cursor padding, its microsecond bounds, and its fixed `limit=500`.
TRACK_A_FIRST_PAGE = (
    "/internal/v1/events?recorded_since=2026-09-01T00%3A00%3A00Z"
    "&recorded_until=2026-09-02T00%3A00%3A00Z&limit=500"
)
TRACK_A_MICROSECOND_BOUNDS = (
    "/internal/v1/events?recorded_since=2026-09-01T00%3A00%3A00.000005Z"
    "&recorded_until=2026-09-02T23%3A59%3A59.999999Z&limit=500"
)


def as_track_a_sends(target: str) -> tuple[httpx2.URL, dict[str, str]]:
    """The URL and signature for `target` exactly as Track A's client would send them.

    Asserts the bytes `httpx2` will put on the wire are Track A's, because a client that
    re-encoded the query would sign and send something Track A never did.
    """
    url = httpx2.URL(target)
    assert url.raw_path.decode("ascii") == target
    return url, {SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=url)}


async def test_track_as_first_page_request_is_served_on_the_recorded_axis(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """Track A's literal first page: a row recorded exactly at `recorded_since` is in, a row
    at `recorded_until` is out, and the order is the recorded one — through the database."""
    stored = await queue_events(internal_app, 3)
    await stamp_recorded_at(internal_app, datetime(2026, 9, 1, tzinfo=UTC), [stored[0]])
    await stamp_recorded_at(internal_app, datetime(2026, 9, 1, 12, tzinfo=UTC), [stored[1]])
    await stamp_recorded_at(internal_app, datetime(2026, 9, 2, tzinfo=UTC), [stored[2]])

    url, headers = as_track_a_sends(TRACK_A_FIRST_PAGE)
    response = await internal.get(url, headers=headers)

    assert response.status_code == 200
    assert response.json() == {"events": [stored[0], stored[1]], "next_cursor": None}


async def test_track_as_microsecond_bounds_are_honoured_to_the_microsecond(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """Track A sends its window's bounds with microseconds, and Postgres keeps microseconds.
    A row one microsecond before `recorded_since` is out, the row at it is in, and the row at
    `recorded_until` is out while the one before it is in — so a sweep can advance its window
    to its old upper bound without repeating or dropping the boundary row."""
    stored = await queue_events(internal_app, 4)
    for payload, when in zip(
        stored,
        (
            datetime(2026, 9, 1, 0, 0, 0, 4, tzinfo=UTC),
            datetime(2026, 9, 1, 0, 0, 0, 5, tzinfo=UTC),
            datetime(2026, 9, 2, 23, 59, 59, 999998, tzinfo=UTC),
            datetime(2026, 9, 2, 23, 59, 59, 999999, tzinfo=UTC),
        ),
        strict=True,
    ):
        await stamp_recorded_at(internal_app, when, [payload])

    url, headers = as_track_a_sends(TRACK_A_MICROSECOND_BOUNDS)
    response = await internal.get(url, headers=headers)

    assert response.json()["events"] == [stored[1], stored[2]]


async def test_track_as_cursor_encoding_resumes_the_walk(
    internal: httpx2.AsyncClient, internal_app: FastAPI
) -> None:
    """Track A percent-encodes the cursor it was handed, so the `=` padding arrives as `%3D`.
    The token must decode back to the position it named, or a multi-page walk would repeat
    its first page or drop the rest."""
    stored = await queue_events(internal_app, 3)
    for index, payload in enumerate(stored):
        await stamp_recorded_at(
            internal_app, datetime(2026, 9, 1, 12, tzinfo=UTC) + timedelta(seconds=index), [payload]
        )
    walk = {"recorded_since": "2026-09-01T00:00:00Z", "recorded_until": "2026-09-02T00:00:00Z"}
    first = (
        await internal.get(
            reading_recorded(limit="2", **walk), headers=_signed_recorded(limit="2", **walk)
        )
    ).json()
    assert first["next_cursor"] is not None and first["next_cursor"].endswith("=")

    resumed_target = (
        "/internal/v1/events?recorded_since=2026-09-01T00%3A00%3A00Z"
        "&recorded_until=2026-09-02T00%3A00%3A00Z"
        f"&cursor={quote(first['next_cursor'], safe='')}&limit=500"
    )
    url, headers = as_track_a_sends(resumed_target)
    response = await internal.get(url, headers=headers)

    assert first["events"] == stored[:2]
    assert response.json() == {"events": [stored[2]], "next_cursor": None}


# ------------------------------------------- the signature covers the whole request ---


async def test_a_captured_signature_is_not_a_signature_for_another_range(
    internal: httpx2.AsyncClient, clean_windows: None
) -> None:
    """#42's defect, stated as a request: a `GET` signed for one range read any range.

    The material was §23.2's body-only form (`f"{t}."`), and a `GET` has no body, so every
    signed read was interchangeable with every other for the life of its five-minute
    tolerance. A reconciliation read discloses every event in a window Eulen emitted, so the
    captured header was a read of any month the attacker asked for.
    """
    original = reading()
    header = {SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=original)}

    altered = reading(since="2026-01-01T00:00:00Z", until="2026-02-01T00:00:00Z")
    assert (await internal.get(altered, headers=header)).status_code == 401
    # One query parameter is enough to be a different request.
    assert (await internal.get(reading(limit="1"), headers=header)).status_code == 401
    # And the request it was made for still is.
    assert (await internal.get(original, headers=header)).status_code == 200


async def test_a_captured_signature_is_not_a_signature_for_another_recorded_range(
    internal: httpx2.AsyncClient, clean_windows: None
) -> None:
    """The recorded parameters sit inside the signed target exactly as the occurred ones
    do — a captured header reads one query and no other (#42, on the new axis)."""
    original = reading_recorded()
    header = {SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=original)}

    altered = reading_recorded(
        recorded_since="2026-01-01T00:00:00Z", recorded_until="2026-02-01T00:00:00Z"
    )
    assert (await internal.get(altered, headers=header)).status_code == 401
    assert (await internal.get(reading_recorded(limit="1"), headers=header)).status_code == 401
    assert (await internal.get(original, headers=header)).status_code == 200


async def test_a_signature_made_for_another_method_is_refused(
    internal: httpx2.AsyncClient, clean_windows: None
) -> None:
    """The method is inside the material, so a header cannot be moved between verbs."""
    url = reading()
    made_for_post = {SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=url, method="POST")}

    assert (await internal.get(url, headers=made_for_post)).status_code == 401
    assert (
        await internal.get(url, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=url)})
    ).status_code == 200


async def test_a_body_signed_for_a_post_does_not_open_a_read(
    internal: httpx2.AsyncClient, clean_windows: None
) -> None:
    """§23.2's body-only form, which this endpoint used to accept, is now the wrong header."""
    issued = int(time.time())
    digest = hmac.new(
        TRACK_A_SECRET.encode("utf-8"), f"{issued}.".encode(), hashlib.sha256
    ).hexdigest()
    body_only = f"t={issued},v1={digest}"

    assert (await internal.get(reading(), headers={SIGNATURE_HEADER: body_only})).status_code == 401


# ------------------------------------------------------------- the rate limiter ---


async def test_the_read_is_refused_after_the_configured_number_in_a_minute(
    internal_app: FastAPI, internal: httpx2.AsyncClient, clean_windows: None
) -> None:
    """§23.4's "machine-only, rate-limited", and a refusal that says when to come back."""
    with_limits(internal_app, reads=2)

    assert (await internal.get(reading(), headers=_signed_reading())).status_code == 200
    assert (await internal.get(reading(), headers=_signed_reading())).status_code == 200

    refused = await internal.get(reading(), headers=_signed_reading())
    assert refused.status_code == 429
    assert refused.headers["Retry-After"].isdigit()


async def test_an_unsigned_flood_cannot_spend_the_window_a_real_caller_needs(
    internal_app: FastAPI, internal: httpx2.AsyncClient, clean_windows: None
) -> None:
    """Authentication runs first: a flood without the secret earns `401` and spends nothing.

    With the limit at one, a single unauthenticated request reaching the counter would
    refuse the legitimate caller behind it.
    """
    with_limits(internal_app, reads=1)

    for _ in range(5):
        assert (await internal.get(reading())).status_code == 401

    assert (await internal.get(reading(), headers=_signed_reading())).status_code == 200


async def test_the_export_surface_has_a_window_of_its_own(
    internal_app: FastAPI, internal: httpx2.AsyncClient, clean_windows: None
) -> None:
    """One bucket for both would let a stuck reconciliation loop spend the export allowance."""
    replaced = replace(
        analytics_of(internal_app),
        reconciliation_rate_limit_per_minute=1,
        account_export_rate_limit_per_minute=1,
    )
    setattr(internal_app.state, ANALYTICS_STATE, replaced)

    first = reading()
    assert (
        await internal.get(first, headers={SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=first)})
    ).status_code == 200
    assert (await internal.get(reading(), headers=_signed_reading())).status_code == 429

    subject = uuid.uuid4()
    listing = f"{EXPORTS}?subject_user_id={subject}"
    response = await internal.get(
        listing,
        headers={
            ADMIN_SIGNATURE_HEADER: admin_signature(b"", method="GET", target=listing),
        },
    )
    assert response.status_code == 200


async def test_a_limiter_that_cannot_run_refuses_rather_than_serving_unbounded(
    internal_app: FastAPI, internal: httpx2.AsyncClient, clean_windows: None
) -> None:
    """No limiter is no limit, unless the surface refuses (founder, 2026-10-25)."""
    setattr(internal_app.state, ANALYTICS_STATE, replace(analytics_of(internal_app), limiter=None))

    response = await internal.get(reading(), headers=_signed_reading())

    assert response.status_code == 503
    assert response.headers["Retry-After"]


async def test_an_unreachable_redis_refuses_rather_than_serving_unbounded(
    internal_app: FastAPI, internal: httpx2.AsyncClient, clean_windows: None
) -> None:
    """The real limiter over a broker that is not there — the `503`, not an exception.

    Port 1 is reserved and never served, so this fails to connect rather than reaching
    something unexpected.
    """
    settings = load_settings(Environment.TEST).model_copy(
        update={"redis_url": "redis://127.0.0.1:1/0"}
    )
    setattr(
        internal_app.state,
        ANALYTICS_STATE,
        replace(analytics_of(internal_app), limiter=RateLimiter(RedisConnection(settings))),
    )

    response = await internal.get(reading(), headers=_signed_reading())

    assert response.status_code == 503
    assert response.headers["Retry-After"]


def _signed_reading(**params: str) -> dict[str, str]:
    """A signature for the read this test is about to make."""
    url = reading(**params)
    return {SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=url)}


def _signed_recorded(**params: str) -> dict[str, str]:
    """A signature for the recorded-axis read this test is about to make."""
    url = reading_recorded(**params)
    return {SIGNATURE_HEADER: signed(TRACK_A_SECRET, url=url)}
