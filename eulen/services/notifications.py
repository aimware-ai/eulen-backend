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

**Each channel is the student's own switch** (§17.4's "independently toggleable"). A
category off in-app is neither streamed nor listed in `GET /v1/notifications` — a listed row
would be the same interruption arriving by a slower route — and a category off for email is
not mailed, and neither decides the other. A category off on **every** channel produces
nothing at all: no row, no event, no email (§32.56). One still on for email alone is recorded
`in_app = false`, because the email needs a durable row to be delivered from and recorded on.

**A notification for one real event is recorded once** (§24.3). A caller that can name the
occurrence — a streak's first day and the rung it reached — passes it, and the unique
`(user_id, category, occurrence)` refuses a second row for it, however many retries or
concurrent workers raise it.

**Preferences are stored as exceptions.** Notifications are "rare and factual by default"
(§17.4), so the default is on and an account that has never opened its settings has no
rows in `notification_preferences` at all.

**Ordering inside the transaction.** The row is flushed before either delivery is
attempted, so a stream event a client receives always corresponds to a row that exists.
The other order would let a student open a notification that had not been recorded.

**On the platform tier, and reached through a port** (`EULEN_MODULAR_MONOLITH.md` §3.4,
D1(b); D3(a)). Four blocks raise notifications — `agent`, `analytics`, `billing` and
`retention` — so the deliverer belongs to none of them, and in `retention` it was four
upward imports. The in-app channel is §7.5's stream, which belongs to `chat` and sits
*above* this tier, so the deliverer names what it needs as `NotificationPublisher` and the
composition root hands it the stream. The copy and the mailer move with it: they are what
the second channel is made of, and no block owns them either.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final, Protocol
from urllib.parse import urlencode

from sqlalchemy import func, literal, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts.email_layout import (
    APP_ICON,
    PAGE_CONTENT_SECURITY_POLICY,
    Action,
    DesignedMessage,
    PageForm,
    render,
    render_page,
)
from eulen.accounts.models import Language, User
from eulen.data.engine import Database
from eulen.services import copy, pagination
from eulen.services.mail import Mailer
from eulen.services.models import (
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
    credits left means something different on Idle than on Max, and a fixed figure would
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
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    limit: int = pagination.DEFAULT_PAGE_SIZE,
    unread_only: bool = False,
    cursor: pagination.Cursor | None = None,
    hidden: frozenset[NotificationCategory] = frozenset(),
) -> pagination.Page[Notification]:
    """A page of a student's in-app notifications, newest first, and where the next starts
    (§26.2, §26.3).

    **Keyset on `(created_at, id)`**, the platform's cursor (`pagination`): a notification
    recorded while the student pages arrives at the head, above their cursor, so no row is
    skipped or shown twice, and rows recorded in one transaction share `created_at` and are
    still totally ordered by `id`. `unread_only` narrows the same order to unread rows. `hidden`
    leaves out the categories the student's plan does not show them.
    """
    statement = (
        select(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.in_app.is_(True),
            Notification.category.not_in(hidden),
            *pagination.after(Notification.created_at, Notification.id, cursor),
        )
        .order_by(Notification.created_at.desc(), Notification.id.desc())
        .limit(limit + 1)
    )
    if unread_only:
        statement = statement.where(Notification.read_at.is_(None))
    result = await session.execute(statement)
    return pagination.paged(
        result.scalars().all(), limit, lambda row: pagination.Cursor(row.created_at, row.id)
    )


async def unread_count(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    hidden: frozenset[NotificationCategory] = frozenset(),
) -> int:
    """How many in-app notifications the student has not read: the number a badge shows.

    A count on the server, because the client counting would mean fetching every
    notification a student has ever received to render one number. Answered from the partial
    index `ix_notifications_user_id_unread`, which holds only unread in-app rows, so its cost
    follows what is unread rather than everything ever received. `hidden` is `listing`'s, so the
    badge never counts a row the list does not show.
    """
    found = await session.execute(
        select(func.count())
        .select_from(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.in_app.is_(True),
            Notification.read_at.is_(None),
            Notification.category.not_in(hidden),
        )
    )
    return int(found.scalar_one())


