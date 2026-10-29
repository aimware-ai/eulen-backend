"""The two machine-only surfaces of §23.4 and §25.4.

**`GET /internal/v1/events` is Track A's reconciliation counterpart** (§23.4, §32.64).
Track A runs a nightly job against Eulen's own API as a resilience backstop for missed
deliveries, and this returns **the outbox envelopes verbatim** for a time range. Verbatim
is the whole requirement: reconciliation compares envelopes, so a differently-shaped
summary is a source that cannot be reconciled against. Nothing here maps, renames or
filters a field — `sender.envelopes` is one line for exactly that reason.

**The read takes exactly one time pair, and the pair names the axis.** `since`/`until`
reads `occurred_at` — when the state change happened. `recorded_since`/`recorded_until`
reads `created_at` — when the row was recorded, which is the axis the reconciliation sweep
needs: a late-inserted event whose occurrence predates a window already swept is invisible
to `occurred_at` for that window forever. Both axes filter, order and page on
`(column, event_id)`, a cursor carries its axis and is refused on the other, and
`read_events`' docstring records what "recorded" means and the bound the database enforces
on it — insertion time, and the recording transaction's timeouts keep a row from committing
more than a fixed bound after it, so a client that re-reads a longer overlap than that cannot
miss a row.

**`POST /internal/v1/exports/accounts` is §25.4's platform-side export** (§32.69).
Internal-only, service-authenticated, audited before it runs, and not part of the `/v1`
surface at all. It is never reachable with a student JWT because it is not on the surface
a student JWT authenticates against.

**Two surfaces, two credentials, and that separation is deliberate.** The reconciliation
endpoint is authenticated by the **same shared secret** §23.2 signs the feed with, because
its counterparty is Track A. The export is authenticated by `ADMIN_API_SECRET`, the
operator credential §19.6's provisioning surface already uses, because its counterparty is
an Aimware operator. Sharing one secret would hand Track A the ability to assemble a
student's complete record.

**Both are signed requests rather than bearer tokens**, and both sign the whole request:
`f"{t}.{METHOD} {target}." + raw body bytes` (`eulen.security.signed_requests`), where
`target` is the path and its raw query string. §23.4 is explicit — "as a signed request, not
a bearer token in a query string".

**The reconciliation read signs the whole request too** (founder, 2026-10-25). It used
§23.2's body-only material, and a `GET` has no body: the material was `f"{t}."`, so any
signed read was a valid read of *any* range for the rest of its five-minute tolerance. The
same capture now gets one request. This is a deliberate, coordinated change to what Track A's
client must sign — `EULEN_BACKEND_ARCHITECTURE.md` §23.4 records it as decided, and the two
sides ship together; there is no window in which the body-only form is accepted.

**Absent secret means unavailable, never open** (§32.44, §21.1). A deployment with no
Track A secret refuses every reconciliation read; a deployment with no admin secret
refuses every export.

**Rate-limited, per credential and per surface** (§23.4). These are machine surfaces with no
student behind them, so the limit is generous and exists to bound a stuck client rather than
to shape traffic. The counter is `eulen.security.ratelimit.RateLimiter`'s — Redis-backed and
atomic, so two replicas cannot each admit the same allowance — and a limiter that cannot run
refuses with `503` rather than serving unbounded.
"""

from __future__ import annotations

import base64
import binascii
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import literal, select, tuple_

from eulen.accounts import errors
from eulen.accounts.events.outbox import OutboundEvent
from eulen.analytics import account_export
from eulen.analytics.models import AccountExport, AccountExportStatus
from eulen.analytics.runtime import AnalyticsRuntime, runtime_of
from eulen.analytics.sender import envelopes
from eulen.analytics.signing import SIGNATURE_HEADER
from eulen.data.redis import BROKER_UNAVAILABLE, RedisNotConfiguredError
from eulen.security.signed_requests import (
    OPERATOR_SIGNATURE_HEADER,
    request_target,
    verify_operator,
)

logger = logging.getLogger(__name__)

LIMITER_UNAVAILABLE: Final[tuple[type[Exception], ...]] = (
    *BROKER_UNAVAILABLE,
    RedisNotConfiguredError,
)
"""What "the limiter cannot run" is: a broker that is unreachable, or one this deployment never
configured. Both refuse (§32.44, §21.1) rather than serving the surface unbounded."""

