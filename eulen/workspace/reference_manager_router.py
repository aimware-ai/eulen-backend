"""§26.2's reference-manager routes (§16.1, §32.53): connecting Zotero or Mendeley,
triggering a sync, and importing an EndNote file export.

**The `state` parameter is bound to the initiating browser, not only to a user id.**
Redis alone answers "who called `/connect`", which is not the same question as "is the
browser now hitting `/callback` the same one that called `/connect`" — and collapsing the
two is the classic OAuth account-linking CSRF: an attacker can start their own `/connect`,
send the resulting *authorize* URL (not the callback) to a victim, and if the victim
completes Zotero's or Mendeley's own consent screen with their own account, the vendor's
callback carries a verifier/code for the *victim's* library — which this backend would
then attach to the *attacker's* Eulen account, purely from Redis's say-so. An HttpOnly,
`SameSite=Lax` cookie set at `/connect` time closes this: `SameSite=Lax` still allows the
cookie on the top-level `GET` redirect back from the vendor (unlike `Strict`, which would
drop it), but a link an attacker merely sends the victim carries no cookie at all, so the
callback's cookie-vs-query-state check fails for anyone who did not themselves start the
flow in that same browser.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import NoReturn

import httpx2
from fastapi import APIRouter, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from eulen.accounts import errors
from eulen.accounts.dependencies import PrincipalDep, enforce_workload_limit
from eulen.data.objects import StoragePrefix, named_key
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.security.secretbox import SecretBoxError
from eulen.workspace.jobs import import_mendeley, import_reference_file, import_zotero
from eulen.workspace.models import ReferenceManagerVendor
from eulen.workspace.reference_manager import connections, mendeley, zotero
from eulen.workspace.runtime import WorkspaceRuntime, runtime_of

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["reference-manager"])

_STATE_TTL = timedelta(minutes=10)
_MAX_FILE_BYTES = 20_000_000

_ZOTERO_STATE_COOKIE = "eulen_oauth_state_zotero"
_MENDELEY_STATE_COOKIE = "eulen_oauth_state_mendeley"


def _set_state_cookie(response: Response, name: str, state: str) -> None:
    response.set_cookie(
        name,
        state,
        max_age=int(_STATE_TTL.total_seconds()),
        httponly=True,
        secure=True,
        samesite="lax",
        path="/v1/reference-managers",
    )


class StateMismatchError(ValueError):
    """The callback's `state` query parameter does not match the cookie set at
    `/connect` time — either a forged callback URL or a genuinely expired/absent
    session, and this module does not distinguish the two (§21.2)."""


def _verify_state_cookie(request: Request, cookie_name: str, state: str) -> None:
    """Refuse unless this browser's cookie equals the callback's `state`, in constant time.

    Compared as **bytes**: `secrets.compare_digest` refuses a `str` carrying a non-ASCII
    character, and `state` arrives from a query parameter — so `?state=é` raised a `TypeError`
    the exception handler did not catch, answering an unauthenticated `500` instead of the
    `not_found` a mismatched state earns (§21.2). `Token.urlsafe` state is ASCII, which is why
    the defect hid until someone sent one that was not.
    """
    cookie_value = request.cookies.get(cookie_name)
    # Compared as bytes: `compare_digest` refuses a non-ASCII `str`, and both values are
    # attacker-controlled, so a stray character must be a mismatch and not an unhandled error.
    if cookie_value is None or not secrets.compare_digest(cookie_value.encode(), state.encode()):
        raise StateMismatchError(cookie_name)


class ConnectionResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    authorize_url: str


def _unconfigured() -> NoReturn:
    raise errors.not_found()


def _request_token_context(state: str) -> str:
    return f"zotero-request-token:{state}"


def _zotero_offered(runtime: WorkspaceRuntime) -> bool:
    """Zotero is offered only where its application is configured **and** there is a key to
    encrypt the student's token with: a connection is refused rather than stored in the clear."""
    return (
        runtime.secrets is not None
        and runtime.zotero_client_id is not None
        and runtime.zotero_client_secret is not None
        and runtime.zotero_redirect_uri is not None
    )


