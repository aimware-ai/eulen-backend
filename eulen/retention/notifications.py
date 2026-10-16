"""§17.4's notifications: durable, factual, and delivered on two channels (§32.56).

**Every notification maps to something genuinely true happening.** That is not a style
note — §17.4 makes it the standing test for whether a category exists at all, and the
enum being closed is what enforces it. Nothing in this module can raise a notification
outside `NotificationCategory`, and there is no member for a broken streak (§17.2).

**The durable row is the notification; the channels are deliveries of it.** §17.4 requires
a student who was offline to see what happened on return, so the row is written first and
both deliveries are attempted after. An unreachable mail provider or an unreachable Redis
therefore costs a delivery, never the fact — and `emailed_at` records which of the two
actually happened.

**A category the student switched off produces nothing at all** — no row, no stream event,
no email. §17.4 makes each category independently toggleable, and writing a row for a
category somebody muted would leave it waiting in `GET /v1/notifications` to be seen
later, which is the same interruption arriving by a slower route.

**Preferences are stored as exceptions.** Notifications are "rare and factual by default"
(§17.4), so the default is on and an account that has never opened its settings has no
rows in `notification_preferences` at all.

**Ordering inside the transaction.** The row is flushed before either delivery is
attempted, so a stream event a client receives always corresponds to a row that exists.
The other order would let a student open a notification that had not been recorded.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.chat.streaming import NotificationStream, notification_event
from eulen.data.engine import Database
from eulen.retention import copy
from eulen.retention.mail import Mailer
from eulen.retention.models import (
    Notification,
    NotificationCategory,
    NotificationChannel,
    NotificationPreference,
)

logger = logging.getLogger(__name__)


APPROACHING_SHARE: Final = Decimal("0.2")
"""How little of a window must remain before §17.4's usage-window notice fires.

**Delegated engineering, stated once.** §18.8 requires disclosure *ahead of* the block and
fixes no threshold. A fifth of a window is where "you have plenty" stops being true and a
student can still finish what they are doing — earlier would make the notice routine, which
is the one thing §17.4's "rare and factual" forbids, and later would arrive too close to
the wall to be a warning at all.

