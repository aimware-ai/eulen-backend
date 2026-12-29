"""Scheduled accounts maintenance: the hold sweep, the watch on the identity provider's keys, and
the end of granted plans whose date has passed.

**The hold sweep (§11.3, §18.5, §24.4)** closes what metered work leaves open. Three kinds of
open state outlive the work that made them, and all three are credits a student cannot spend
until something closes them:

- **A turn's retention.** A settled chat turn keeps credits back for its memory judge and
  title (§11.3). They run after the answer and charge against it; what they leave is
  returned once `auxiliary_retention_seconds` has passed — here.
- **A stranded hold.** A process that dies mid-action leaves its hold open. Nothing this
  product runs outlives `metering_concurrency_lease_seconds`, so a hold still open past it
  will never be closed by its work; it is released in full, whatever it had recorded
  becoming Eulen's (`CreditService.release_stranded`).
- **A movement that is still owed.** Every signed balance change is recorded on its own row
  and landed after the transaction that authorised it commits (`eulen.accounts.movements`).
  A process killed between that commit and its after-commit work leaves the row `pending`
  and the effect unlanded; the sweep applies whatever is still owed. This is the backstop
  that makes the outbox durable rather than merely logged — without it a crash costs a
  student a grant they paid for.

**The identity watch (§5.2, §24.4)** is the backend's own check on the service that issues the
tokens it verifies. The provider rotates its signing keys inside its own container, from state on a
volume only that container can see (`vendors/supabase_auth/`), so the one thing this scheduler
*can* do about that rotation is look at what the provider publishes — which is also the only thing
a student's request depends on. It fetches the JWKS the verifier fetches and refuses the shapes
that end in a failed sign-in or a leak: nothing usable to verify with, a key with no `kid`, a key
set that is accumulating because retirement has stopped, and any private key material in a
document that is public by definition. A failure is raised to ARQ, which is how every scheduled
job here reports one (§24.3); the provider's own alarms are the other half, and neither depends on
the other being configured.

**The grant sweep (§19.7, §24.4)** ends each plan staff gave free once the date it was given
until has passed (`grants.sweep`). A job of its own, not a step of the seat sweep: that one is
billing's and waits on Stripe, and a grant's end needs only the database.

**Every job schedules its successor before it does any work** (§24.4), for the reason
`security/jobs.py` records: a job that exhausted its retries must cost one skipped run,
never the schedule. **Idempotent**: the sweep's closures lock the action's row and act only on
the state they expect, the watch only reads, and a grant is ended under its plan's lock, once.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx2
import jwt

from config.base import AppSettings
from eulen.accounts import grants
from eulen.accounts.credits import CreditService
from eulen.accounts.identity import SIGNING_ALGORITHMS
from eulen.data.engine import Database
from eulen.data.scheduling import DueWorkRepository, ensure_system_schedule
from eulen.security.jobs import CONTEXT_DATABASE, CONTEXT_HTTP, CONTEXT_SETTINGS

logger = logging.getLogger(__name__)

SWEEP_HOLDS: Final = "sweep_holds"
"""The job's name — the ARQ registry, `due_work.kind`, and the recurring row's
`reference`."""

SWEEP_INTERVAL: Final = timedelta(minutes=5)
"""How often the sweep runs: a retention is returned within five minutes of its expiry,
and a stranded hold within five minutes of its lease."""

CONTEXT_METERING: Final = "metering"
"""Key under which the worker parks the process's `CreditService`."""

WATCH_IDENTITY: Final = "watch_identity_provider"
"""The identity watch's name — the ARQ registry, `due_work.kind`, and the recurring row's
`reference`."""

WATCH_INTERVAL: Final = timedelta(minutes=15)
"""How often the provider's published keys are inspected.

A signing key is replaced every few weeks and the verifier caches the document for ten minutes, so
nothing this watches changes faster than a quarter of an hour matters; it is frequent enough that
an unreachable provider is noticed before the cache that has been hiding it has run out twice."""