router = APIRouter(prefix="/internal/v1", tags=["internal"], include_in_schema=False)

ADMIN_SIGNATURE_HEADER: Final = OPERATOR_SIGNATURE_HEADER
"""§19.6's operator header, reused rather than a third one invented (§25.4)."""

RUN_ACCOUNT_EXPORT: Final = "run_account_export"
"""The ARQ job the export surface dispatches."""

MAX_PAGE: Final = 500
DEFAULT_PAGE: Final = 200
"""How many envelopes one reconciliation page returns.

Bounded because a nightly reconciliation over a busy month is otherwise one response
holding every event Eulen has ever emitted, and §26.3 makes pagination cursor-based
everywhere for exactly that reason.
"""


async def _body(request: Request) -> bytes:
    """The raw request bytes the signature covers.

    Empty for a `GET`, which is why the method and target are signed beside it: the body
    alone identifies nothing (`signed_requests`).
    """
    return await request.body()


async def _count_against_the_limit(
    runtime: AnalyticsRuntime, *, identity: str, surface: str, limit: int
) -> None:
    """Count one request against `surface`'s per-minute window, or refuse it (§23.4).

    **Authentication runs first**, so a caller with no credential spends no allowance and
    learns nothing from a `429` it cannot earn — and a flood of unsigned requests cannot
    exhaust the window a legitimate caller shares.

    **A limiter that cannot run refuses.** Redis being unreachable — or unconfigured, which a
    local checkout is — is a reason to stop limiting, and a surface that stops limiting when its
    control is down is a surface with no limit (§32.44, §21.1). `503` with `Retry-After` is the
    honest answer: Track A's reconciliation is nightly and retried, and a backstop that is
    briefly unavailable is not a backstop that has been bypassed.
    """
    limiter = runtime.limiter
    if limiter is None:
        raise _unavailable()
    try:
        decision = await limiter.check(
            "analytics",
            identity,
            surface,
            limit=limit,
            window=timedelta(minutes=1),
            # The surface is what an operator needs to read; the credential is not logged with
            # it, so the line says *which* surface was hammered rather than *who* hammered it.
            label=f"analytics:{surface}",
        )
    except LIMITER_UNAVAILABLE:
        logger.warning("Internal rate limiter unavailable; refusing", exc_info=True)
        raise _unavailable() from None
    if not decision.allowed:
        raise errors.rate_limited(decision.retry_after_seconds)


def _unavailable() -> HTTPException:
    """The refusal a running limiter would have produced, for one that cannot run."""
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, headers={"Retry-After": "5"}
    )


async def require_track_a(
    request: Request,
    signature: Annotated[str | None, Header(alias=SIGNATURE_HEADER)] = None,
) -> None:
    """Refuse anything not signed with Track A's shared secret over this exact request (§23.4).

    A **dependency**, so it resolves before FastAPI validates query parameters — an
    unsigned caller learns nothing about the endpoint's shape from a `422`.

    The signed material is the method, the path and its raw query, then the body
    (`signed_requests.verify_operator`). Body-only material would leave `GET
    /internal/v1/events?since=…` signatures interchangeable: a captured header, valid for
    five minutes, read any range a caller asked for.
    """
    runtime = runtime_of(request)
    if not verify_operator(
        runtime.track_a_secret,
        signature,
        method=request.method,
        target=request_target(request),
        body=await _body(request),
    ):
        logger.warning("Reconciliation request refused")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    await _count_against_the_limit(
        runtime,
        identity="track_a",
        surface="reconciliation",
        limit=runtime.reconciliation_rate_limit_per_minute,
    )


async def require_operator(
    request: Request,
    signature: Annotated[str | None, Header(alias=ADMIN_SIGNATURE_HEADER)] = None,
) -> None:
    """Refuse anything not signed with the operator secret (§25.4), over this exact
    request — method, path and query, and body (`eulen.security.signed_requests`). The
    export's id is in its path, so a signature over the body alone was a read of any
    export for the rest of its window."""
    runtime = runtime_of(request)
    if not verify_operator(
        runtime.admin_secret,
        signature,
        method=request.method,
        target=request_target(request),
        body=await _body(request),
    ):
        logger.warning("Account-export request refused")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    await _count_against_the_limit(
        runtime,
        identity="operator",
        surface="account_export",
        limit=runtime.account_export_rate_limit_per_minute,
    )


