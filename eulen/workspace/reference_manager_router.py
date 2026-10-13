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
from eulen.accounts.dependencies import PrincipalDep
from eulen.data.objects import StoragePrefix, content_addressed_key
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.worker import queue_for
from eulen.workspace.jobs import import_mendeley, import_reference_file, import_zotero
from eulen.workspace.models import ReferenceManagerVendor
from eulen.workspace.reference_manager import connection, mendeley, zotero
from eulen.workspace.runtime import runtime_of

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
    """Whether the callback's `state` is the one this browser was given.

    **Compared as bytes, because `compare_digest` refuses `str` that is not ASCII** — it raises
    `TypeError`, and this runs on a value that arrives in a query string, so a callback carrying
    `?state=é` was a 500 rather than the refusal it is. Encoding first makes every input
    comparable and keeps the comparison constant-time, which is the reason it is
    `compare_digest` at all.
    """
    cookie_value = request.cookies.get(cookie_name)
    if cookie_value is None or not secrets.compare_digest(
        cookie_value.encode("utf-8"), state.encode("utf-8")
    ):
        raise StateMismatchError(cookie_name)


class ConnectionResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    authorize_url: str


def _unconfigured() -> NoReturn:
    raise errors.not_found()


@router.post("/reference-managers/zotero/connect", summary="Start a Zotero connection")
async def connect_zotero(
    request: Request, response: Response, principal: PrincipalDep
) -> ConnectionResponse:
    runtime = runtime_of(request)
    if (
        runtime.secrets is None
        or runtime.zotero_client_id is None
        or runtime.zotero_client_secret is None
        or runtime.zotero_redirect_uri is None
    ):
        _unconfigured()

    async with httpx2.AsyncClient() as http:
        token = await zotero.request_authorization(
            http,
            client_id=runtime.zotero_client_id,
            client_secret=runtime.zotero_client_secret,
            redirect_uri=runtime.zotero_redirect_uri,
        )
    state = secrets.token_urlsafe(16)
    await runtime.oauth_state.set(
        "zotero-request-token", state, value=f"{token.token}:{token.secret}", ttl=_STATE_TTL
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
    if stored is None or owner is None or ":" not in stored:
        raise errors.not_found()
    token, secret = stored.split(":", 1)

    async with httpx2.AsyncClient() as http:
        credentials = await zotero.exchange_verifier(
            http,
            client_id=runtime.zotero_client_id,
            client_secret=runtime.zotero_client_secret,
            request_token=zotero.RequestToken(token=token, secret=secret),
            verifier=oauth_verifier,
        )

    async with runtime.database.session() as session:
        await connection.store(
            session,
            runtime.secrets,
            user_id=uuid.UUID(owner),
            vendor=ReferenceManagerVendor.ZOTERO,
            # A Zotero OAuth1 token is issued in a pair and does not expire, so there is no
            # expiry to record and nothing to refresh (§32.53).
            credentials=connection.Credentials(
                access_token=credentials.access_token,
                access_token_secret=credentials.access_token_secret,
                external_account_id=credentials.user_id,
            ),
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
        runtime.secrets is None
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

    async with httpx2.AsyncClient() as http:
        credentials = await mendeley.exchange_code(
            http,
            client_id=runtime.mendeley_client_id,
            client_secret=runtime.mendeley_client_secret,
            redirect_uri=runtime.mendeley_redirect_uri,
            code=code,
        )

    async with runtime.database.session() as session:
        await connection.store(
            session,
            runtime.secrets,
            user_id=uuid.UUID(owner),
            vendor=ReferenceManagerVendor.MENDELEY,
            # Mendeley's access token is short-lived, so its expiry is recorded here and a
            # later sync refreshes it (`reference_manager.connection.Credentials`).
            credentials=connection.Credentials(
                access_token=credentials.access_token,
                refresh_token=credentials.refresh_token,
                expires_at=_expiry_of(credentials.expires_in),
            ),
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
    if runtime.queue is None:
        logger.warning("No job queue is reachable; the import was not dispatched")
        return False
    try:
        await runtime.queue.enqueue_job(job, owner, _queue_name=queue_for(job).value)
    except BROKER_UNAVAILABLE:
        logger.warning("Reference-manager import could not be enqueued", exc_info=True)
        return False
    return True


def _expiry_of(expires_in: int | None) -> datetime | None:
    """When a token issued with this lifetime lapses, or `None` where none was stated.

    Recorded at the moment of issue, so the sync that later reads it can tell a live token
    from a lapsed one without asking the vendor.
    """
    if expires_in is None:
        return None
    return datetime.now(UTC) + timedelta(seconds=expires_in)


@router.delete(
    "/reference-managers/{vendor}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Disconnect a reference manager",
)
async def disconnect_reference_manager(
    request: Request, principal: PrincipalDep, vendor: ReferenceManagerVendor
) -> None:
    """Remove a student's connection to a vendor, destroying the stored credential (§21.6).

    Idempotent: disconnecting a vendor that was never connected, or twice, is the state the
    caller asked for and answers `204`. EndNote has no connection to remove — its import is
    a file — so it is `not_found`, exactly as its sync is.

    **The imported entries stay.** They are the student's Library content now (§16.1), and
    disconnecting ends Eulen's ability to read *more* of the vendor's library, not the
    student's ownership of what was already imported.
    """
    if vendor is ReferenceManagerVendor.ENDNOTE:
        raise errors.not_found()
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        removed = await connection.forget(session, user_id=principal.user_id, vendor=vendor)
    logger.info(
        "Reference-manager connection removed",
        extra={"vendor": vendor.value, "had_connection": removed},
    )


@router.post(
    "/reference-managers/{vendor}/sync", status_code=status.HTTP_202_ACCEPTED, summary="Sync now"
)
async def sync_reference_manager(
    request: Request, principal: PrincipalDep, vendor: ReferenceManagerVendor
) -> dict[str, str]:
    if vendor is ReferenceManagerVendor.ENDNOTE:
        raise errors.not_found()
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
    """Validated here rather than left to the storage key: `content_addressed_key` refuses
    anything but a hex digest by raising, which reached a student as a `500`."""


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
    if body.bytes > _MAX_FILE_BYTES:
        raise errors.attachment_too_large(_MAX_FILE_BYTES)
    if not runtime.storage.is_configured():
        # A capability this deployment does not have is not offered (§32.44), which is how
        # this router answers every unconfigured vendor. It used to answer
        # `billing_unavailable` — a payment-processor error, with copy about a charge.
        _unconfigured()

    digest = body.sha256.casefold()
    key = content_addressed_key(StoragePrefix.TEMPORARY, digest)

    # Dispatched before an upload URL is handed out, and refused if it cannot be: the job
    # is what imports the file, so a URL with no job behind it invited an upload nothing
    # would ever read — answered `201`, and silently dropped.
    if runtime.queue is None:
        logger.warning("No job queue is reachable; the reference-file import was refused")
        raise errors.provider_unavailable()
    try:
        await runtime.queue.enqueue_job(
            import_reference_file.__name__,
            str(principal.user_id),
            body.filename,
            key,
            _queue_name=queue_for(import_reference_file.__name__).value,
        )
    except BROKER_UNAVAILABLE as error:
        logger.warning("Reference-file import could not be enqueued", exc_info=True)
        raise errors.provider_unavailable() from error

    url = await runtime.storage.presigned_write_url(
        key, content_type="application/octet-stream", content_length=body.bytes
    )
    return FileImportResponse(url=url)


__all__ = ["router"]