The single sharpest complaint in this product category is an undisclosed mid-task cliff
(`EULEN_COMPETITIVE_LANDSCAPE.md`), and this is the number that stops there being one.
"""


def approaching(remaining: Decimal, capacity: Decimal) -> bool:
    """Whether a window is close enough to empty to say so (§18.8).

    A **share** rather than an absolute, because §18.1's capacities differ by tier: twenty
    credits left means something different on Idle than on Escape, and a fixed figure would
    warn one tier constantly and the other never.

    A capacity of zero is not "approaching" — it is a pool this tier does not have, and
    there is nothing to run out of.
    """
    return capacity > 0 and remaining <= capacity * APPROACHING_SHARE


@dataclass(frozen=True, slots=True)
class ChannelPreference:
    """What a student has decided about one category, on both channels."""

    category: NotificationCategory
    in_app: bool
    email: bool


async def preferences(session: AsyncSession, user_id: uuid.UUID) -> tuple[ChannelPreference, ...]:
    """Every category's current setting, defaults included (§17.4).

    Returns a row per category whether or not the student has stored one, because the
    client renders a complete settings surface and "no stored row" is a *default*, not an
    absence. Resolving the default here rather than in the client is what keeps "rare and
    factual by default" a server-side fact.
    """
    stored = await session.execute(
        select(NotificationPreference).where(NotificationPreference.user_id == user_id)
    )
    overrides = {(row.category, row.channel): row.enabled for row in stored.scalars().all()}
    return tuple(
        ChannelPreference(
            category=category,
            in_app=overrides.get((category, NotificationChannel.IN_APP), True),
            email=overrides.get((category, NotificationChannel.EMAIL), True),
        )
        for category in NotificationCategory
    )


async def set_preference(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    category: NotificationCategory,
    channel: NotificationChannel,
    enabled: bool,
) -> NotificationPreference:
    """Record one decision. Does not commit.

    An upsert on `(user_id, category, channel)`, so a student toggling the same switch
    twice writes one row rather than racing itself into a unique violation. Turning
    something back on writes `true` rather than deleting the row — "I have made a choice
    about this" and "I have never looked" stay distinguishable.
    """
    statement = (
        pg_insert(NotificationPreference)
        .values(
            id=uuid.uuid4(),
            user_id=user_id,
            category=category,
            channel=channel,
            enabled=enabled,
        )
        .on_conflict_do_update(
            index_elements=["user_id", "category", "channel"], set_={"enabled": enabled}
        )
        .returning(NotificationPreference)
    )
    row = (await session.execute(statement)).scalars().one()
    await session.flush()
    return row


async def _enabled(
    session: AsyncSession,
    user_id: uuid.UUID,
    category: NotificationCategory,
    channel: NotificationChannel,
) -> bool:
    """Whether this category may reach this student on this channel. Default on."""
    found = await session.execute(
        select(NotificationPreference.enabled)
        .where(NotificationPreference.user_id == user_id)
        .where(NotificationPreference.category == category)
        .where(NotificationPreference.channel == channel)
    )
    stored = found.scalars().first()
    return True if stored is None else stored


async def listing(
    session: AsyncSession, user_id: uuid.UUID, *, limit: int = 50, unread_only: bool = False
) -> Sequence[Notification]:
    """A student's notifications, newest first (§26.2).

    `unread_only` exists because a client renders a badge as well as a list, and counting
    unread rows client-side would mean fetching every notification a student has ever
    received to render a number.
    """
    statement = (
        select(Notification)
        .where(Notification.user_id == user_id)
        .order_by(Notification.created_at.desc())
        .limit(limit)
    )
    if unread_only:
        statement = statement.where(Notification.read_at.is_(None))
    result = await session.execute(statement)
    return result.scalars().all()


async def mark_read(
    session: AsyncSession, user_id: uuid.UUID, notification_id: uuid.UUID, *, at: datetime
) -> Notification | None:
    """Mark one notification read. Idempotent, and never un-reads.

    A second call does not move `read_at`: when a student read something is a fact about
    the past, and a retry is the same request rather than a second decision — the same
    rule §4.6's account soft delete follows.
    """
    found = await session.execute(
        select(Notification)
        .where(Notification.id == notification_id)
        .where(Notification.user_id == user_id)
    )
    row = found.scalars().first()
    if row is None:
        return None
    if row.read_at is None:
        row.read_at = at
        await session.flush()
    return row


class Notifier:
    """Raises §17.4's notifications on both channels.

    Channels are delivered after commit and cannot roll completed work back. Background
    jobs that must survive a crash between their outcome and its notification use
    `record_for` in that outcome's transaction, then `deliver` after commit. Ordinary
    callers use `raise_for`, which owns the notification's transaction itself.
    """

    def __init__(self, database: Database, stream: NotificationStream, mailer: Mailer) -> None:
        self._database = database
        self._stream = stream
        self._mailer = mailer

    async def raise_for(
        self,
        user_id: uuid.UUID,
        *,
        category: NotificationCategory,
        payload: dict[str, Any],
        at: datetime,
    ) -> Notification | None:
        """Record one notification and deliver it. Returns `None` where it was suppressed.

        Suppressed means one of three honest things: the account is gone, the account is
        soft-deleted — §4.6 hides it from Eulen's future responses, and an email to a
        deleted account is exactly such a response — or the student switched this category
        off in-app. None of the three is a failure and none of them logs as one.
        """
        async with self._database.session() as session:
            row = await self.record_for(session, user_id, category=category, payload=payload)
            if row is not None:
                session.expunge(row)
        if row is not None:
            await self.deliver(row, at=at)
        return row

    async def record_for(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        *,
        category: NotificationCategory,
        payload: dict[str, Any],
    ) -> Notification | None:
        """Record an enabled notification in the caller's transaction; never deliver here."""
        user = await session.get(User, user_id)
        if user is None or user.deleted_at is not None:
            return None
        if not await _enabled(session, user_id, category, NotificationChannel.IN_APP):
            return None
        row = Notification(user_id=user_id, category=category, payload=payload)
        session.add(row)
        await session.flush()
        return row

    async def deliver(self, row: Notification, *, at: datetime) -> None:
        """Attempt channels for an already committed row, respecting current preferences."""
        async with self._database.session() as session:
            user = await session.get(User, row.user_id)
            if user is None or user.deleted_at is not None:
                return
            if not await _enabled(session, row.user_id, row.category, NotificationChannel.IN_APP):
                return
            language, address = user.preferred_language, user.email
            wants_email = await _enabled(
                session, row.user_id, row.category, NotificationChannel.EMAIL
            )
        await self._publish(row.user_id, row)

        if wants_email and self._mailer.is_configured:
            sent = await self._mailer.send(
                to=address,
                subject=copy.subject(row.category, language, **row.payload),
                body=copy.body(row.category, language, **row.payload),
            )
            if sent:
                async with self._database.session() as session:
                    stored = await session.get(Notification, row.id)
                    if stored is not None:
                        stored.emailed_at = at
                        await session.flush()

    async def _publish(self, user_id: uuid.UUID, row: Notification) -> None:
        """Put the notification on §7.5's stream. Never fails the caller.

        The row is already durable by the time this runs, so a Redis outage costs the
        student an immediate ping and nothing else — they see the notification the next
        time they open the app, which is the whole reason §17.4 requires a durable row.
        """
        try:
            await self._stream.publish(
                str(user_id),
                notification_event(
                    notification_id=str(row.id),
                    category=row.category.value,
                    payload=row.payload,
                ),
            )
        except Exception:
            logger.warning(
                "Notification could not be streamed; the durable row stands",
                exc_info=True,
                extra={"notification_category": row.category.value},
            )


__all__ = [
    "ChannelPreference",
    "Notifier",
    "listing",
    "mark_read",
    "preferences",
    "set_preference",
]
