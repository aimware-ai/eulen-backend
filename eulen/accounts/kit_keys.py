"""The Eulen Kit's keys: the row, the secret, and the boundary a request with one passes (§5.9).

A key lets a program of its owner's ask Eulen for work over the Kit's own surface (`/kit/v1`).
It is the second credential of this backend and a narrower one than a session: it opens that
surface and nothing else, and a session's token does not open that surface.

**The secret is shown once and never held.** What is stored is its SHA-256 and its last four
characters. A fast hash is enough because the secret is 32 random bytes: there is nothing to guess,
so nothing for a slow hash to slow down, and a request has to be checked on every call.

**Everything else about a request is the account's** (`dependencies.admitted`): the same account
standing, consent, verified email and plan as the app asks for. So a key gives no way round a
limit, and a plan that pauses pauses its keys without a row changing (§32.58): `status_of` computes
it, and a resume wakes them.

**Knows me** is the key's one switch. Off, which is how every key starts, nothing about the owner
reaches a model or an answer: `stranger` is the account as that work sees it.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Final

from fastapi import Depends, Request
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.dependencies import (
    RATE_LIMIT_WINDOW,
    Entitlements,
    Principal,
    admitted,
    count_request,
    runtime_of,
)
from eulen.accounts.ledger import lock_account
from eulen.accounts.models import KitKey, Language, User

logger = logging.getLogger(__name__)

PREFIX: Final = "eulen_kit_"
"""What every secret begins with, so a key pasted where it should not be is recognisable."""

_SECRET_BYTES: Final = 32
_SECRET: Final = re.compile(rf"{PREFIX}[A-Za-z0-9_-]{{43}}")

MAX_ACTIVE_KEYS: Final = 10
"""How many keys that still work one account may have."""

MAX_NAME_CHARACTERS: Final = 80

LAST_USED_RESOLUTION: Final = timedelta(minutes=1)
"""How exact `last_used_at` is, so a busy key writes its row once a minute and not every call."""


class KitKeyStatus(StrEnum):
    """Whether a key works, as its owner is shown it."""

    ACTIVE = "active"
    PAUSED = "paused"
    """The key is sound and the account's plan does not include the Kit now."""

    EXPIRED = "expired"
    REVOKED = "revoked"


@dataclass(frozen=True, slots=True)
class KitPrincipal:
    """Who a Kit request acts for, and the key it came with."""

    principal: Principal
    """The owner's account and what it may do, exactly as the app resolves it."""

    key: KitKey
    """Detached: read it, never write through it."""

    secret: str = field(repr=False)
    """What the caller presented, for `seal` alone."""

    def seal(self, content: bytes) -> bytes:
        """A fingerprint of `content` that only the key itself can make again. The secret is stored
        nowhere, so whoever holds the database has nothing to try a guess against."""
        return hmac.digest(self.secret.encode(), content, "sha256")

    @property
    def user(self) -> User:
        """The owner. What is charged and whose limits apply. **Never hand it to anything that
        builds a prompt**: that takes `reader`."""
        return self.principal.user

    def reader(self, asked: str) -> User:
        """The account as the work may know it: the owner where **Knows me** is on, and otherwise
        a `stranger` asking `asked`."""
        return self.user if self.key.knows_me else stranger(self.user, asked)


_ARABIC: Final = re.compile(r"[\u0600-\u06ff]")
_LATIN: Final = re.compile(r"[A-Za-z]")


def stranger(user: User, asked: str) -> User:
    """`user` with nothing about the person on it: what work that may not know them is given.

    A transient row, never added to a session. It keeps the id, which is charged, and how Eulen is
    set to work (the reasoning levels, and web search, which is the owner's consent). Everything
    else is absent rather than replaced, so a reader that is added later and looks for a name, a
    role, a university or a time zone finds none. The language is the message's own, not the
    account's.
    """
    arabic = len(_ARABIC.findall(asked)) > len(_LATIN.findall(asked))
    return User(
        id=user.id,
        email="",
        preferred_language=Language.AR if arabic else Language.EN,
        reasoning_default=user.reasoning_default,
        council_reasoning_default=user.council_reasoning_default,
        web_search_enabled=user.web_search_enabled,
        web_search_chosen=user.web_search_chosen,
        auto_resume=False,
        university_unlisted=False,
    )


def hashed(secret: str) -> bytes:
    """What a secret is stored and looked up by."""
    return hashlib.sha256(secret.encode()).digest()


def status_of(key: KitKey, *, entitled: bool, now: datetime) -> KitKeyStatus:
    """Whether `key` works now. `entitled` is whether the account's plan includes the Kit."""
    if key.revoked_at is not None:
        return KitKeyStatus.REVOKED
    if key.expires_at is not None and key.expires_at <= now:
        return KitKeyStatus.EXPIRED
    return KitKeyStatus.ACTIVE if entitled else KitKeyStatus.PAUSED


