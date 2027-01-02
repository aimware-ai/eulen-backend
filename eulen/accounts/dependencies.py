"""The deny-by-default authorization boundary (§5.3, §32.21).

**One dependency resolves the principal once per request, and every route requires it
except `/health` and the Stripe webhook.** That is §5.3 stated as code: `PUBLIC_PATHS`
below is the exemption list, and `tests/eulen/accounts/test_authorization.py` walks the
application's real route table asserting that everything outside it carries this
dependency and rejects an unauthenticated call. The sweep is what keeps the rule true as
later phases mount routers — a new endpoint that forgets the dependency fails the build
rather than shipping open.

**This is the security boundary, in application code and nowhere else.** RLS is not the
enforcement mechanism (§32.21): a boundary expressed in policy SQL is one the
application's own tests never run through. The consequence is that every user-scoped
query filters in application code and is tested per endpoint, and the consequence of
*that* is that this module has to be right.

**One resolver, resolving all three.** §5.3 describes one dependency resolving
`(user, subscription, entitlements)`, and that is now exactly what this is: the account,
its plan, and what that plan currently permits. It is deliberately not two dependencies.
Two resolvers would be two answers to "what may this request do", and the day they
disagree is the day one of them is the security boundary and nobody knows which.

**Dormancy is resolved here and materialised nowhere** (§32.58, §19.5). A paused Max
subscriber's row still says Max; `entitlements_for` answers Idle. Nothing is rewritten
on downgrade, which is what makes a resume exact.

**Order of operations, and why it is that order.** Verify the token, then rate-limit on
the verified subject, then touch the database. Rate limiting before any query means a
flood costs a signature check against a cached key rather than a connection from the
pool; rate limiting *after* verification means an unauthenticated flood cannot consume a
real student's budget by guessing their subject.

**No network call happens inside a transaction.** §6.3's ladder is evaluated in one
short read, Turnstile is verified with nothing open, and the account is created in a
second transaction. A Cloudflare timeout must never be something a Postgres row lock is
waiting on.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final

from fastapi import Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import IntegrityError

from config.base import AppSettings
from eulen.accounts import consent, errors, pictures
from eulen.accounts.copy import language_from_accept
from eulen.accounts.credits import CreditService, refusal_error
from eulen.accounts.entitlements import TierEntitlements, entitlements_for, is_dormant
from eulen.accounts.identity import (
    IdentityProvider,
    IdentityVerificationError,
    VerifiedIdentity,
)
from eulen.accounts.metering import Action
from eulen.accounts.models import User
from eulen.accounts.service import create_account, find_by_identity, record_blocked_signup
from eulen.accounts.subscriptions import PlanSource, Subscription, Tier
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.security.abuse import (
    AbuseSignal,
    CorrelationThresholds,
    DeviceSignalRepository,
    EscalationRung,
    RequestFingerprint,
    attributable_address,
    fingerprint_from,
)
from eulen.security.ratelimit import RateLimiter
from eulen.security.turnstile import TOKEN_HEADER, TurnstileVerifier

logger = logging.getLogger(__name__)

PUBLIC_PATHS: Final[frozenset[str]] = frozenset(
    {
        "/health",
        "/health/ready",
        "/webhooks/stripe",
        "/webhooks/dodo",
        "/webhooks/account-email",
        "/internal/v1/admin/institutions",
        "/internal/v1/admin/institutions/quote",
        "/internal/v1/admin/institutions/{institution_id}",
        "/internal/v1/admin/institutions/{institution_id}/lapse",
        "/internal/v1/admin/institutions/{institution_id}/renew",
        "/internal/v1/admin/institutions/{institution_id}/admin",
        "/internal/v1/admin/institutions/{institution_id}/seats",
        "/internal/v1/admin/institutions/{institution_id}/keys",
        "/internal/v1/admin/announcements",
        "/internal/v1/admin/announcements/{announcement_id}/withdraw",
        "/internal/v1/admin/accounts",
        "/internal/v1/admin/accounts/{user_id}",
        "/internal/v1/admin/accounts/{user_id}/plan/grant",
        "/internal/v1/admin/accounts/{user_id}/plan/grant/revoke",
        "/internal/v1/admin/accounts/{user_id}/plan/renewal/stop",
        "/internal/v1/admin/accounts/{user_id}/picture",
        "/internal/v1/admin/accounts/{user_id}/picture/remove",
        "/internal/v1/admin/accounts/{user_id}/picture/suspend",
        "/internal/v1/admin/accounts/{user_id}/picture/restore",
        "/internal/v1/admin/accounts/{user_id}/standing",
        "/internal/v1/admin/accounts/{user_id}/standing/suspend",
        "/internal/v1/admin/accounts/{user_id}/standing/close",
        "/internal/v1/admin/accounts/{user_id}/standing/reopen",
        "/internal/v1/events",
        "/internal/v1/exports/accounts",
        "/internal/v1/exports/accounts/{export_id}",
        "/v1/reference-managers/zotero/callback",
        "/v1/reference-managers/mendeley/callback",
        "/v1/notifications/unsubscribe",
        "/v1/plans",
        "/docs",
        "/openapi.json",
    }
)
"""Every path that may be reached without a principal.