@dataclass(frozen=True, slots=True)
class ReadThrough:
    """What one "mark read through" did."""

    remaining: int
    """In-app notifications still unread afterwards."""

    read_at: datetime | None
    """The one instant written to every row this call marked, or `None` where it marked none
    (every row at or before the point was already read)."""


async def mark_read_through(
    session: AsyncSession,
    user_id: uuid.UUID,
    notification_id: uuid.UUID,
    *,
    at: datetime,
    hidden: frozenset[NotificationCategory] = frozenset(),
) -> ReadThrough | None:
    """Mark read every in-app notification at or before `notification_id` in the list's own
    `(created_at, id)` order; `None` where that row is not one of this student's in-app
    notifications.

    **Every row it marks gets the same `read_at`**, `at`, in one `UPDATE`, and that instant is
    returned: a client tells which rows this visit marked — including rows on pages it has not
    loaded — by comparing their `read_at` with it.

    **A point, not "everything".** A client marks what it showed by naming the newest row it
    showed, so a notification recorded after that row stays unread: a list that was open
    while a task finished never reads the result on the student's behalf. The order is the
    one `listing` pages by, so "at or before" means exactly "this row and everything below it
    in the list", and what `hidden` leaves out of the list stays unread too.

    Idempotent and never un-reads, as `mark_read` is: a row already read keeps its `read_at`.
    One `UPDATE` for every row it marks, so two of these at once each mark what they find
    unread and neither overwrites the other's instant. The statement goes straight to the
    database: a `Notification` this session already holds is not updated in memory, so a
    caller that goes on to read one refreshes it first.
    """
    found = await session.execute(
        select(Notification.created_at, Notification.id).where(
            Notification.id == notification_id,
            Notification.user_id == user_id,
            Notification.in_app.is_(True),
        )
    )
    point = found.first()
    if point is None:
        return None
    created_at, identifier = point
    marked = await session.execute(
        update(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.in_app.is_(True),
            Notification.read_at.is_(None),
            Notification.category.not_in(hidden),
            tuple_(Notification.created_at, Notification.id)
            <= tuple_(
                literal(created_at, type_=Notification.created_at.type),
                literal(identifier, type_=Notification.id.type),
            ),
        )
        .values(read_at=at)
        .execution_options(synchronize_session=False)
        .returning(Notification.id)
    )
    any_marked = marked.first() is not None
    return ReadThrough(
        remaining=await unread_count(session, user_id, hidden=hidden),
        read_at=at if any_marked else None,
    )


async def mark_read(
    session: AsyncSession, user_id: uuid.UUID, notification_id: uuid.UUID, *, at: datetime
) -> Notification | None:
    """Mark one notification read. Idempotent, and never un-reads.

    A second call does not move `read_at`: when a student read something is a fact about
    the past, and a retry is the same request rather than a second decision — the same
    rule §4.6's account soft delete follows. A row recorded only for email is not one the
    student was shown in-app, so it is not found here either.

    **The "still unread" test is the database's, in the write itself**, not a check of the
    row this session loaded: a `mark_read_through` that committed between the two would
    otherwise have its instant overwritten, and a client comparing rows with the instant
    that request answered would be told the wrong rows were marked. The row is then read
    back as stored.
    """
    owned = (
        Notification.id == notification_id,
        Notification.user_id == user_id,
        Notification.in_app.is_(True),
    )
    await session.execute(
        update(Notification)
        .where(*owned, Notification.read_at.is_(None))
        .values(read_at=at)
        .execution_options(synchronize_session=False)
    )
    found = await session.execute(
        select(Notification).where(*owned).execution_options(populate_existing=True)
    )
    return found.scalars().first()


# ------------------------------------------------------------ one-click unsubscribe ---

UNSUBSCRIBE_PATH: Final = "/v1/notifications/unsubscribe"
"""Where a notification email's unsubscribe link points, on this API's public origin (§32.117).

One URL for both of its readers. A mail provider's one-click `POST` (RFC 8058) turns the
category off; a student's browser `GET` only shows what the link would do and asks — a mail
scanner that prefetches every link in a message must never unsubscribe anybody."""