async def _require_room(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> None:
    """Refuse at `MAX_ACTIVE_KEYS` keys that still work, counted under the account's lock so two
    requests cannot both take the last place."""
    await lock_account(session, user_id)
    held = await session.scalar(
        select(func.count())
        .select_from(KitKey)
        .where(
            KitKey.user_id == user_id,
            KitKey.revoked_at.is_(None),
            or_(KitKey.expires_at.is_(None), KitKey.expires_at > now),
        )
    )
    if (held or 0) >= MAX_ACTIVE_KEYS:
        raise errors.kit_key_limit(MAX_ACTIVE_KEYS)


async def create(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    name: str,
    knows_me: bool,
    expires_at: datetime | None,
    now: datetime,
) -> tuple[KitKey, str]:
    """A new key and its secret, which is returned here and never again.

    Refused where there is no room for it (`_require_room`).
    """
    await _require_room(session, user_id, now)
    secret = PREFIX + secrets.token_urlsafe(_SECRET_BYTES)
    key = KitKey(
        user_id=user_id,
        name=name,
        secret_hash=hashed(secret),
        last_four=secret[-4:],
        knows_me=knows_me,
        expires_at=expires_at,
    )
    session.add(key)
    await session.flush()
    return key, secret


async def set_end(
    session: AsyncSession, key: KitKey, expires_at: datetime | None, *, now: datetime
) -> None:
    """When `key` stops working. One that had stopped works again, if there is room for it."""
    if key.expires_at is not None and key.expires_at <= now:
        await _require_room(session, key.user_id, now)
    key.expires_at = expires_at


async def listed(session: AsyncSession, user_id: uuid.UUID) -> Sequence[KitKey]:
    """The account's keys, newest first, revoked ones included."""
    found = await session.scalars(
        select(KitKey)
        .where(KitKey.user_id == user_id)
        .order_by(KitKey.created_at.desc(), KitKey.id.desc())
    )
    return found.all()


async def owned(
    session: AsyncSession, user_id: uuid.UUID, key_id: uuid.UUID, *, to_change: bool = False
) -> KitKey:
    """One of the account's keys, or `not_found` (§21.2). `to_change` holds it until the
    transaction ends, which waits for a request that is being admitted with it."""
    wanted = select(KitKey).where(KitKey.id == key_id, KitKey.user_id == user_id)
    key = await session.scalar(wanted.with_for_update(key_share=True) if to_change else wanted)
    if key is None:
        raise errors.not_found()
    return key


def _presented(request: Request) -> str:
    """The secret a request carries, in either of the two places the protocols put it."""
    scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
    secret = request.headers.get("x-api-key") or (bearer if scheme.lower() == "bearer" else "")
    if _SECRET.fullmatch(secret.strip()) is None:
        # A session's token ends here too: it is not a key, whoever it belongs to.
        raise errors.kit_key_invalid()
    return secret.strip()


async def require_kit_principal(request: Request) -> KitPrincipal:
    """Resolve the key and its account for this request, or refuse it. Every `/kit/v1` route.

    The secret's shape is checked before anything is read, then the key, then how often it is
    used, then the account: gone, shut out, not agreed to the texts, unverified, or on a plan
    without the Kit. The last is a paused key, and its refusal says so.

    **A `GET` is held to all of it.** Nothing the Kit serves is worth reading from an account that
    may not use it, and a program is not a person who has to be let in to agree to something.
    """
    runtime = runtime_of(request)
    if not runtime.settings.kit_enabled:
        raise errors.not_found()
    secret = _presented(request)
    now = datetime.now(UTC)
    async with runtime.database.session() as session:
        row = (
            await session.execute(
                select(KitKey, User)
                .join(User, User.id == KitKey.user_id)
                .where(KitKey.secret_hash == hashed(secret))
            )
        ).first()
        if row is None:
            raise errors.kit_key_invalid()
        key, user = row
        session.expunge_all()
    if key.revoked_at is not None:
        raise errors.kit_key_invalid()

    for part, limit in (
        (("kit_key", str(key.id)), runtime.settings.kit_rate_limit_per_key_per_minute),
        (("kit_account", str(user.id)), runtime.settings.kit_rate_limit_per_account_per_minute),
    ):
        await count_request(runtime, *part, limit=limit, window=RATE_LIMIT_WINDOW, label=part[0])

    principal = await admitted(request, runtime, user, needs_consent=True)
    if key.expires_at is not None and key.expires_at <= now:
        raise errors.kit_key_expired()
    if not principal.entitlements.may_consume_credits:
        raise errors.email_unverified()
    if not includes_kit(principal.entitlements):
        raise errors.kit_key_paused()
    await _used(request, key, now)
    return KitPrincipal(principal=principal, key=key, secret=secret)


def includes_kit(entitlements: Entitlements) -> bool:
    """Whether the plan in force includes the Kit (§10.2's matrix)."""
    return entitlements.capabilities.kit


async def _used(request: Request, key: KitKey, now: datetime) -> None:
    if key.last_used_at is not None and now - key.last_used_at < LAST_USED_RESOLUTION:
        return
    async with runtime_of(request).database.session() as session:
        await session.execute(update(KitKey).where(KitKey.id == key.id).values(last_used_at=now))


KitPrincipalDep = Annotated[KitPrincipal, Depends(require_kit_principal)]
"""The annotation every `/kit/v1` route parameter uses."""


__all__ = [
    "MAX_ACTIVE_KEYS",
    "MAX_NAME_CHARACTERS",
    "PREFIX",
    "KitKey",
    "KitKeyStatus",
    "KitPrincipal",
    "KitPrincipalDep",
    "create",
    "includes_kit",
    "listed",
    "owned",
    "require_kit_principal",
    "set_end",
    "status_of",
    "stranger",
]
