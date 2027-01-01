"""§26.2's reference-manager routes (§16.1, §32.53): connecting Zotero or Mendeley,
triggering a sync, and importing an EndNote file export.

**How a connection is bound to the student who asked for it.** The classic OAuth
account-linking CSRF is the threat: an attacker starts their own `/connect`, sends the resulting
*authorize* URL to a victim, and the victim approves on the vendor's own consent screen with
their own account — so the vendor's callback carries a grant for the *victim's* library. A
backend that attached that grant to whoever called `/connect` would hand the victim's library to
the attacker's Eulen account.

A cookie set at `/connect` used to close this, and could not work for the web app: `/connect` is
a cross-origin `fetch` carrying a bearer token, so the browser never stores a cookie its response
sets, and every callback failed. **The binding is now the student's own bearer token, presented
after the vendor has answered.** In order:

1. `/connect` (bearer) keeps the pending flow server-side, under a fresh `state`, for
   `_STATE_TTL`: who asked, and for Zotero the sealed OAuth1 request-token secret.
2. The vendor sends the browser to `/callback`, which takes the `state` (once — `Cache.take`),
   finishes the token exchange, and keeps the sealed grant under a new, single-use completion
   handle. It does **not** save a connection: nothing on this request says who the browser
   belongs to.
3. The callback sends the browser back to the app (`303` to `<client_origin>/library/import`)
   with that handle, and the app — signed in — claims it with `POST /{vendor}/complete`. The grant
   is saved only when the claimant is the student who called `/connect`; anyone else's claim
   discards it, and Zotero's key is revoked.

The attack fails at step 3: the victim's app claims the handle with the *victim's* token, which is
not the attacker's, and the attacker never sees the handle — it went to the victim's browser.
Neither a token nor a secret is ever in a URL: the handle is an opaque value that names a sealed
record and is worthless without the bearer token of the student who started the flow.
"""

from __future__ import annotations

import json
import logging
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Final, NoReturn
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx2
from fastapi import APIRouter, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select

from eulen.accounts import errors
from eulen.accounts.dependencies import PrincipalDep, enforce_workload_limit
from eulen.accounts.ledger import lock_account
from eulen.data.objects import StoragePrefix, named_key
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.security.secretbox import SecretBoxError
from eulen.workspace.jobs import import_mendeley, import_reference_file, import_zotero
from eulen.workspace.models import (
    ReferenceFileImport,
    ReferenceFileImportReason,
    ReferenceFileImportStatus,
    ReferenceManagerVendor,
)
from eulen.workspace.reference_manager import connections, file_import, mendeley, zotero
from eulen.workspace.runtime import WorkspaceRuntime, runtime_of

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["reference-manager"])

_STATE_TTL = timedelta(minutes=10)
"""How long a started connection waits for the vendor to send the student back."""

_COMPLETION_TTL = timedelta(minutes=10)
"""How long a finished vendor grant waits for the app to claim it (`complete_connection`)."""

_COMPLETION_PATTERN = r"^[A-Za-z0-9_-]{20,128}$"

_FILE_LIFETIME = timedelta(days=1)
"""How long an uploaded file is kept (`tmp/`, §4.3). An import still `pending` past it was lost
with the worker that ran it, and nothing can finish it."""


class ConnectResult(StrEnum):
    """What a callback's redirect tells the app, as `result`."""

    AUTHORIZED = "authorized"
    """The vendor granted access; the app claims it with `completion` to finish connecting."""

    FAILED = "failed"


class ConnectFailure(StrEnum):
    """Why a connection could not be made, as the redirect's `reason`."""

    DENIED = "denied"
    """The student declined at the vendor."""

    EXPIRED = "expired"
    """The flow is unknown, already used, or older than `_STATE_TTL`: start again."""

    UNAVAILABLE = "unavailable"
    """The vendor did not complete the token exchange."""


class ConnectionResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    authorize_url: str


def _unconfigured() -> NoReturn:
    raise errors.not_found()


def _request_token_context(state: str) -> str:
    return f"zotero-request-token:{state}"