def _mendeley_offered(runtime: WorkspaceRuntime) -> bool:
    return (
        runtime.secrets is not None
        and runtime.mendeley_client_id is not None
        and runtime.mendeley_client_secret is not None
        and runtime.mendeley_redirect_uri is not None
    )


class ConnectionView(BaseModel):
    """A connection's health. Never a token, or anything derived from one."""

    model_config = ConfigDict(frozen=True)

    status: str
    """`connected`, or `reauthorization_required` — connect again to fix it."""

    connected_at: datetime
    last_sync_at: datetime | None = None
    last_sync_outcome: str | None = None
    """`ok`, `truncated`, `rate_limited`, `unauthorized`, `provider_error` or
    `tokens_unreadable` (`connections.SyncOutcome`)."""

    last_sync_imported: int | None = None
    last_sync_skipped: int | None = None


class VendorView(BaseModel):
    model_config = ConfigDict(frozen=True)

    vendor: ReferenceManagerVendor
    available: bool
    """Whether this deployment offers the vendor. EndNote, a file import, needs only storage."""

    connection: ConnectionView | None = None


@router.get("/reference-managers", summary="The reference managers and their connections")
async def list_reference_managers(request: Request, principal: PrincipalDep) -> list[VendorView]:
    """Which vendors are offered, and for each the student's connection and how its last sync
    went — what a client shows to say "Mendeley: reconnect" instead of nothing."""
    runtime = runtime_of(request)
    views: list[VendorView] = []
    async with runtime.database.session() as session:
        for vendor, offered in (
            (ReferenceManagerVendor.ZOTERO, _zotero_offered(runtime)),
            (ReferenceManagerVendor.MENDELEY, _mendeley_offered(runtime)),
        ):
            row = await connections.find(session, principal.user_id, vendor)
            views.append(
                VendorView(
                    vendor=vendor,
                    available=offered,
                    connection=None
                    if row is None
                    else ConnectionView(
                        status=row.status,
                        connected_at=row.created_at,
                        last_sync_at=row.last_sync_at,
                        last_sync_outcome=row.last_sync_outcome,
                        last_sync_imported=row.last_sync_imported,
                        last_sync_skipped=row.last_sync_skipped,
                    ),
                )
            )
    views.append(
        VendorView(vendor=ReferenceManagerVendor.ENDNOTE, available=runtime.storage.is_configured())
    )
    return views


class DisconnectResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str = "disconnected"
    revoked: bool
    """Whether the vendor itself ended the grant. Zotero is asked to delete the key; **Mendeley
    offers no way to revoke from outside**, so for it this is `false` and the student removes
    Eulen in their Mendeley account's connected applications to end access there too."""


@router.delete(
    "/reference-managers/{vendor}", summary="Disconnect a reference manager and forget its token"
)
async def disconnect_reference_manager(
    request: Request, principal: PrincipalDep, vendor: ReferenceManagerVendor
) -> DisconnectResponse:
    """Delete the stored grant, and ask the vendor to end it where it can be asked.

    The row goes first, in its own transaction, so the student's decision never waits on a
    vendor that is slow or down; the revocation follows with the token held in memory only. What
    was already imported stays in the Library — it is the student's own material.
    """
    if vendor is ReferenceManagerVendor.ENDNOTE:
        raise errors.not_found()
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        tokens = await connections.remove(session, runtime.secrets, principal.user_id, vendor)
    if tokens is None:
        raise errors.not_found()
    application = connections.VendorApplication(
        zotero_client_id=runtime.zotero_client_id, zotero_client_secret=runtime.zotero_client_secret
    )
    # The process's shared client, as every other vendor call in this module uses (§21.4). A
    # fresh client here was one connection lifecycle per disconnect, and put the revocation
    # outside the transport the rest of the deployment's outbound calls are configured with.
    revoked = await connections.revoke(runtime.http, vendor, tokens, application)
    return DisconnectResponse(revoked=revoked)