UNSUBSCRIBE_TOKEN_LIFETIME: Final = timedelta(days=366)
"""How long an unsubscribe link keeps working.

**A year and a day, because the link must outlive the email's usefulness, not the session's.**
A student who finds a months-old email and wants these emails gone should be able to say so
from that email, and RFC 8058 links are expected to keep working; a link that never expired
would leave every email ever sent a standing switch. The action is the safest one there is —
it can only turn one category's email *off*, for the account it was issued to, and it is
idempotent — so a year bounds an old token's reach without stranding a real reader: every newer
email carries a fresh link, and the settings always work."""

UNSUBSCRIBE_TOKEN_MAX_LENGTH: Final = 160
"""Longer than any token this signer issues (32 + a category + 7 + 43 + three dots), so anything
longer is refused before it is split or hashed."""

_CLOCK_SKEW: Final = timedelta(days=1)
"""How far ahead of the verifier's date an issued day may be: a worker that signs just after
midnight, by a clock a little ahead of the `api`'s, issues tomorrow's day for a moment."""

_UNSUBSCRIBE_CONTEXT: Final = b"eulen-notification-unsubscribe/v1\x00"
"""Domain separation for the HMAC: a signature made for this purpose is never one for another."""


@dataclass(frozen=True, slots=True)
class Unsubscription:
    """What a verified unsubscribe token says: this account, this category's email."""

    user_id: uuid.UUID
    category: NotificationCategory