TrackARequest = Depends(require_track_a)
OperatorRequest = Depends(require_operator)


# ----------------------------------------------------------------- reconciliation ---


class Axis(StrEnum):
    """Which time axis a reconciliation read filters, orders and pages on.

    Two axes, because `occurred_at` alone cannot answer "what has Eulen recorded since this
    sweep" — a late-inserted event whose occurrence predates a swept window is invisible to
    that window forever (§23.4).
    """

    OCCURRED = "o"
    """`occurred_at` — when the state change happened (`since`/`until`)."""

    RECORDED = "r"
    """`created_at` — when the row was recorded (`recorded_since`/`recorded_until`)."""


@dataclass(frozen=True, slots=True)
class Cursor:
    """Where a reconciliation page resumes, and on which axis.

    `(at, event_id)` rather than `at` alone: two events can share an instant, and a cursor on
    the instant alone would either skip one or return it twice depending on which side of the
    comparison it fell.

    **The axis rides inside the token** (`o|…` / `r|…`), so a walk can never be resumed on
    the wrong axis by accident — the route refuses a cursor on any axis but its own, and a
    token from before cursors carried an axis is an occurred-axis cursor: that was the only
    axis there was.
    """

    at: datetime
    event_id: str
    axis: Axis

    def encode(self) -> str:
        raw = f"{self.axis.value}|{self.at.isoformat()}|{self.event_id}".encode()
        return base64.urlsafe_b64encode(raw).decode("ascii")

    @staticmethod
    def decode(value: str) -> Cursor | None:
        """Parse a cursor, or `None` where it is not one this endpoint produced.

        `None` rather than an exception: a malformed cursor is a client bug, and the
        honest response is a validation error at the route rather than a 500 from a
        decoder.
        """
        try:
            raw = base64.urlsafe_b64decode(value.encode("ascii")).decode("utf-8")
            head, _, rest = raw.partition("|")
            if head in (Axis.OCCURRED.value, Axis.RECORDED.value):
                instant, _, identifier = rest.partition("|")
                axis = Axis(head)
            else:
                # An untagged token predates the axes, and an occurred-axis cursor is the
                # only thing it can be — so a walk that predates this change keeps walking.
                instant, identifier = head, rest
                axis = Axis.OCCURRED
            if not identifier:
                return None
            return Cursor(at=datetime.fromisoformat(instant), event_id=identifier, axis=axis)
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None


class EventPage(BaseModel):
    """One page of outbox envelopes (§23.4)."""

    model_config = ConfigDict(frozen=True)

    events: list[dict[str, Any]]
    """The stored envelopes, **verbatim**. Never reshaped — see the module docstring."""

    next_cursor: str | None
    """Opaque, and opaque on purpose: a cursor a caller can construct is a cursor a caller
    will construct, and then its encoding is API surface."""