**Exempt from this dependency is not exempt from authentication.** Every entry below is
either a platform probe or a machine surface that authenticates by *signature* instead
of by bearer token — which is a different mechanism, not a weaker one, and in both cases
the verification happens before anything else the route does.

§5.3 names two: `/health` — here as the two paths §25.5 actually mounts — and the payment
processor's webhook, which is authenticated by its signature over the raw request bytes
(§19.2). Each processor has its own path, and only the one in use is answered.

`/webhooks/account-email` is the identity provider's send-email hook (§32.115): GoTrue calls
it, not a client, and it authenticates by a Standard Webhooks signature over the raw body,
verified before the body is parsed. With no signing secret configured it is refused outright
(`503`) — absent means unavailable, never open (§32.44).

The `/internal/v1/admin` paths are the machine-only administrative surface §19.6's
sales-assisted provisioning reaches this backend through, the one operators publish and
withdraw announcements through (D28, `eulen.retention.admin`), and the one they moderate
profile pictures (§16.6, `eulen.agent.admin`) and accounts (§5.8,
`eulen.accounts.standing_admin`) through, and the one the staff console reads accounts and acts
on their plans through (§19.7, `eulen.billing.account_admin`). They take no bearer token
because their caller is an operator's tooling rather than a student, they sit outside
`/v1` and outside the published schema, and they are refused outright when no
`ADMIN_API_SECRET` is configured — absent means unavailable, never open (§32.44).

`/internal/v1/events` is §23.4's reconciliation counterpart. It is signed with **Track A's
own shared secret** rather than the operator one above, because its counterparty is Track
A: it returns outbox envelopes verbatim, which is exactly what Track A is already entitled
to have received.

The two `/internal/v1/exports/accounts` paths are §25.4's platform-side account export
(§32.69). They carry the **operator** secret, deliberately not Track A's — one credential
for both would hand Track A the ability to assemble a student's complete record — and
§25.4 is explicit that this capability is "never reachable with a student JWT, and not
part of the `/v1` surface at all".

The two `/v1/reference-managers/*/callback` paths are Zotero's and Mendeley's own OAuth
redirects (§16.1, §32.53) — the browser lands on them straight from the vendor, carrying
no bearer token at all. Authentication is a short-lived, single-use `state` token this
backend minted and cached at the start of the flow (`eulen/workspace/reference_manager_
router.py`), which is the OAuth-standard mechanism for exactly this callback shape rather
than a weaker substitute for a bearer token.

`/v1/plans` is the public pricing surface (§19.3): what every plan costs and includes, which is
the same whoever asks and is what a page with no session — the pricing page — has to show. It
reads no credential and no account, is built by the same function as `GET /v1/capabilities`'s
plan-level half (`accounts.capabilities`), and is counted per address instead of per principal;
the catalogue it reads asks the processor at most once per process per `PLANS_REUSE`, so
anonymous traffic cannot be turned into processor calls.

`/docs` and `/openapi.json` are FastAPI's own schema surface, not product API, and only the
local and test profiles mount them (`eulen/main.py`). FastAPI writes the document from the
route docstrings, which name modules, files and design sections, so a deployment serving it
would break the no-internal-disclosure rule (§21.2, §26.3). Production mounts neither, and a
request for either is a `404`.

Adding an entry here is a security decision. It is deliberately a constant in the
authorization module rather than a list in a test, so it appears in the diff of whoever
opens the hole.
"""

READING_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD"})
"""The methods that change nothing, which an account may use before it has agreed to anything."""

RATE_LIMIT_WINDOW: Final = timedelta(minutes=1)
"""The window §6.4's per-user limit is counted over."""