@router.post("/reference-managers/zotero/connect", summary="Start a Zotero connection")
async def connect_zotero(
    request: Request, response: Response, principal: PrincipalDep
) -> ConnectionResponse:
    runtime = runtime_of(request)
    if (
        not _zotero_offered(runtime)
        or runtime.secrets is None
        or runtime.zotero_client_id is None
        or runtime.zotero_client_secret is None
        or runtime.zotero_redirect_uri is None
    ):
        _unconfigured()

    # The process's shared client, not a fresh connection pool per connect request (§21.4).
    try:
        token = await zotero.request_authorization(
            runtime.http,
            client_id=runtime.zotero_client_id,
            client_secret=runtime.zotero_client_secret,
            redirect_uri=runtime.zotero_redirect_uri,
        )
    except (zotero.ZoteroError, httpx2.HTTPError) as error:
        logger.warning("Zotero authorization could not be started", exc_info=True)
        raise errors.provider_unavailable() from error
    state = secrets.token_urlsafe(16)
    # The request-token secret signs the exchange for the student's access token, so it is
    # sealed like the grant it leads to, and bound to this state so a value cannot be moved.
    await runtime.oauth_state.set(
        "zotero-request-token",
        state,
        value=runtime.secrets.seal(
            f"{token.token}:{token.secret}", context=_request_token_context(state)
        ),
        ttl=_STATE_TTL,
    )
    await runtime.oauth_state.set(
        "zotero-user", state, value=str(principal.user_id), ttl=_STATE_TTL
    )
    _set_state_cookie(response, _ZOTERO_STATE_COOKIE, state)
    return ConnectionResponse(authorize_url=f"{token.authorize_url()}&state={state}")


@router.get("/reference-managers/zotero/callback", summary="Zotero's OAuth callback")
async def zotero_callback(
    request: Request,
    response: Response,
    oauth_verifier: str = Query(...),
    state: str = Query(...),
) -> dict[str, str]:
    runtime = runtime_of(request)
    if (
        runtime.secrets is None
        or runtime.zotero_client_id is None
        or runtime.zotero_client_secret is None
    ):
        _unconfigured()

    try:
        _verify_state_cookie(request, _ZOTERO_STATE_COOKIE, state)
    except StateMismatchError as error:
        raise errors.not_found() from error

    stored = await runtime.oauth_state.get("zotero-request-token", state)
    owner = await runtime.oauth_state.get("zotero-user", state)
    if stored is None or owner is None:
        raise errors.not_found()
    try:
        opened = runtime.secrets.open(stored, context=_request_token_context(state))
    except SecretBoxError as error:
        raise errors.not_found() from error
    if ":" not in opened:
        raise errors.not_found()
    token, secret = opened.split(":", 1)

    # The process's shared client, not a fresh connection pool per connect request (§21.4).
    try:
        credentials = await zotero.exchange_verifier(
            runtime.http,
            client_id=runtime.zotero_client_id,
            client_secret=runtime.zotero_client_secret,
            request_token=zotero.RequestToken(token=token, secret=secret),
            verifier=oauth_verifier,
        )
    except (zotero.ZoteroError, httpx2.HTTPError) as error:
        logger.warning("Zotero authorization could not be completed", exc_info=True)
        raise errors.provider_unavailable() from error

    async with runtime.database.session() as session:
        await connections.save(
            session,
            runtime.secrets,
            user_id=uuid.UUID(owner),
            vendor=ReferenceManagerVendor.ZOTERO,
            tokens=connections.Tokens(
                access_token=credentials.access_token,
                access_token_secret=credentials.access_token_secret,
            ),
            external_account_id=credentials.user_id,
        )

    await runtime.oauth_state.delete("zotero-request-token", state)
    await runtime.oauth_state.delete("zotero-user", state)
    response.delete_cookie(_ZOTERO_STATE_COOKIE, path="/v1/reference-managers")

    await _dispatch_import(request, import_zotero.__name__, owner)
    return {"status": "connected"}


