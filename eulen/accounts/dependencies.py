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

**What is resolved here, and what arrives in Phase 4.** §5.3 describes one dependency
resolving `(user, subscription, entitlements)`. Subscriptions, tiers and the credit
system are §18 and §19, which the plan sequences to Phase 4; what exists to resolve at
this phase is the user and the entitlement facts this phase owns — §6.2's
email-verification gate and §4.6's account soft delete. Phase 4 extends `Principal` with
the subscription and the tier rather than introducing a second dependency, because two
resolvers would be two answers to "what may this request do".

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
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import IntegrityError

from eulen.accounts import errors
from eulen.accounts.identity import (
    IdentityProvider,
    IdentityVerificationError,
    VerifiedIdentity,
)
from eulen.accounts.models import User
from eulen.accounts.service import create_account, find_by_identity, record_blocked_signup
from eulen.data.engine import Database
from eulen.security.abuse import (
    AbuseSignal,
    CorrelationThresholds,
    DeviceSignalRepository,
    EscalationRung,
    RequestFingerprint,
    client_address,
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
        "/docs",
        "/openapi.json",
    }
)
"""Every path that may be reached without a principal.

§5.3 names two: `/health` — here as the two paths §25.5 actually mounts — and the Stripe
webhook, which is authenticated by signature rather than by bearer token and is
therefore exempt from this dependency but not from authentication (§19.2). It is listed
before the route exists so that the exemption is a reviewed decision in this file rather
than a line someone adds to a test in Phase 4.

`/docs` and `/openapi.json` are FastAPI's own schema surface, not product API. They
disclose the *shape* of the API, which a client already knows, and never its internals —
no model name, no retrieval tier, no silo identity, no tool name (§21.2, §26.3).

Adding an entry here is a security decision. It is deliberately a constant in the
authorization module rather than a list in a test, so it appears in the diff of whoever
opens the hole.
"""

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
    """What this request is allowed to do.

    One field at this phase, because one entitlement fact exists at this phase. Phase 4
    adds the tier, the two credit pools and the window state; the shape is a value
    object precisely so that adding them changes this class and no call site that only
    asks `may_consume_credits`.
    """

    email_verified: bool
    """§6.2. An unverified account may sign in and see the product shell."""

    @property
    def may_consume_credits(self) -> bool:
        """§6.2's hard block, expressed as the question callers actually ask.

        Callers ask this rather than reading `email_verified` directly, so that Phase
        4's window exhaustion and tier gates join the answer in one place instead of at
        every consumption site.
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


async def _provision(
    request: Request,
    runtime: AccountsRuntime,
    identity: VerifiedIdentity,
    now: datetime,
) -> User:
    """Create the account on first authenticated request, through §6.3's ladder."""
    headers = dict(request.headers)
    host = request.client.host if request.client is not None else None
    fingerprint = fingerprint_from(headers, host)

    async with runtime.database.session() as session:
        correlation = await DeviceSignalRepository(session).correlate(
            fingerprint, runtime.thresholds, now
        )

    if correlation.rung is EscalationRung.SOFT_BLOCK:
        await _refuse(runtime, fingerprint, AbuseSignal.DEVICE_FINGERPRINT_REUSE, now)
        raise errors.account_restricted()

    if correlation.rung is EscalationRung.CHALLENGE:
        verified = await runtime.turnstile.verify(
            headers.get(TOKEN_HEADER.lower()), client_address(headers, host)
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
                fingerprint=fingerprint,
                now=now,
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


async def _reconcile(runtime: AccountsRuntime, user: User, identity: VerifiedIdentity) -> User:
    """Carry forward what the provider now asserts about the address.

    Two facts, and only in one direction each. **Verification is set, never cleared:**
    the provider is the authority on whether an address was proved, and a token that
    happens to omit the claim must not close a gate the student already passed. **The
    address itself is kept current**, so `users.email` does not silently rot into what
    it was at signup.

    `institutional_email_detected` is deliberately *not* recomputed. §5.1 makes it a
    two-stage check at signup — a registration-time fact — and recomputing it here would
    make a field that unlocks nothing change under a student for no observable reason.
    """
    verified_now = identity.email_verified and user.email_verified_at is None
    address_changed = bool(identity.email) and identity.email != user.email
    if not (verified_now or address_changed):
        return user

    async with runtime.database.session() as session:
        merged = await session.merge(user)
        if verified_now:
            merged.email_verified_at = datetime.now(UTC)
        if address_changed:
            merged.email = identity.email
        await session.flush()
        session.expunge(merged)
        return merged


async def require_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    """Resolve `(user, entitlements)` for this request, or refuse it (§5.3).

    Required by every route outside `PUBLIC_PATHS`. Deny-by-default means exactly that:
    a route that does not depend on this does not get a principal, and a route that does
    cannot be reached without one.
    """
    runtime = runtime_of(request)
    if credentials is None or not credentials.credentials:
        raise errors.unauthenticated()

    try:
        identity = await runtime.identity.verify(credentials.credentials)
    except IdentityVerificationError as error:
        logger.info("Bearer token rejected", extra={"rejection_reason": error.reason})
        raise errors.unauthenticated() from error

    decision = await runtime.limiter.check(
        "principal",
        identity.provider,
        identity.subject,
        limit=runtime.rate_limit_per_minute,
        window=RATE_LIMIT_WINDOW,
    )
    if not decision.allowed:
        raise errors.rate_limited()

    now = datetime.now(UTC)
    async with runtime.database.session() as session:
        user = await find_by_identity(session, identity.provider, identity.subject)
        if user is not None:
            session.expunge(user)

    if user is None:
        user = await _provision(request, runtime, identity, now)
    else:
        user = await _reconcile(runtime, user, identity)

    # Stashed before any further refusal, so an error raised from here on is rendered in
    # the student's own language rather than falling back to `Accept-Language` (§22.1).
    setattr(request.state, errors.REQUEST_LANGUAGE_ATTRIBUTE, user.preferred_language)

    if user.deleted_at is not None:
        raise errors.account_deleted()

    return Principal(
        user=user,
        entitlements=Entitlements(email_verified=user.email_verified_at is not None),
    )


PrincipalDep = Annotated[Principal, Depends(require_principal)]
"""The annotation every authenticated route parameter uses."""


async def require_credit_consumption(principal: PrincipalDep) -> Principal:
    """§6.2's gate: the principal, refused if it may not consume credits.

    Separate from `require_principal` because the two answer different questions and
    §6.2 is explicit about the difference: **an unverified account may sign in and see
    the product shell**, and only credit consumption is blocked. Folding the check into
    the resolver would lock an unverified student out of their own settings, which is
    both wrong and the opposite of what an email-verification nudge is for.

    No route at this phase consumes credits — the first is Phase 5's generation. The
    gate exists now because §0.3's second ordering rule puts the resolver before
    anything user-facing, and because a gate written alongside its first caller is a
    gate written by someone in a hurry.
    """
    if not principal.entitlements.may_consume_credits:
        raise errors.email_unverified()
    return principal


ConsumingPrincipalDep = Annotated[Principal, Depends(require_credit_consumption)]
"""The annotation a cost-incurring route parameter uses, from Phase 5 onward."""