class ConnectionView(BaseModel):
    """A connection's health. Never a token, or anything derived from one."""

    model_config = ConfigDict(frozen=True)

    status: str
    """`connected`, or `reauthorization_required` — connect again to fix it."""

    connected_at: datetime
    last_sync_at: datetime | None = None
    last_sync_outcome: str | None = None
    """`ok`, `truncated`, `rate_limited`, `unauthorized`, `provider_error`, `save_failed` or
    `tokens_unreadable` (`connections.SyncOutcome`)."""

    last_sync_imported: int | None = None
    last_sync_skipped: int | None = None


class FileImportView(BaseModel):
    """One EndNote file import, and how it ended (§16.1)."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    filename: str
    status: ReferenceFileImportStatus
    """`pending` until the file has been read; then `imported`, or `failed`."""
    reason: ReferenceFileImportReason | None
    """Why a `failed` import failed — `unrecognised_file`, `digest_mismatch`,
    `upload_not_received` or `import_failed`; null otherwise."""
    imported: int | None
    skipped: int | None
    """What an `imported` file added, and how many of its entries were already in the Library;
    null until then."""
    created_at: datetime
    finished_at: datetime | None


def _file_import_view(row: ReferenceFileImport) -> FileImportView:
    lost = (
        row.status is ReferenceFileImportStatus.PENDING
        and row.created_at < datetime.now(UTC) - _FILE_LIFETIME
    )
    reason = ReferenceFileImportReason.IMPORT_FAILED if lost else row.reason
    return FileImportView(
        id=row.id,
        filename=row.filename,
        status=ReferenceFileImportStatus.FAILED if lost else row.status,
        reason=ReferenceFileImportReason(reason) if reason is not None else None,
        imported=row.imported,
        skipped=row.skipped,
        created_at=row.created_at,
        finished_at=row.finished_at,
    )


class VendorView(BaseModel):
    model_config = ConfigDict(frozen=True)

    vendor: ReferenceManagerVendor
    available: bool
    """Whether this deployment offers the vendor. EndNote, a file import, needs only storage."""

    connection: ConnectionView | None = None
    last_import: FileImportView | None = None
    """EndNote's newest file import and how it went, or null where there has been none. Always
    null for Zotero and Mendeley, whose syncs report on `connection`."""


@router.get("/reference-managers", summary="The reference managers and their connections")
async def list_reference_managers(request: Request, principal: PrincipalDep) -> list[VendorView]:
    """Which vendors are offered, and for each the student's connection and how its last sync
    went — what a client shows to say "Mendeley: reconnect" instead of nothing."""
    runtime = runtime_of(request)
    views: list[VendorView] = []
    async with runtime.database.session() as session:
        for vendor, offered in (
            (ReferenceManagerVendor.ZOTERO, runtime.zotero_offered),
            (ReferenceManagerVendor.MENDELEY, runtime.mendeley_offered),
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
        newest = await session.execute(
            select(ReferenceFileImport)
            .where(ReferenceFileImport.user_id == principal.user_id)
            .order_by(ReferenceFileImport.created_at.desc(), ReferenceFileImport.id.desc())
            .limit(1)
        )
        last = newest.scalars().first()
        views.append(
            VendorView(
                vendor=ReferenceManagerVendor.ENDNOTE,
                available=runtime.storage.is_configured(),
                last_import=_file_import_view(last) if last is not None else None,
            )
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
    return DisconnectResponse(revoked=await _revoke(runtime, vendor, tokens))


async def _revoke(
    runtime: WorkspaceRuntime, vendor: ReferenceManagerVendor, tokens: connections.Tokens
) -> bool:
    """Ask the vendor to end a grant, over the process's shared client (§21.4)."""
    application = connections.VendorApplication(
        zotero_client_id=runtime.zotero_client_id, zotero_client_secret=runtime.zotero_client_secret
    )
    return await connections.revoke(runtime.http, vendor, tokens, application)


# ------------------------------------------------------------------ the pending flow ---

_PENDING: Final = "oauth-pending"
_REQUEST_TOKEN_STATE: Final = "oauth-zotero-request-token"
_COMPLETION: Final = "oauth-completion"


@dataclass(frozen=True, slots=True)
class _Pending:
    """One `/connect` waiting for its callback: who asked, and Zotero's sealed request token."""

    owner: str
    request_token: str | None = None

    def dump(self) -> str:
        return json.dumps({"owner": self.owner, "request_token": self.request_token})

    @classmethod
    def load(cls, value: str) -> _Pending:
        data = json.loads(value)
        return cls(owner=str(data["owner"]), request_token=data.get("request_token"))