class UnsubscribeTokens:
    """Signs and verifies §32.117's single-purpose unsubscribe tokens.

    A token is `<user id hex>.<category>.<issued day>.<signature>`: HMAC-SHA256 over the first
    three under the configured key, base64url without padding. It carries no secret and no
    address — the account id is an opaque identifier — and it grants exactly one thing,
    switching one category's email off for that account. Keys rotate as two `|`-separated
    entries: the first signs, either verifies (`OPERATIONS.md` §6).
    """

    def __init__(self, keys: Sequence[bytes]) -> None:
        if not keys:
            raise ValueError("an unsubscribe signer needs at least one key")
        self._keys = tuple(keys)

    @classmethod
    def from_settings(cls, settings: AppSettings) -> UnsubscribeTokens | None:
        """The deployment's signer, or `None` where no key is configured."""
        configured = settings.notification_unsubscribe_secrets
        if configured is None:
            return None
        return cls([base64.b64decode(entry) for entry in configured.split("|")])

    def issue(self, user_id: uuid.UUID, category: NotificationCategory, *, today: date) -> str:
        payload = f"{user_id.hex}.{category.value}.{today.toordinal()}"
        return f"{payload}.{self._sign(self._keys[0], payload)}"

    def verify(self, token: str, *, today: date) -> Unsubscription | None:
        """The token's account and category, or `None` for anything not issued here and
        current: a malformed token, an unknown category, a future or expired day, a signature
        no key makes. Never raises on the token's content."""
        parts = token.split(".")
        if len(parts) != 4 or not token.isascii():
            # `compare_digest` refuses non-ASCII text, and nothing this signer issues has any.
            return None
        user_hex, category_value, day, signature = parts
        payload = f"{user_hex}.{category_value}.{day}"
        if not any(
            hmac.compare_digest(self._sign(key, payload).encode(), signature.encode())
            for key in self._keys
        ):
            return None
        try:
            user_id = uuid.UUID(hex=user_hex)
            category = NotificationCategory(category_value)
            issued = date.fromordinal(int(day))
        except ValueError:
            return None
        if issued > today + _CLOCK_SKEW or today - issued > UNSUBSCRIBE_TOKEN_LIFETIME:
            return None
        return Unsubscription(user_id=user_id, category=category)

    @staticmethod
    def _sign(key: bytes, payload: str) -> str:
        digest = hmac.new(key, _UNSUBSCRIBE_CONTEXT + payload.encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass(frozen=True, slots=True)
class UnsubscribeLinks:
    """How a notification email names its unsubscribe link: this API's origin and the signer."""

    api_origin: str
    tokens: UnsubscribeTokens

    @classmethod
    def from_settings(cls, settings: AppSettings) -> UnsubscribeLinks | None:
        """Both halves, or `None` where either is missing — a development deployment; a
        production one that sends email refuses to start without them."""
        tokens = UnsubscribeTokens.from_settings(settings)
        if tokens is None or settings.api_origin is None:
            return None
        return cls(api_origin=settings.api_origin, tokens=tokens)

    def link(self, user_id: uuid.UUID, category: NotificationCategory, *, today: date) -> str:
        token = self.tokens.issue(user_id, category, today=today)
        return f"{self.api_origin}{UNSUBSCRIBE_PATH}?{urlencode({'token': token})}"


UNSUBSCRIBE_PAGE_POLICY: Final = PAGE_CONTENT_SECURITY_POLICY
"""The content policy the unsubscribe page is served under, in place of the API's own."""

ONE_CLICK_FIELD: Final = "List-Unsubscribe"
ONE_CLICK_VALUE: Final = "One-Click"
"""RFC 8058's body, `List-Unsubscribe=One-Click`: what a mail provider posts, and what the page's
own button posts. A `POST` without it is not an unsubscribe request."""


class UnsubscribePage(StrEnum):
    """The four things the unsubscribe page can say (`copy.unsubscribe_*`)."""

    CONFIRM = "confirm"
    DONE = "done"
    INVALID = "invalid"
    BUSY = "busy"


def unsubscribe_page(
    page: UnsubscribePage,
    language: Language,
    *,
    token: str | None = None,
    category: NotificationCategory | None = None,
    client_origin: str | None,
) -> str:
    """The unsubscribe page in `language` (§32.117): the confirmation carries the form that
    posts RFC 8058's body back to this page's own address, and every state links to the client
    where one is configured."""
    match page:
        case UnsubscribePage.CONFIRM if category is not None and token is not None:
            words = copy.unsubscribe_confirm(category, language)
            form: PageForm | None = PageForm(
                action=f"{UNSUBSCRIBE_PATH}?{urlencode({'token': token})}",
                field=ONE_CLICK_FIELD,
                value=ONE_CLICK_VALUE,
                label=copy.UNSUBSCRIBE_CONFIRM_BUTTON.resolve(language),
            )
        case UnsubscribePage.DONE if category is not None:
            words, form = copy.unsubscribe_done(category, language), None
        case UnsubscribePage.INVALID:
            words, form = copy.unsubscribe_invalid(language), None
        case UnsubscribePage.BUSY:
            words, form = copy.unsubscribe_busy(language), None
        case _:
            raise ValueError(f"the {page} page needs its category and token")
    return render_page(
        language,
        title=words.title,
        heading=words.heading,
        paragraphs=words.paragraphs,
        form=form,
        link=(
            Action(copy.OPEN_EULEN.resolve(language), f"{client_origin}{copy.CLIENT_HOME_PATH}")
            if client_origin is not None
            else None
        ),
    )


async def unsubscribe(
    session: AsyncSession, unsubscription: Unsubscription
) -> NotificationCategory | None:
    """Turn the token's category off on the email channel. Does not commit. Idempotent.

    `None` where the account is gone or deleted: nothing is sent to it anyway, and there is
    no preference to record — the answer to its link is still that these emails are off.
    """
    user = await session.get(User, unsubscription.user_id)
    if user is None or user.deleted_at is not None:
        return None
    await set_preference(
        session,
        unsubscription.user_id,
        category=unsubscription.category,
        channel=NotificationChannel.EMAIL,
        enabled=False,
    )
    return unsubscription.category


class NotificationPublisher(Protocol):
    """§7.5's in-app channel, as this tier is allowed to see it (D3(a)).

    The stream is `chat`'s — it is a module above every block — so a deliverer beneath the
    blocks cannot import it. It asks for the one thing it needs by name, and the composition
    root passes `chat.streaming.NotificationStream`, which fills this structurally; `main`
    and `worker` are where `mypy --strict` proves that conformance, because neither the
    protocol nor its implementation can import the other.

    **The event's shape stays `chat`'s to decide.** Only facts travel through this port —
    the row is already durable — and the implementation builds the stream event from them,
    so a change to what an event carries is a change in one package.
    """

    async def publish_notification(
        self,
        user_id: str,
        *,
        notification_id: str,
        category: str,
        payload: Mapping[str, Any],
    ) -> None:
        """Queue one recorded notification for a student, or raise."""
        ...


class Notifier:
    """Raises §17.4's notifications on both channels.

    Channels are delivered after commit and cannot roll completed work back. Background
    jobs that must survive a crash between their outcome and its notification use
    `record_for` in that outcome's transaction, then `deliver` after commit. Ordinary
    callers use `raise_for`, which owns the notification's transaction itself.
    """

    def __init__(
        self,
        database: Database,
        publisher: NotificationPublisher,
        mailer: Mailer,
        *,
        client_origin: str | None,
        unsubscribe: UnsubscribeLinks | None,
    ) -> None:
        self._database = database
        self._publisher = publisher
        self._mailer = mailer
        self._client_origin = client_origin
        self._unsubscribe = unsubscribe

    async def raise_for(
        self,
        user_id: uuid.UUID,
        *,
        category: NotificationCategory,
        payload: dict[str, Any],
        at: datetime,
        occurrence: str | None = None,
    ) -> Notification | None:
        """Record one notification and deliver it. Returns `None` where it was suppressed.

        Suppressed means one of four honest things: the account is gone; the account is
        soft-deleted — §4.6 hides it from Eulen's future responses, and an email to a
        deleted account is exactly such a response — or shut out by an operator (§5.8), who writes
        to it separately; the student switched this category off
        on every channel, or this `occurrence` was already notified. None of them is a
        failure and none of them logs as one.
        """
        async with self._database.session() as session:
            row = await self.record_for(
                session, user_id, category=category, payload=payload, occurrence=occurrence
            )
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
        occurrence: str | None = None,
    ) -> Notification | None:
        """Record a notification some channel wants, in the caller's transaction; never deliver.

        `None` where no channel wants it, or where `occurrence` names one already recorded —
        an insert that does nothing on the unique `(user_id, category, occurrence)`, so two
        transactions recording the same occurrence at once produce one row: the second waits
        for the first and then finds it.
        """
        user = await session.get(User, user_id)
        if user is None or user.deleted_at is not None or user.is_shut_out:
            return None
        in_app = await _enabled(session, user_id, category, NotificationChannel.IN_APP)
        email = await _enabled(session, user_id, category, NotificationChannel.EMAIL)
        if not (in_app or email):
            return None
        statement = (
            pg_insert(Notification)
            .values(
                id=uuid.uuid4(),
                user_id=user_id,
                category=category,
                payload=payload,
                in_app=in_app,
                occurrence=occurrence,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "category", "occurrence"])
            .returning(Notification)
        )
        row: Notification | None = (await session.execute(statement)).scalars().first()
        await session.flush()
        return row

    async def deliver(self, row: Notification, *, at: datetime) -> None:
        """Attempt channels for an already committed row, respecting current preferences.

        Each channel on its own switch: the stream only for a row recorded in-app and a
        category still on in-app, email for a category still on for email — and never twice,
        so a delivery repeated after the email went out does not send it again.
        """
        async with self._database.session() as session:
            user = await session.get(User, row.user_id)
            stored = await session.get(Notification, row.id)
            if user is None or user.deleted_at is not None or user.is_shut_out or stored is None:
                return
            streams = row.in_app and await _enabled(
                session, row.user_id, row.category, NotificationChannel.IN_APP
            )
            language, address = user.preferred_language, user.email
            wants_email = stored.emailed_at is None and await _enabled(
                session, row.user_id, row.category, NotificationChannel.EMAIL
            )
        if streams:
            await self._publish(row.user_id, row)

        if wants_email and self._mailer.is_configured:
            try:
                message = self._message(row, language=language, address=address)
            except (KeyError, TypeError, ValueError):
                # A payload this row's category cannot be written from. The row is committed and
                # the stream has had it, so the email is the one thing lost; raising here would
                # fail a sender's job — or the rest of its sweep — after its durable half
                # succeeded. An error, not a warning: it is a defect in a sender, and it reaches
                # Sentry. No payload value is logged.
                logger.error(
                    "Notification email could not be written; the durable row stands",
                    exc_info=True,
                    extra={"notification_category": row.category.value},
                )
                return
            sent = await self._mailer.send(message)
            if sent:
                async with self._database.session() as session:
                    stored = await session.get(Notification, row.id)
                    if stored is not None:
                        stored.emailed_at = at
                        await session.flush()

    def _message(self, row: Notification, *, language: Language, address: str) -> DesignedMessage:
        """The row's email in Eulen's one design (founder decision D22), in the student's language.

        **Keyed by the row**, so the mail provider sends one notification once however many
        deliveries reach it — a rate-limited send re-asked, or a delivery repeated before
        `emailed_at` was written.
        """
        link = (
            self._unsubscribe.link(row.user_id, row.category, today=datetime.now(UTC).date())
            if self._unsubscribe is not None
            else None
        )
        rendered = render(
            copy.email(
                row.category,
                language,
                row.payload,
                client_origin=self._client_origin,
                unsubscribe_link=link,
            ),
            language,
        )
        return DesignedMessage(
            to=address,
            subject=rendered.subject,
            html=rendered.html,
            text=rendered.text,
            inline_images=(APP_ICON,),
            idempotency_key=f"eulen-notification/{row.id}",
            headers=(
                {
                    # RFC 2369 names the link; RFC 8058 says a `POST` of exactly this body to
                    # it unsubscribes without a page. Notification emails only: an account
                    # email is a requested, required message and carries neither.
                    "List-Unsubscribe": f"<{link}>",
                    "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                }
                if link is not None
                else {}
            ),
        )

    async def _publish(self, user_id: uuid.UUID, row: Notification) -> None:
        """Put the notification on §7.5's stream. Never fails the caller.

        The row is already durable by the time this runs, so a Redis outage costs the
        student an immediate ping and nothing else — they see the notification the next
        time they open the app, which is the whole reason §17.4 requires a durable row.
        """
        try:
            await self._publisher.publish_notification(
                str(user_id),
                notification_id=str(row.id),
                category=row.category.value,
                payload=row.payload,
            )
        except Exception:
            logger.warning(
                "Notification could not be streamed; the durable row stands",
                exc_info=True,
                extra={"notification_category": row.category.value},
            )


def build_notifier(
    database: Database,
    publisher: NotificationPublisher,
    mailer: Mailer,
    *,
    client_origin: str | None,
    unsubscribe: UnsubscribeLinks | None,
) -> Notifier:
    """§17.4's two-channel deliverer.

    A function rather than a direct construction at each call site, because the `api`
    process, the worker and the scheduler all need one and all three must hand it the same
    collaborators — a notification that reached the stream from one process and the mailer
    from another would be two half-deliveries. `client_origin` is the configured client's
    origin, where every notification email's button leads (`copy.email`).
    """
    return Notifier(
        database, publisher, mailer, client_origin=client_origin, unsubscribe=unsubscribe
    )


__all__ = [
    "ONE_CLICK_FIELD",
    "ONE_CLICK_VALUE",
    "UNSUBSCRIBE_PAGE_POLICY",
    "UNSUBSCRIBE_PATH",
    "UNSUBSCRIBE_TOKEN_LIFETIME",
    "UNSUBSCRIBE_TOKEN_MAX_LENGTH",
    "ChannelPreference",
    "NotificationPublisher",
    "Notifier",
    "UnsubscribeLinks",
    "UnsubscribePage",
    "UnsubscribeTokens",
    "Unsubscription",
    "build_notifier",
    "listing",
    "mark_read",
    "preferences",
    "set_preference",
    "unsubscribe",
    "unsubscribe_page",
]