WATCH_TIMEOUT_SECONDS: Final = 10.0
"""How long the fetch may take. The verifier's own is five; this is not on a request path, so it
waits long enough to tell a slow provider from an absent one."""

MAX_PUBLISHED_KEYS: Final = 3
"""The most keys the provider's rotation ever publishes at once.

Its design is one key per state — `pending`, `active`, `retiring` — so a fourth is a key that was
meant to be dropped and was not (`vendors/supabase_auth/rotation/__init__.py`). The number lives
here as well as there because the backend cannot import the provider's package, and the two are
only ever compared through the document the provider publishes."""

SWEEP_GRANTS: Final = "sweep_expired_grants"
"""The grant sweep's name — the ARQ registry, `due_work.kind`, and the recurring row's
`reference`."""

GRANT_SWEEP_INTERVAL: Final = timedelta(minutes=15)
"""How often expired grants are ended: a granted plan outlives its date by a quarter of an hour
at most, which is what a seat's end is held to (`billing.jobs.SEAT_SWEEP_INTERVAL`)."""

_PRIVATE_MEMBERS: Final = frozenset({"d", "p", "q", "dp", "dq", "qi", "k"})
"""JWK members that exist only in private or symmetric keys (RFC 7518 §6): a published key set
that carries any of them has published a secret."""


class IdentityWatchError(RuntimeError):
    """The identity provider's published keys cannot be relied on; the message says why."""


async def sweep_holds(ctx: dict[str, Any]) -> str:
    """Return expired retentions, release stranded holds, land what is still owed, reschedule.

    The three closures run in the order the states appear: a retention that expires now may
    release a hold, a hold released now queues a movement, and the movement sweep lands
    whatever those two left behind — including anything an earlier run committed and then
    died before applying. Each is idempotent, so a sweep that is interrupted and re-run by
    ARQ's retry closes only what the first attempt did not.
    """
    metering: CreditService = ctx[CONTEXT_METERING]
    database: Database = ctx[CONTEXT_DATABASE]
    now = datetime.now(UTC)
    async with database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_HOLDS, now + SWEEP_INTERVAL, reference=SWEEP_HOLDS
        )
    closed = await metering.close_retentions(now)
    released = await metering.release_stranded(now)
    applied = await metering.movements.sweep(now)
    if closed or released or applied:
        logger.info(
            "Metering holds swept",
            extra={
                "retentions_closed": closed,
                "holds_released": released,
                "movements_applied": applied,
            },
        )
    return f"retentions_closed={closed} holds_released={released} movements_applied={applied}"


def inspect_key_set(document: object) -> list[str]:
    """Everything wrong with a published key set, as sentences; empty means it is fit to use.

    Pure, so the shapes are testable without a provider. It judges the document the way the verifier
    reads it (`identity.py`): a key counts only if PyJWT can load it *and* its algorithm is one the
    verifier accepts, because a key the verifier would never use is not a key.
    """
    keys = document.get("keys") if isinstance(document, dict) else None
    if not isinstance(keys, list) or not keys:
        return ["the key set is empty or malformed: no token can be verified"]

    problems: list[str] = []
    usable_ids: list[str] = []
    for entry in keys:
        if not isinstance(entry, dict):
            problems.append("a key in the set is not an object")
            continue
        leaked = sorted(_PRIVATE_MEMBERS & entry.keys())
        if leaked:
            problems.append(
                f"key {entry.get('kid', '<no kid>')} publishes private members {leaked}: "
                "treat the key as compromised"
            )
            continue
        try:
            algorithm = jwt.PyJWK(entry).algorithm_name
        except (jwt.PyJWTError, KeyError, TypeError, ValueError):
            # An entry PyJWT cannot load — an unknown algorithm, a missing member — is not a
            # key the verifier could use, whichever way it is malformed.
            continue
        if algorithm not in SIGNING_ALGORITHMS:
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid:
            problems.append(f"a {algorithm} key has no kid, so no token can name it")
            continue
        usable_ids.append(kid)

    if not usable_ids:
        problems.append(
            f"no key in the set is one the verifier accepts ({', '.join(SIGNING_ALGORITHMS)})"
        )
    duplicated = sorted(kid for kid, count in Counter(usable_ids).items() if count > 1)
    if duplicated:
        problems.append(f"kids published more than once: {duplicated}")
    if len(usable_ids) > MAX_PUBLISHED_KEYS:
        problems.append(
            f"{len(usable_ids)} keys are published, more than the {MAX_PUBLISHED_KEYS} a rotation "
            "ever holds: retirement has stopped"
        )
    return problems