@dataclass(frozen=True, slots=True)
class _Grant:
    """What a vendor granted, waiting to be claimed. Only ever stored sealed."""

    vendor: ReferenceManagerVendor
    owner: str
    access_token: str = field(repr=False)
    access_token_secret: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    external_account_id: str | None = None
    expires_at: str | None = None

    def dump(self) -> str:
        return json.dumps(
            {
                "vendor": self.vendor.value,
                "owner": self.owner,
                "access_token": self.access_token,
                "access_token_secret": self.access_token_secret,
                "refresh_token": self.refresh_token,
                "external_account_id": self.external_account_id,
                "expires_at": self.expires_at,
            }
        )

    @classmethod
    def load(cls, value: str) -> _Grant:
        data = json.loads(value)
        return cls(
            vendor=ReferenceManagerVendor(data["vendor"]),
            owner=str(data["owner"]),
            access_token=str(data["access_token"]),
            access_token_secret=data.get("access_token_secret"),
            refresh_token=data.get("refresh_token"),
            external_account_id=data.get("external_account_id"),
            expires_at=data.get("expires_at"),
        )


class AuthorizedResponse(BaseModel):
    """A callback's answer where no app origin is configured: the same handle the redirect
    would carry."""

    model_config = ConfigDict(frozen=True)

    status: str = ConnectResult.AUTHORIZED.value
    completion: str


CALLBACK_ANSWERS: Final[dict[int | str, dict[str, Any]]] = {
    303: {
        "description": "Back to the app, which reads the outcome from the address.",
        "headers": {"Location": {"required": True, "schema": {"type": "string"}}},
    },
    200: {
        "model": AuthorizedResponse,
        "description": "The handle itself, where no app origin is configured.",
    },
}
"""What both callbacks declare: the handler returns a redirect or a body, so FastAPI cannot read
the answer off its return type."""


def _completion_context(completion: str) -> str:
    return f"oauth-completion:{completion}"


def _with_query(url: str, **parameters: str) -> str:
    """`url` with `parameters` added to whatever query it already has."""
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True) + list(parameters.items())
    return urlunsplit(parts._replace(query=urlencode(query)))


async def _take_pending(
    runtime: WorkspaceRuntime, vendor: ReferenceManagerVendor, state: str | None
) -> _Pending | None:
    """The flow `state` names, consumed: a second callback with the same state finds nothing."""
    if not state:
        return None
    value = await runtime.oauth_state.take(_PENDING, vendor.value, state)
    if value is None:
        return None
    try:
        return _Pending.load(value)
    except (ValueError, KeyError, TypeError):
        return None


def _app_url(runtime: WorkspaceRuntime, vendor: ReferenceManagerVendor, **parameters: str) -> str:
    assert runtime.client_origin is not None
    query = urlencode({"vendor": vendor.value, **parameters})
    return f"{runtime.client_origin}/library/import?{query}"