@router.post("/reference-managers/mendeley/connect", summary="Start a Mendeley connection")
async def connect_mendeley(
    request: Request, response: Response, principal: PrincipalDep
) -> ConnectionResponse:
    runtime = runtime_of(request)
    if (
        not _mendeley_offered(runtime)
        or runtime.mendeley_client_id is None
        or runtime.mendeley_redirect_uri is None
    ):
        _unconfigured()

    state = secrets.token_urlsafe(16)
    await runtime.oauth_state.set(
        "mendeley-user", state, value=str(principal.user_id), ttl=_STATE_TTL
    )
    _set_state_cookie(response, _MENDELEY_STATE_COOKIE, state)
    url = mendeley.authorization_url(
        client_id=runtime.mendeley_client_id,
        redirect_uri=runtime.mendeley_redirect_uri,
        state=state,
    )
    return ConnectionResponse(authorize_url=url)


@router.get("/reference-managers/mendeley/callback", summary="Mendeley's OAuth callback")
async def mendeley_callback(
    request: Request, response: Response, code: str = Query(...), state: str = Query(...)
) -> dict[str, str]:
    runtime = runtime_of(request)
    if (
        runtime.secrets is None
        or runtime.mendeley_client_id is None
        or runtime.mendeley_client_secret is None
        or runtime.mendeley_redirect_uri is None
    ):
        _unconfigured()

    try:
        _verify_state_cookie(request, _MENDELEY_STATE_COOKIE, state)
    except StateMismatchError as error:
        raise errors.not_found() from error

    owner = await runtime.oauth_state.get("mendeley-user", state)
    if owner is None:
        raise errors.not_found()

    # The process's shared client, not a fresh connection pool per connect request (§21.4).
    try:
        credentials = await mendeley.exchange_code(
            runtime.http,
            client_id=runtime.mendeley_client_id,
            client_secret=runtime.mendeley_client_secret,
            redirect_uri=runtime.mendeley_redirect_uri,
            code=code,
        )
    except (mendeley.MendeleyError, httpx2.HTTPError) as error:
        logger.warning("Mendeley authorization could not be completed", exc_info=True)
        raise errors.provider_unavailable() from error

    lifetime = (
        timedelta(seconds=credentials.expires_in)
        if credentials.expires_in is not None
        else connections.DEFAULT_ACCESS_TOKEN_LIFETIME
    )
    async with runtime.database.session() as session:
        await connections.save(
            session,
            runtime.secrets,
            user_id=uuid.UUID(owner),
            vendor=ReferenceManagerVendor.MENDELEY,
            tokens=connections.Tokens(
                access_token=credentials.access_token, refresh_token=credentials.refresh_token
            ),
            expires_at=datetime.now(UTC) + lifetime,
        )

    await runtime.oauth_state.delete("mendeley-user", state)
    response.delete_cookie(_MENDELEY_STATE_COOKIE, path="/v1/reference-managers")

    await _dispatch_import(request, import_mendeley.__name__, owner)
    return {"status": "connected"}


async def _dispatch_import(request: Request, job: str, owner: str) -> bool:
    """Enqueue one vendor import, and say whether it was.

    The connection is already saved when this runs, so an unreachable broker costs the
    *first* import rather than the connection: the callback still answers `connected`, and
    `POST /v1/reference-managers/{vendor}/sync` runs the same import once the broker is
    back. Failing the callback instead would tell a student their account is not linked
    when it is.
    """
    runtime = runtime_of(request)
    if runtime.queue is None or runtime.queue_of is None:
        logger.warning("No job queue is reachable; the import was not dispatched")
        return False
    try:
        await runtime.queue.enqueue_job(job, owner, _queue_name=runtime.queue_of(job))
    except BROKER_UNAVAILABLE:
        logger.warning("Reference-manager import could not be enqueued", exc_info=True)
        return False
    return True