async def watch_identity_provider(ctx: dict[str, Any]) -> str:
    """Fetch the provider's JWKS, inspect it, and schedule the next look.

    Raises `IdentityWatchError` when the keys cannot be relied on, so ARQ records the failure and
    the error reaches Sentry like any other scheduled job's. A deployment with no provider
    configured (local development, tests) is not a failure and is reported as such.
    """
    database: Database = ctx[CONTEXT_DATABASE]
    http: httpx2.AsyncClient = ctx[CONTEXT_HTTP]
    settings: AppSettings = ctx[CONTEXT_SETTINGS]
    now = datetime.now(UTC)
    async with database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            WATCH_IDENTITY, now + WATCH_INTERVAL, reference=WATCH_IDENTITY
        )

    if settings.identity_jwks_url is None:
        return "no identity provider configured"
    try:
        response = await http.get(settings.identity_jwks_url, timeout=WATCH_TIMEOUT_SECONDS)
        response.raise_for_status()
        document: object = response.json()
    except (httpx2.HTTPError, ValueError) as error:
        raise IdentityWatchError(
            f"the identity provider's key set could not be fetched: {type(error).__name__}"
        ) from error

    problems = inspect_key_set(document)
    if problems:
        raise IdentityWatchError("; ".join(problems))
    published = len(document["keys"]) if isinstance(document, dict) else 0
    logger.info("Identity provider keys inspected", extra={"published_keys": published})
    return f"{published} keys published"


async def sweep_expired_grants(ctx: dict[str, Any]) -> int:
    """End every granted plan whose date has passed, and reschedule (§19.7). How many it ended.

    Raises `grants.GrantSweepError` where an account's grant could not be ended: every other
    account was still tried, and the failure reaches ARQ as every scheduled job's does."""
    database: Database = ctx[CONTEXT_DATABASE]
    now = datetime.now(UTC)
    async with database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_GRANTS, now + GRANT_SWEEP_INTERVAL, reference=SWEEP_GRANTS
        )
    ended = await grants.sweep(database, now)
    if ended:
        logger.info("Expired grants ended", extra={"ended_count": ended})
    return ended


async def ensure_accounts_schedules(database: Database, now: datetime) -> None:
    """Make sure each accounts job has a pending row (§24.4).

    The hold sweep is due immediately, so a restart after an incident returns what the incident
    stranded at once; the identity watch is due immediately for the mirror reason, so a deploy that
    broke the provider's keys is noticed on the dispatcher's first poll rather than a quarter of an
    hour later; and the grant sweep is, so a grant that expired while nothing ran ends at once."""
    for kind in (SWEEP_HOLDS, WATCH_IDENTITY, SWEEP_GRANTS):
        await ensure_system_schedule(database, kind, now)


__all__ = [
    "CONTEXT_METERING",
    "GRANT_SWEEP_INTERVAL",
    "MAX_PUBLISHED_KEYS",
    "SWEEP_GRANTS",
    "SWEEP_HOLDS",
    "SWEEP_INTERVAL",
    "WATCH_IDENTITY",
    "WATCH_INTERVAL",
    "IdentityWatchError",
    "ensure_accounts_schedules",
    "inspect_key_set",
    "sweep_expired_grants",
    "sweep_holds",
    "watch_identity_provider",
]