_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="EulenBearer",
    description=(
        "A short-lived access token issued by the identity provider and refreshed by "
        "the client against it (§5.3). This backend mints no session credential of its "
        "own."
    ),
)
"""FastAPI's bearer scheme, with automatic rejection off.

`auto_error=False` because FastAPI's own `401` carries neither this API's typed error
code nor its bilingual copy (§22.1, §26.3). The credentials are extracted here and the
rejection is raised below, so a missing token and an invalid one produce the same
well-formed body.
"""


@dataclass(frozen=True, slots=True)
class Entitlements:
    """What this request is allowed to do (§5.3).

    A value object rather than a bag of flags on `Principal`, so that the answer to
    "what may this request do" has one shape and one place to be extended — which is
    what let Phase 4 add the plan, the tier and the capability matrix without touching a
    single call site that only asks `may_consume_credits`.
    """

    email_verified: bool
    """§6.2. An unverified account may sign in and see the product shell."""

    subscription: Subscription
    """The account's plan row, or a transient Idle one where it has never had a plan
    (§19.2). Never `None`: no plan *is* Idle, and a caller that had to handle an absent
    subscription would be a caller that can forget to."""

    capabilities: TierEntitlements
    """§10.2's matrix row for the tier that currently applies — which is Idle's for a
    paused subscriber, computed rather than stored (§32.58)."""

    dormant: bool
    """Whether the account holds a tier it is not currently drawing on (§19.5).

    True for a paused Plus, Pro or Max subscriber, false for a genuine Idle student. It is
    the distinction that lets a client say "your tasks are paused, not gone" to the first
    and stay quiet for the second — and it exists because nothing was deleted to make it
    true.
    """

    @property
    def tier(self) -> Tier:
        """The tier whose entitlements apply right now, not the one on the row."""
        return self.capabilities.tier

    @property
    def held_tier(self) -> Tier:
        """The tier the account holds, dormant or not — what a resume restores."""
        return self.subscription.tier

    @property
    def may_consume_credits(self) -> bool:
        """§6.2's hard block, expressed as the question callers actually ask.

        Deliberately still only about email verification. A tier gate and a window block
        are also reasons a specific action is refused, but they are *per-action* facts
        with their own honest responses (§18.8) — folding them in here would turn every
        refusal into the same one, which is the opposite of §26.3's requirement that
        errors be typed and distinct.
        """
        return self.email_verified


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated account and what it may do, resolved once per request."""

    user: User
    entitlements: Entitlements

    @property
    def user_id(self) -> uuid.UUID:
        """The resolved id every other package receives (§5.2).

        Nothing outside `accounts` knows an identity provider exists; what it gets is
        this.
        """
        return self.user.id


@dataclass(frozen=True, slots=True)
class AccountsRuntime:
    """The per-process collaborators this dependency needs.

    Assembled once in the application's lifespan and read off `app.state`, rather than
    constructed per request: an identity provider that rebuilt its JWKS cache on every
    request would fetch the key set on every request, and a rate limiter that rebuilt
    its Redis script would `SCRIPT LOAD` on every request.
    """

    database: Database
    identity: IdentityProvider
    turnstile: TurnstileVerifier
    limiter: RateLimiter
    thresholds: CorrelationThresholds
    rate_limit_per_minute: int
    credits: CreditService
    """§18's metering, built once per process.

    Here rather than constructed per request because it registers two Lua scripts and
    resolves every weight from configuration; rebuilding it per request would mean a
    `SCRIPT LOAD` on the hot path of every metered action."""

    settings: AppSettings
    """The configuration this application was built from.

    Carried so routes can read the capacities §26.2's capabilities endpoint publishes
    without reaching for a process-global settings object — which is what lets a test
    build an application against different windows and have the endpoint agree."""

    storage: ObjectStorage | None = None
    """Object storage, for the account's own profile picture (§16.6), or `None` in an application
    assembled without it — where the picture routes answer `pictures_unavailable`."""

    plans: PlanSource | None = None
    """Where §19.3's priced plans come from, or `None` where none can be priced.

    A protocol rather than the Stripe gateway itself. `billing` already depends on
    `accounts`; importing the gateway here would close that into a cycle for the sake of
    three numbers, and the protocol keeps the dependency one-way while letting the
    capabilities endpoint publish real, Stripe-sourced prices.

    `None` is the honest state for a deployment with no processor configured (§32.44) —
    the pricing surface is then empty rather than invented.
    """


STATE_ATTRIBUTE: Final = "accounts"
"""Where the runtime lives on `app.state`."""


def runtime_of(request: Request) -> AccountsRuntime:
    """The runtime this application was built with."""
    runtime = getattr(request.app.state, STATE_ATTRIBUTE, None)
    if not isinstance(runtime, AccountsRuntime):  # pragma: no cover — wiring defect
        raise RuntimeError(
            "The accounts runtime is not registered on this application; "
            "`create_app` builds it in the lifespan."
        )
    return runtime


@dataclass(slots=True)
class WorkerAction:
    """A metered action a request admitted for work that a worker will do."""

    reservation_id: uuid.UUID
    taken: bool = False
    """Whether a worker has the work, and with it the action to close."""


@asynccontextmanager
async def admit_for_worker(
    request: Request, subscription: Subscription, *, action: Action
) -> AsyncIterator[WorkerAction]:
    """Admit `action` for work this request hands to a worker, or refuse it (§18.5, §18.8).

    However the request ends without handing the work over — a duplicate it lost the race to, a
    job no worker received, a failure on the way — the action is closed rather than left to be
    swept as one nobody finished, counting as running until then. A release that fails is
    logged and left to that sweep: the request's own answer does not depend on it.
    """
    runtime = runtime_of(request)
    admission = await runtime.credits.reserve(subscription, action=action, now=datetime.now(UTC))
    if admission.reservation is None:
        raise refusal_error(admission)
    admitted = WorkerAction(admission.reservation.id)
    try:
        yield admitted
    finally:
        if not admitted.taken:
            try:
                async with runtime.database.session() as session:
                    await runtime.credits.release_by_id(
                        session,
                        subscription,
                        reservation_id=admitted.reservation_id,
                        at=datetime.now(UTC),
                    )
            except Exception:
                logger.warning(
                    "An action no worker took could not be released; the sweep will close it",
                    exc_info=True,
                    extra={"reservation_id": str(admitted.reservation_id)},
                )


async def _provision(
    request: Request,
    runtime: AccountsRuntime,
    identity: VerifiedIdentity,
    now: datetime,
) -> User:
    """Create the account on first authenticated request, through §6.3's ladder."""
    headers = request.headers
    host = request.client.host if request.client is not None else None
    trusted = runtime.settings.trusted_proxy_networks
    fingerprint = fingerprint_from(headers, host, trusted_networks=trusted)

    async with runtime.database.session() as session:
        correlation = await DeviceSignalRepository(session).correlate(
            fingerprint, runtime.thresholds, now
        )
        if correlation.rung is not EscalationRung.CLEAR:
            # Another request of this same sign-up may have made the account since this one looked
            # for it, and that account is then one of those counted.
            made = await find_by_identity(session, identity.provider, identity.subject)
            if made is not None:
                session.expunge(made)
                return made

    if correlation.rung is EscalationRung.SOFT_BLOCK:
        await _refuse(runtime, fingerprint, AbuseSignal.DEVICE_FINGERPRINT_REUSE, now)
        raise errors.account_restricted()

    if correlation.rung is EscalationRung.CHALLENGE:
        token = headers.get(TOKEN_HEADER)
        if token is None:
            # Asking for the check is not failing it: this answer is how a client learns to show
            # one. The attempt is recorded, and nothing is flagged.
            async with runtime.database.session() as session:
                await DeviceSignalRepository(session).record(fingerprint, now)
            raise errors.captcha_required()
        # Only a client's own address may be handed to the challenge. Cloudflare compares
        # `remoteip` against the one it saw, so a proxy's address would be a comparison
        # against the wrong party; `None` leaves the check to the token alone, which is
        # what the optional field is for.
        verified = await runtime.turnstile.verify(
            token, attributable_address(headers, host, trusted_networks=trusted)
        )
        if not verified:
            await _refuse(runtime, fingerprint, AbuseSignal.CAPTCHA_FAILED, now)
            raise errors.captcha_required()

    try:
        async with runtime.database.session() as session:
            created = await create_account(
                session,
                provider=identity.provider,
                subject=identity.subject,
                email=identity.email,
                email_verified=identity.email_verified,
                email_asserted_at=identity.issued_at,
                fingerprint=fingerprint,
                now=now,
                # An OAuth sign-up carries no language of its own (`identity.signed_up_with_email`),
                # so the account starts in the one this request was sent in: the client names its
                # interface language in `Accept-Language` on every request.
                signed_up_in=identity.signed_up_in
                or language_from_accept(headers.get("accept-language")),
                name=identity.name,
            )
            # Detached deliberately: the object outlives the session that made it, and a
            # detached instance cannot later emit a query against a connection that has
            # already gone back to the pool.
            session.expunge(created)
        return created
    except IntegrityError:
        # Two first requests for one token raced and the other won. The unique
        # constraint on `(provider, provider_subject)` is what made that a database
        # error instead of two accounts, and re-reading is what makes it invisible to
        # the student whose client simply fired two calls on load.
        async with runtime.database.session() as session:
            existing = await find_by_identity(session, identity.provider, identity.subject)
        if existing is None:  # pragma: no cover — the constraint that fired was another
            raise
        logger.info("Concurrent first request resolved to the winning account")
        return existing