@router.get("/events", summary="Outbox envelopes for reconciliation", dependencies=[TrackARequest])
async def read_events(
    request: Request,
    since: datetime | None = None,
    until: datetime | None = None,
    recorded_since: datetime | None = None,
    recorded_until: datetime | None = None,
    cursor: str | None = None,
    limit: int = Query(default=DEFAULT_PAGE, ge=1, le=MAX_PAGE),
) -> EventPage:
    """§23.4's reconciliation read: every envelope in a time range, in order.

    **Every event, whatever its delivery status.** A reconciliation asks "what should Track
    A have received", and an endpoint that returned only the rows Eulen believes it
    delivered would agree with Eulen's own bookkeeping by construction — which is exactly
    the failure a backstop exists to catch.

    **Exactly one complete time pair, and it names the axis.** `(since, until)` filters on
    `occurred_at` — when the state change happened. `(recorded_since, recorded_until)`
    filters on `created_at` — when the row was recorded. Half-open on the upper bound, as
    `until` always was. A partial pair is half a request, and both pairs at once is a
    request nobody can answer without guessing which axis the caller meant, so either is
    `422` — as is a read with no pair at all.

    **The recorded axis exists because `occurred_at` cannot see backwards.** An event whose
    occurrence predates a window that has already been swept — a backlog caught up late, a
    retry that landed after the sweep — is invisible to `since`/`until` for that window
    forever: the sweep has moved on. `recorded_since`/`recorded_until` finds it, because it
    asks when Eulen *recorded* the event rather than when the event happened. Both axes
    filter, order and page on `(column, event_id)`: two events can share an instant (a
    microsecond on the recorded axis, whatever the writer passed on the occurred one), so
    `event_id` is the tie-break that keeps a page boundary from dropping one.

    **What "recorded" means, and what the database guarantees about it.** `created_at` is
    `clock_timestamp()`: the instant the `INSERT` ran, not the instant its transaction began,
    so time a transaction spent before recording its event cannot age the row. A row can still
    become visible after the instant it carries — by the time between its insert and its
    commit — so `Outbox.record` bounds the rest of the recording transaction with Postgres's
    own timeouts (`RECORDING_TRANSACTION_BOUND`, 300 s), failing the event and the state change
    it announces together. On Postgres 17+ `transaction_timeout` makes every row visible no
    later than `created_at` + 300 s + commit latency, and **a client whose next sweep starts
    further behind the last one's upper bound than that, plus the clock skew between it and
    the database, cannot miss a row** (Track A re-reads an hour). It dedupes on `event_id`,
    because that overlap returns rows twice. Left over: commit latency, that skew, and — before
    Postgres 17, where only the statement and idle timeouts exist — a transaction that runs
    short statements for longer than the re-read after recording, which no writer does.

    **A cursor carries its axis** and is refused on the other: a walk resumed on the wrong
    axis would be a silently misread page, which is worse than a `422`.
    """
    runtime = runtime_of(request)
    if (
        since is not None
        and until is not None
        and recorded_since is None
        and recorded_until is None
    ):
        axis, low, high = Axis.OCCURRED, since, until
    elif (
        recorded_since is not None
        and recorded_until is not None
        and since is None
        and until is None
    ):
        axis, low, high = Axis.RECORDED, recorded_since, recorded_until
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "Provide exactly one complete time pair: "
                "(since, until) or (recorded_since, recorded_until)."
            ),
        )

    parsed = Cursor.decode(cursor) if cursor is not None else None
    if cursor is not None and parsed is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Malformed cursor."
        )
    if parsed is not None and parsed.axis is not axis:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Cursor belongs to the other time axis.",
        )

    column = OutboundEvent.occurred_at if axis is Axis.OCCURRED else OutboundEvent.created_at
    statement = (
        select(OutboundEvent)
        .where(column >= low)
        .where(column < high)
        .order_by(column, OutboundEvent.event_id)
        .limit(limit)
    )
    if parsed is not None:
        # A row-value comparison, which Postgres supports natively and which is the only
        # correct way to resume a two-column ordering: `at > x OR (at = x AND event_id >
        # y)` is the same predicate written out, and the version people write by hand is
        # the one that drops a row on the boundary.
        statement = statement.where(
            tuple_(column, OutboundEvent.event_id)
            > tuple_(literal(parsed.at), literal(parsed.event_id))
        )

    async with runtime.database.session() as session:
        rows = list((await session.execute(statement)).scalars().all())
        page = envelopes(rows)
        last = (
            Cursor(
                at=rows[-1].occurred_at if axis is Axis.OCCURRED else rows[-1].created_at,
                event_id=rows[-1].event_id,
                axis=axis,
            ).encode()
            if len(rows) == limit
            else None
        )
    return EventPage(events=page, next_cursor=last)


# ---------------------------------------------------------------- account export ---


class ExportRequest(BaseModel):
    """Ask for one account's complete record (§25.4)."""

    model_config = ConfigDict(extra="forbid")

    subject_user_id: uuid.UUID
    requested_by: str = Field(min_length=1, max_length=200)
    """Who is running this. Required, because "who ran it" is one of the four things
    §25.4's audit row exists to record."""

    reason: str = Field(min_length=1, max_length=1_000)
    """Why. Also required, and for the stronger reason: a purpose nobody has to state is a
    purpose nobody states, and §25.4 names the control "Purpose and audit"."""