@router.post(
    "/reference-managers/{vendor}/sync", status_code=status.HTTP_202_ACCEPTED, summary="Sync now"
)
async def sync_reference_manager(
    request: Request, principal: PrincipalDep, vendor: ReferenceManagerVendor
) -> dict[str, str]:
    await enforce_workload_limit(
        request,
        principal,
        action="reference_import",
        setting="reference_import_rate_limit_per_hour",
    )
    if vendor is ReferenceManagerVendor.ENDNOTE:
        raise errors.not_found()
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        connection = await connections.find(session, principal.user_id, vendor)
        if connection is None:
            raise errors.not_found()
        needs_student = connection.status == connections.ConnectionStatus.REAUTHORIZATION_REQUIRED
    if needs_student:
        # Retrying cannot help: the vendor refused the grant and only the student can renew it.
        return {"status": connections.ConnectionStatus.REAUTHORIZATION_REQUIRED.value}
    is_zotero = vendor is ReferenceManagerVendor.ZOTERO
    job = import_zotero.__name__ if is_zotero else import_mendeley.__name__
    if not await _dispatch_import(request, job, str(principal.user_id)):
        return {"status": "queue_unavailable"}
    return {"status": "queued"}


class FileImportRequest(BaseModel):
    """A presigned upload for an EndNote export — the same shape and the same
    discipline `POST /v1/attachments` uses, applied to a bibliography file rather than a
    document (§4.3, §16.1). The bytes never cross this process."""

    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=255)
    bytes: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    """The file's SHA-256, which the import job checks the uploaded bytes against."""


class FileImportResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: str
    method: str = "PUT"
    content_type: str = "application/octet-stream"


@router.post(
    "/reference-managers/endnote/import",
    status_code=status.HTTP_201_CREATED,
    summary="Open an EndNote .ris/.bib/.xml import",
)
async def import_endnote_file(
    request: Request, principal: PrincipalDep, body: FileImportRequest
) -> FileImportResponse:
    runtime = runtime_of(request)
    await enforce_workload_limit(
        request,
        principal,
        action="reference_import",
        setting="reference_import_rate_limit_per_hour",
    )
    if body.bytes > _MAX_FILE_BYTES:
        raise errors.attachment_too_large(_MAX_FILE_BYTES)
    if not runtime.storage.is_configured():
        # A capability this deployment does not have is not offered (§32.44), which is how
        # this router answers every unconfigured vendor. It used to answer
        # `billing_unavailable` — a payment-processor error, with copy about a charge.
        _unconfigured()

    digest = body.sha256.casefold()
    # **A key of this request's own, never one derived from the declared digest.** No row
    # records who an upload belongs to, so a content-addressed key made every student who
    # declared one file's digest share one object: the first import deleted it under the
    # second (which then reported `upload_not_received` for an upload that had landed), and a
    # student who named another's digest could put their own bytes in its place. A fresh
    # identifier is known only to this request and the job it dispatches; the job checks the
    # bytes that landed against `digest`, as every other upload path does.
    key = named_key(StoragePrefix.TEMPORARY, str(uuid.uuid4()))

    # Dispatched before an upload URL is handed out, and refused if it cannot be: the job
    # is what imports the file, so a URL with no job behind it invited an upload nothing
    # would ever read — answered `201`, and silently dropped.
    if runtime.queue is None or runtime.queue_of is None:
        logger.warning("No job queue is reachable; the reference-file import was refused")
        raise errors.provider_unavailable()
    try:
        await runtime.queue.enqueue_job(
            import_reference_file.__name__,
            str(principal.user_id),
            body.filename,
            key,
            digest,
            _queue_name=runtime.queue_of(import_reference_file.__name__),
        )
    except BROKER_UNAVAILABLE as error:
        logger.warning("Reference-file import could not be enqueued", exc_info=True)
        raise errors.provider_unavailable() from error

    url = await runtime.storage.presigned_write_url(
        key, content_type="application/octet-stream", content_length=body.bytes
    )
    return FileImportResponse(url=url)


__all__ = ["router"]