async def _refuse(
    runtime: AccountsRuntime,
    fingerprint: RequestFingerprint,
    signal: AbuseSignal,
    now: datetime,
) -> None:
    """Record a refused signup and its Track A event, in one transaction."""
    async with runtime.database.session() as session:
        await record_blocked_signup(session, fingerprint=fingerprint, signal=signal, now=now)


def _brings_newer_address(identity: VerifiedIdentity, user: User) -> bool:
    """Whether the token names another address than `user` has, and was issued after that one's."""
    return (
        bool(identity.email)
        and identity.email != user.email
        and (user.email_asserted_at is None or identity.issued_at > user.email_asserted_at)
    )


async def _reconcile(runtime: AccountsRuntime, user: User, identity: VerifiedIdentity) -> User:
    """Carry forward what the provider now asserts about the address.

    Two facts, and only in one direction each. **Verification is set, never cleared:**
    the provider is the authority on whether an address was proved, and a token that
    happens to omit the claim must not close a gate the student already passed. **The
    address itself is kept current**, so `users.email` does not silently rot into what
    it was at signup, and only by a token issued after the one it came from: another
    device's older token still names the address as it was, and must not put it back.

    `institutional_email_detected` is deliberately *not* recomputed. §5.1 makes it a
    two-stage check at signup — a registration-time fact — and recomputing it here would
    make a field that unlocks nothing change under a student for no observable reason.
    """
    verified_now = identity.email_verified and user.email_verified_at is None
    if not (verified_now or _brings_newer_address(identity, user)):
        return user

    async with runtime.database.session() as session:
        # Read again under its lock, and only these columns written: this copy may be older than
        # a deletion, a settings change or a newer address that has since committed.
        held = await session.get(User, user.id, with_for_update={"key_share": True})
        if held is None:  # pragma: no cover — accounts are never removed, only marked deleted
            return user
        if identity.email_verified and held.email_verified_at is None:
            held.email_verified_at = datetime.now(UTC)
        if _brings_newer_address(identity, held):
            held.email = identity.email
            held.email_asserted_at = identity.issued_at
        await session.flush()
        session.expunge(held)
        return held