class ExportResponse(BaseModel):
    """One export's audit row, and its artifact once there is one."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    subject_user_id: uuid.UUID
    status: AccountExportStatus
    requested_by: str
    reason: str
    subject_deleted: bool
    """§25.4's fifth control, surfaced: a soft-deleted account is exported and **flagged**,
    because omitting it would misrepresent the record and including it unmarked would
    misrepresent its status."""

    download_url: str | None
    """A short-lived presigned URL, or `None` until the archive exists (§4.3).

    Deleted after seven days by the bucket's own lifecycle rule, after which this is
    `None` again on a row that still says `ready` — which is the honest state: the export
    happened, and its artifact has expired. The last hour of that window is `None` too
    (`account_export.EXPIRY_MARGIN`), because a link issued then can be dead by the time
    it is clicked — the same margin the student export surface applies to `exp/`.
    """

    created_at: datetime
    completed_at: datetime | None
    error_reason: str | None


async def _response(runtime: AnalyticsRuntime, row: AccountExport) -> ExportResponse:
    url: str | None = None
    if (
        row.storage_key is not None
        and runtime.storage.is_configured()
        and not account_export.is_expired(row, datetime.now(UTC))
    ):
        url = await runtime.storage.presigned_read_url(row.storage_key)
    return ExportResponse(
        id=row.id,
        subject_user_id=row.subject_user_id,
        status=row.status,
        requested_by=row.requested_by,
        reason=row.reason,
        subject_deleted=row.subject_deleted,
        download_url=url,
        created_at=row.created_at,
        completed_at=row.completed_at,
        error_reason=row.error_reason,
    )


@router.post(
    "/exports/accounts",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Assemble one account's complete record",
    dependencies=[OperatorRequest],
)
async def request_account_export(request: Request, body: ExportRequest) -> ExportResponse:
    """§25.4's export, requested. **The audit row is committed before anything runs.**

    That ordering is the control, not an implementation detail: an export that was
    requested and then crashed, was cancelled, or was quietly abandoned still leaves a
    trace of who asked and why. `202` rather than `200` because the archive is assembled
    asynchronously — a complete account record is not a request-time operation.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        row = await account_export.request(
            session,
            subject_user_id=body.subject_user_id,
            requested_by=body.requested_by,
            reason=body.reason,
        )
        response = await _response(runtime, row)
        export_id = row.id

    # An unreachable broker leaves the audit row at `requested`, which is exactly what that
    # state means. The alternative -- assembling a complete account record inside a request
    # handler -- is the one thing this endpoint must not do. That holds whether the broker
    # was never reached at startup or fails on this dispatch, so both answer the same way.
    dispatched = False
    if runtime.queue is not None and runtime.queue_of is not None:
        try:
            await runtime.queue.enqueue_job(
                RUN_ACCOUNT_EXPORT, str(export_id), _queue_name=runtime.queue_of(RUN_ACCOUNT_EXPORT)
            )
            dispatched = True
        except BROKER_UNAVAILABLE:
            pass
    if not dispatched:
        logger.warning(
            "Account export queued nowhere; no broker is reachable",
            extra={"account_export_id": str(export_id)},
        )
    return response


@router.get(
    "/exports/accounts/{export_id}",
    summary="One account export's status",
    dependencies=[OperatorRequest],
)
async def read_account_export(request: Request, export_id: uuid.UUID) -> ExportResponse:
    """Status, and a short-lived download URL once the archive exists (§25.4, §4.3)."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        row = await session.get(AccountExport, export_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        response = await _response(runtime, row)
    return response


@router.get(
    "/exports/accounts",
    summary="The account-export audit trail",
    dependencies=[OperatorRequest],
)
async def list_account_exports(
    request: Request,
    subject_user_id: uuid.UUID | None = None,
    limit: int = Query(default=50, ge=1, le=MAX_PAGE),
) -> list[ExportResponse]:
    """Who assembled a complete record of whom, and why (§25.4).

    The reason the audit row is worth having. It is a question somebody eventually asks,
    and it must be answerable without reading a log archive that has since rotated.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        rows = await account_export.listing(session, subject_user_id=subject_user_id, limit=limit)
        responses = [await _response(runtime, row) for row in rows]
    return responses


def default_window(now: datetime) -> tuple[datetime, datetime]:
    """The day Track A's nightly reconciliation would ask for.

    Exported so the contract test double and the reconciliation harness agree on what
    "yesterday" means without either of them choosing.
    """
    end = datetime.combine(now.date(), datetime.min.time(), tzinfo=UTC)
    return end - timedelta(days=1), end


__all__ = [
    "ADMIN_SIGNATURE_HEADER",
    "RUN_ACCOUNT_EXPORT",
    "Axis",
    "Cursor",
    "default_window",
    "router",
]