def _failed(
    runtime: WorkspaceRuntime, vendor: ReferenceManagerVendor, reason: ConnectFailure
) -> Response:
    """A callback that could not connect: back to the app saying why, or — with no app origin
    configured — the error this route has always answered (`not_found` for a flow it does not
    recognise or that was declined, `provider_unavailable` for a vendor that failed)."""
    if runtime.client_origin is None:
        if reason is ConnectFailure.UNAVAILABLE:
            raise errors.provider_unavailable()
        raise errors.not_found()
    return RedirectResponse(
        _app_url(runtime, vendor, result=ConnectResult.FAILED.value, reason=reason.value),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def _authorized(runtime: WorkspaceRuntime, grant: _Grant) -> Response | AuthorizedResponse:
    """Hold `grant`, sealed, under a fresh single-use handle, and hand the handle to the app."""
    assert runtime.secrets is not None
    completion = secrets.token_urlsafe(32)
    await runtime.oauth_state.set(
        _COMPLETION,
        completion,
        value=runtime.secrets.seal(grant.dump(), context=_completion_context(completion)),
        ttl=_COMPLETION_TTL,
    )
    if runtime.client_origin is None:
        return AuthorizedResponse(completion=completion)
    return RedirectResponse(
        _app_url(
            runtime,
            grant.vendor,
            result=ConnectResult.AUTHORIZED.value,
            completion=completion,
        ),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/reference-managers/zotero/connect", summary="Start a Zotero connection")
async def connect_zotero(request: Request, principal: PrincipalDep) -> ConnectionResponse:
    """OAuth1's first leg, and where the flow is remembered (this module's docstring).

    Zotero is told to come back to the callback **with `state` in the callback URL itself**:
    OAuth 1.0a returns to `oauth_callback` with its own parameters appended to whatever query it
    already carries (RFC 5849 §2.2), whereas a parameter added to the authorize URL is the
    provider's to drop. The request token Zotero sends back is kept against the state too, so a
    callback that arrives without `state` is still recognised by its `oauth_token`."""
    runtime = runtime_of(request)
    if (
        not runtime.zotero_offered
        or runtime.secrets is None
        or runtime.zotero_client_id is None
        or runtime.zotero_client_secret is None
        or runtime.zotero_redirect_uri is None
    ):
        _unconfigured()

    state = secrets.token_urlsafe(16)
    # The process's shared client, not a fresh connection pool per connect request (§21.4).
    try:
        token = await zotero.request_authorization(
            runtime.http,
            client_id=runtime.zotero_client_id,
            client_secret=runtime.zotero_client_secret,
            redirect_uri=_with_query(runtime.zotero_redirect_uri, state=state),
        )
    except (zotero.ZoteroError, httpx2.HTTPError) as error:
        logger.warning("Zotero authorization could not be started", exc_info=True)
        raise errors.provider_unavailable() from error
    # The request-token secret signs the exchange for the student's access token, so it is
    # sealed like the grant it leads to, and bound to this state so a value cannot be moved.
    pending = _Pending(
        owner=str(principal.user_id),
        request_token=runtime.secrets.seal(
            f"{token.token}:{token.secret}", context=_request_token_context(state)
        ),
    )
    await runtime.oauth_state.set(
        _PENDING, ReferenceManagerVendor.ZOTERO.value, state, value=pending.dump(), ttl=_STATE_TTL
    )
    await runtime.oauth_state.set(_REQUEST_TOKEN_STATE, token.token, value=state, ttl=_STATE_TTL)
    return ConnectionResponse(authorize_url=token.authorize_url())


@router.get(
    "/reference-managers/zotero/callback",
    summary="Zotero's OAuth callback",
    response_model=None,
    responses=CALLBACK_ANSWERS,
)
async def zotero_callback(
    request: Request,
    oauth_token: Annotated[str | None, Query(max_length=256)] = None,
    oauth_verifier: Annotated[str | None, Query(max_length=256)] = None,
    state: Annotated[str | None, Query(max_length=256)] = None,
) -> Response | AuthorizedResponse:
    """Where Zotero sends the student back: the grant is exchanged and held for the app to claim
    (this module's docstring). Without a verifier the student declined."""
    runtime = runtime_of(request)
    if (
        runtime.secrets is None
        or runtime.zotero_client_id is None
        or runtime.zotero_client_secret is None
    ):
        _unconfigured()
    vendor = ReferenceManagerVendor.ZOTERO

    if state is None and oauth_token is not None:
        state = await runtime.oauth_state.take(_REQUEST_TOKEN_STATE, oauth_token)
    pending = await _take_pending(runtime, vendor, state)
    if pending is None or state is None or pending.request_token is None:
        return _failed(runtime, vendor, ConnectFailure.EXPIRED)
    try:
        opened = runtime.secrets.open(pending.request_token, context=_request_token_context(state))
    except SecretBoxError:
        return _failed(runtime, vendor, ConnectFailure.EXPIRED)
    token, _, secret = opened.partition(":")
    if not token or not secret or (oauth_token is not None and oauth_token != token):
        return _failed(runtime, vendor, ConnectFailure.EXPIRED)
    if not oauth_verifier:
        return _failed(runtime, vendor, ConnectFailure.DENIED)

    # The process's shared client, not a fresh connection pool per connect request (§21.4).
    try:
        credentials = await zotero.exchange_verifier(
            runtime.http,
            client_id=runtime.zotero_client_id,
            client_secret=runtime.zotero_client_secret,
            request_token=zotero.RequestToken(token=token, secret=secret),
            verifier=oauth_verifier,
        )
    except (zotero.ZoteroError, httpx2.HTTPError):
        logger.warning("Zotero authorization could not be completed", exc_info=True)
        return _failed(runtime, vendor, ConnectFailure.UNAVAILABLE)

    return await _authorized(
        runtime,
        _Grant(
            vendor=vendor,
            owner=pending.owner,
            access_token=credentials.access_token,
            access_token_secret=credentials.access_token_secret,
            external_account_id=credentials.user_id,
        ),
    )


@router.post("/reference-managers/mendeley/connect", summary="Start a Mendeley connection")
async def connect_mendeley(request: Request, principal: PrincipalDep) -> ConnectionResponse:
    runtime = runtime_of(request)
    if (
        not runtime.mendeley_offered
        or runtime.mendeley_client_id is None
        or runtime.mendeley_redirect_uri is None
    ):
        _unconfigured()

    state = secrets.token_urlsafe(16)
    await runtime.oauth_state.set(
        _PENDING,
        ReferenceManagerVendor.MENDELEY.value,
        state,
        value=_Pending(owner=str(principal.user_id)).dump(),
        ttl=_STATE_TTL,
    )
    url = mendeley.authorization_url(
        client_id=runtime.mendeley_client_id,
        redirect_uri=runtime.mendeley_redirect_uri,
        state=state,
    )
    return ConnectionResponse(authorize_url=url)


@router.get(
    "/reference-managers/mendeley/callback",
    summary="Mendeley's OAuth callback",
    response_model=None,
    responses=CALLBACK_ANSWERS,
)
async def mendeley_callback(
    request: Request,
    code: Annotated[str | None, Query(max_length=2048)] = None,
    state: Annotated[str | None, Query(max_length=256)] = None,
    error: Annotated[str | None, Query(max_length=256)] = None,
) -> Response | AuthorizedResponse:
    """Where Mendeley sends the student back (OAuth2, RFC 6749 §4.1.2): a `code` to exchange, or
    an `error` — `access_denied` where the student declined."""
    runtime = runtime_of(request)
    if (
        runtime.secrets is None
        or runtime.mendeley_client_id is None
        or runtime.mendeley_client_secret is None
        or runtime.mendeley_redirect_uri is None
    ):
        _unconfigured()
    vendor = ReferenceManagerVendor.MENDELEY

    pending = await _take_pending(runtime, vendor, state)
    if pending is None:
        return _failed(runtime, vendor, ConnectFailure.EXPIRED)
    if error is not None or not code:
        denied = error is None or error == "access_denied"
        return _failed(
            runtime, vendor, ConnectFailure.DENIED if denied else ConnectFailure.UNAVAILABLE
        )

    # The process's shared client, not a fresh connection pool per connect request (§21.4).
    try:
        credentials = await mendeley.exchange_code(
            runtime.http,
            client_id=runtime.mendeley_client_id,
            client_secret=runtime.mendeley_client_secret,
            redirect_uri=runtime.mendeley_redirect_uri,
            code=code,
        )
    except (mendeley.MendeleyError, httpx2.HTTPError):
        logger.warning("Mendeley authorization could not be completed", exc_info=True)
        return _failed(runtime, vendor, ConnectFailure.UNAVAILABLE)

    lifetime = (
        timedelta(seconds=credentials.expires_in)
        if credentials.expires_in is not None
        else connections.DEFAULT_ACCESS_TOKEN_LIFETIME
    )
    return await _authorized(
        runtime,
        _Grant(
            vendor=vendor,
            owner=pending.owner,
            access_token=credentials.access_token,
            refresh_token=credentials.refresh_token,
            expires_at=(datetime.now(UTC) + lifetime).isoformat(),
        ),
    )


class CompletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    completion: str = Field(pattern=_COMPLETION_PATTERN)
    """The handle the callback's redirect carried."""


@router.post(
    "/reference-managers/{vendor}/complete", summary="Finish connecting a reference manager"
)
async def complete_connection(
    request: Request,
    principal: PrincipalDep,
    vendor: ReferenceManagerVendor,
    body: CompletionRequest,
) -> dict[str, str]:
    """Claim the grant a callback is holding, and connect it to the student's account.

    Only the student who called `/connect` may claim it, and only once: a handle that is unknown,
    already claimed, expired, for another vendor or someone else's is `not_found`, and the grant
    it held is discarded — for Zotero, revoked at Zotero (this module's docstring). On success the
    connection is saved, the Zotero key it replaces revoked, and its first import dispatched."""
    runtime = runtime_of(request)
    if vendor is ReferenceManagerVendor.ENDNOTE or runtime.secrets is None:
        raise errors.not_found()
    sealed = await runtime.oauth_state.take(_COMPLETION, body.completion)
    if sealed is None:
        raise errors.not_found()
    try:
        grant = _Grant.load(
            runtime.secrets.open(sealed, context=_completion_context(body.completion))
        )
    except (SecretBoxError, ValueError) as error:
        raise errors.not_found() from error
    tokens = connections.Tokens(
        access_token=grant.access_token,
        access_token_secret=grant.access_token_secret,
        refresh_token=grant.refresh_token,
    )
    if grant.vendor is not vendor or grant.owner != str(principal.user_id):
        logger.warning(
            "A reference-manager grant was claimed by an account that did not start it",
            extra={"vendor": grant.vendor.value},
        )
        await _revoke(runtime, grant.vendor, tokens)
        raise errors.not_found()

    replaced: connections.Tokens | None = None
    async with runtime.database.session() as session:
        # A deletion takes the same lock and ends the connections it finds, so one saved after it
        # would be a grant that nothing ends.
        still_open = await lock_account(session, principal.user_id)
        if still_open:
            replaced = await connections.save(
                session,
                runtime.secrets,
                user_id=principal.user_id,
                vendor=vendor,
                tokens=tokens,
                external_account_id=grant.external_account_id,
                expires_at=datetime.fromisoformat(grant.expires_at) if grant.expires_at else None,
            )
    if not still_open:
        await _revoke(runtime, vendor, tokens)
        raise errors.account_deleted()
    if replaced is not None and replaced.access_token_secret != tokens.access_token_secret:
        await _revoke(runtime, vendor, replaced)
    is_zotero = vendor is ReferenceManagerVendor.ZOTERO
    job = import_zotero.__name__ if is_zotero else import_mendeley.__name__
    await _dispatch_import(request, job, str(principal.user_id))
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

    import_id: uuid.UUID
    """What `GET /v1/reference-managers/endnote/imports/{id}` reads this import's outcome by."""
    url: str
    method: str = "PUT"
    content_type: str = "application/octet-stream"


@router.get("/reference-managers/endnote/imports/{import_id}", summary="How an EndNote import went")
async def read_endnote_import(
    request: Request, principal: PrincipalDep, import_id: uuid.UUID
) -> FileImportView:
    """One of the student's own file imports; anyone else's, or an id that names nothing, is
    `not_found` (§21.2)."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        row = await session.get(ReferenceFileImport, import_id)
        if row is None or row.user_id != principal.user_id:
            raise errors.not_found()
        return _file_import_view(row)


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
    if body.bytes > file_import.MAX_FILE_BYTES:
        raise errors.attachment_too_large(file_import.MAX_FILE_BYTES)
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

    # The record exists before the job does, so the job always has a row to finish; an import
    # whose job could not be dispatched is taken back out, since nothing will ever finish it and
    # the student is told so now.
    record_id = uuid.uuid4()
    async with runtime.database.session() as session:
        session.add(
            ReferenceFileImport(
                id=record_id,
                user_id=principal.user_id,
                filename=body.filename,
                status=ReferenceFileImportStatus.PENDING,
            )
        )
    try:
        await runtime.queue.enqueue_job(
            import_reference_file.__name__,
            str(principal.user_id),
            body.filename,
            key,
            digest,
            0,
            0,
            0,
            str(record_id),
            _queue_name=runtime.queue_of(import_reference_file.__name__),
        )
    except BROKER_UNAVAILABLE as error:
        logger.warning("Reference-file import could not be enqueued", exc_info=True)
        async with runtime.database.session() as session:
            await session.execute(
                delete(ReferenceFileImport).where(ReferenceFileImport.id == record_id)
            )
        raise errors.provider_unavailable() from error

    url = await runtime.storage.presigned_write_url(
        key, content_type="application/octet-stream", content_length=body.bytes
    )
    return FileImportResponse(import_id=record_id, url=url)


__all__ = ["router"]