async def count_request(
    runtime: AccountsRuntime, *parts: str, limit: int, window: timedelta, label: str
) -> None:
    """Count one request against `parts`' window, or refuse it with a bare `429` (§6.4).

    **With Redis unreachable the request is served uncounted.** Every authenticated route passes
    through here, so refusing would turn the loss of an abuse control into the loss of the
    product; what a request may spend is held in Postgres, not here.
    """
    try:
        decision = await runtime.limiter.check(*parts, limit=limit, window=window, label=label)
    except BROKER_UNAVAILABLE:
        logger.warning(
            "The rate limiter is unreachable; the request is served uncounted",
            exc_info=True,
            extra={"rate_limit_label": label},
        )
        return
    if not decision.allowed:
        raise errors.rate_limited(decision.retry_after_seconds)


async def require_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    """Resolve `(user, entitlements)` for this request, or refuse it (§5.3).

    Required by every route outside `PUBLIC_PATHS`. Deny-by-default means exactly that:
    a route that does not depend on this does not get a principal, and a route that does
    cannot be reached without one.

    A request that would change something is also refused until the account has accepted the
    Terms and the Privacy Policy in force (§5.7).
    """
    return await _resolve_principal(
        request, credentials, needs_consent=request.method not in READING_METHODS
    )


async def require_principal_before_consent(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    """`require_principal`, admitting an account that has not agreed to the texts in force (§5.7).

    For the few changes a person who has not agreed, or does not, must still be able to make:
    agreeing, choosing the language to read in, taking their work out, and stopping a task or other
    work already asked for. A route that allows only part of what it does then asks
    `require_consent` for the rest. And for the two `POST`s that change nothing and show existing
    work: a diagram's pictures and a source's citation. Ending what they pay for has
    `require_settling_principal`, and the deletion `require_departing_principal`. Every other
    refusal is `require_principal`'s own.
    """
    return await _resolve_principal(request, credentials)


async def require_settling_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    """`require_principal`, admitting an account an operator has shut out (§5.8), and asking for no
    consent. For the routes that end what a person pays for: nobody is kept paying for an account
    they may not use."""
    return await _resolve_principal(request, credentials, admit_shut_out=True)


async def require_departing_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    """`require_principal`, admitting an account that is already deleted. `DELETE /v1/me` only.

    A deletion whose answer was lost — a timeout, a `5xx` after the commit — is retried by the
    client, and the retry is the same request, not a second decision: it is answered as the
    first was, and changes nothing (`accounts.service.soft_delete`). Refusing it as a deleted
    account would tell a student whose account is gone that deleting it failed, with no request
    left that could ever succeed. Every other refusal — the token, the rate limit, the signup
    ladder — is `require_principal`'s own, and every other route still refuses a deleted account.
    It needs no consent either: leaving is one of the two answers to being asked for it (§5.7). And
    an account an operator has shut out may still be deleted by the person it belongs to (§5.8).
    """
    return await _resolve_principal(request, credentials, admit_deleted=True, admit_shut_out=True)


async def _resolve_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    *,
    admit_deleted: bool = False,
    admit_shut_out: bool = False,
    needs_consent: bool = False,
) -> Principal:
    runtime = runtime_of(request)
    if credentials is None or not credentials.credentials:
        raise errors.unauthenticated()

    try:
        identity = await runtime.identity.verify(credentials.credentials)
    except IdentityVerificationError as error:
        logger.info("Bearer token rejected", extra={"rejection_reason": error.reason})
        raise errors.unauthenticated() from error

    await count_request(
        runtime,
        "principal",
        identity.provider,
        identity.subject,
        limit=runtime.rate_limit_per_minute,
        window=RATE_LIMIT_WINDOW,
        label="principal",
    )

    now = datetime.now(UTC)
    async with runtime.database.session() as session:
        user = await find_by_identity(session, identity.provider, identity.subject)
        if user is not None:
            session.expunge(user)

    if user is None:
        user = await _provision(request, runtime, identity, now)
    else:
        user = await _reconcile(runtime, user, identity)
    if identity.picture_url is not None and user.deleted_at is None:
        # §16.6: the provider's picture is fetched the first time each address is seen — at the
        # account's first request, and after a sign-in that brings a new one. Nothing happens on
        # this request in the ordinary case, and the fetch itself never runs on it.
        user = await pictures.offer_provider_picture(runtime.database, user, identity.picture_url)

    return await admitted(
        request,
        runtime,
        user,
        admit_deleted=admit_deleted,
        admit_shut_out=admit_shut_out,
        needs_consent=needs_consent,
    )


async def admitted(
    request: Request,
    runtime: AccountsRuntime,
    user: User,
    *,
    admit_deleted: bool = False,
    admit_shut_out: bool = False,
    needs_consent: bool = False,
) -> Principal:
    """`user` as a principal, or the refusal its account's standing calls for.

    Everything the boundary asks once it knows who is calling, whichever credential said so: a
    session's token here, or a key of the Eulen Kit (`accounts.kit_keys`).
    """
    # Stashed before any further refusal, so an error raised from here on is rendered in
    # the student's own language rather than falling back to `Accept-Language` (§22.1).
    setattr(request.state, errors.REQUEST_LANGUAGE_ATTRIBUTE, user.preferred_language)

    if user.deleted_at is not None and not admit_deleted:
        raise errors.account_deleted()
    if user.is_shut_out and not admit_shut_out:
        raise errors.account_closed() if user.closed_at is not None else errors.account_suspended()

    # §5.3's third element. One indexed read, on a table most accounts have no row in —
    # a free student who has never opened the billing page resolves to a transient Idle
    # subscription without one, which is why this is cheap enough to do per request and
    # why doing it per request is what keeps a plan change effective immediately rather
    # than on the next sign-in.
    async with runtime.database.session() as session:
        if needs_consent:
            reason = (await consent.standing(session, user.id)).reason
            if reason is not None:
                raise errors.consent_required(reason, consent.VERSION)
        subscription = await resolve_subscription(session, user.id)
        session.expunge_all()

    return Principal(
        user=user,
        entitlements=Entitlements(
            email_verified=user.email_verified_at is not None,
            subscription=subscription,
            capabilities=entitlements_for(subscription),
            dormant=is_dormant(subscription),
        ),
    )


async def consent_reason(request: Request, user_id: uuid.UUID) -> consent.ConsentReason | None:
    """Why the account has to be asked for consent, or `None` where it has given it (§5.7)."""
    async with runtime_of(request).database.session() as session:
        return (await consent.standing(session, user_id)).reason


async def require_consent(request: Request, user_id: uuid.UUID) -> None:
    """Refuse what this route does only for an account that has agreed, on a route that lets the
    others in for something else (`require_principal_before_consent`)."""
    reason = await consent_reason(request, user_id)
    if reason is not None:
        raise errors.consent_required(reason, consent.VERSION)


PrincipalDep = Annotated[Principal, Depends(require_principal)]
"""The annotation every authenticated route parameter uses."""

PrincipalBeforeConsentDep = Annotated[Principal, Depends(require_principal_before_consent)]
"""The annotation of the routes an account may use before it has agreed to the texts (§5.7)."""

SettlingPrincipalDep = Annotated[Principal, Depends(require_settling_principal)]
"""The annotation of the routes that end what a person pays for (§5.7, §5.8)."""

DepartingPrincipalDep = Annotated[Principal, Depends(require_departing_principal)]
"""The annotation `DELETE /v1/me`'s principal uses, and no other route's."""


async def require_credit_consumption(principal: PrincipalDep) -> Principal:
    """§6.2's gate: the principal, refused if it may not consume credits.

    Separate from `require_principal` because the two answer different questions and
    §6.2 is explicit about the difference: **an unverified account may sign in and see
    the product shell**, and only credit consumption is blocked. Folding the check into
    the resolver would lock an unverified student out of their own settings, which is
    both wrong and the opposite of what an email-verification nudge is for.

    Still only §6.2's gate, and deliberately. Phase 4 added the tier matrix and the
    credit windows, and neither belongs here: an unverified email blocks *all* credit
    consumption, while a tier gate and an exhausted window block one action and are
    answered by `CreditService.reserve` with the specific, honest refusal §18.8 requires.
    A dependency that refused everything for any of the three reasons would collapse
    three distinct facts into one error, which is what §26.3 exists to prevent.
    """
    if not principal.entitlements.may_consume_credits:
        raise errors.email_unverified()
    return principal


ConsumingPrincipalDep = Annotated[Principal, Depends(require_credit_consumption)]
"""The annotation a cost-incurring route parameter uses, from Phase 5 onward."""

IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key", max_length=255)]
"""A client's key for one request (§26.3), so a retry after an ambiguous failure is the same
one. As long as Stripe allows, which is well inside what a unique index can hold."""


async def enforce_workload_limit(
    request: Request, principal: Principal, *, action: str, setting: str
) -> None:
    """Count one costly action against its own hourly, per-account limit (§6.4).

    §6.4's per-minute limiter is a general abuse control; it does not bound how much *work*
    one account can queue. The expensive routes — an export render, a reference sync, an
    upload — each cost orders of magnitude more than a read, so each gets its own window and a
    single account cannot make the shared workers do an hour's work in a minute.

    **An infrastructure control, not metering.** Over it is a bare `429` with no copy
    (`rate_limited`), because it is sized so that no honest student reaches it — the failure
    mode of the two being conflated is a student reading a hiccup as a billing wall (§6.4,
    §18). The limit is read from `action`'s configured setting rather than passed in, so the
    number lives in one place (`config.base`).
    """
    runtime = runtime_of(request)
    await count_request(
        runtime,
        "workload",
        action,
        str(principal.user_id),
        limit=getattr(runtime.settings, setting),
        window=timedelta(hours=1),
        # The action is what an operator needs; the account id is not logged with it, so the
        # line stays about *which* workload is being hammered rather than *who* is hammering it.
        label=f"workload:{action}",
    )
