"""§17.4's notifications: durable first, delivered second, and never re-engagement bait.

Four properties, and each is the mechanism rather than a convention:

1. **The category enum is closed, and what it does not contain is load-bearing.** No
   member expresses a broken streak (§17.2), and none exists purely to drive
   re-engagement (§17.4).
2. **The durable row is the notification; the channels are deliveries of it.** An
   unreachable mail provider or an unreachable Redis costs a delivery, never the fact.
3. **Each channel is its own switch, and a category muted on both produces nothing at
   all** — no row, no stream event, no email. One muted in-app alone is still emailed, from a
   row no in-app surface shows; one muted for email alone is still shown in-app.
4. **Every email is one message, sent once.** It is rendered in Eulen's one email design and
   keyed by its row, so the provider never sends a notification twice. The words themselves —
   both languages, both parts, the layout — are `test_notification_email.py`'s.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts.email_layout import APP_ICON, DesignedMessage
from eulen.accounts.models import Language, User
from eulen.chat.streaming import EventKind, notification_event
from eulen.data.engine import Database
from eulen.services import notifications
from eulen.services.mail import NullMailer, ResendMailer, build_mailer
from eulen.services.models import (
    Notification,
    NotificationCategory,
    NotificationChannel,
)
from tests.conftest import until_waiting_on_a_lock

ENDPOINT = AppSettings.model_fields["email_api_url"].default
"""Resend's send endpoint, which is the setting's default and the only value a deployment uses."""

CLIENT_ORIGIN: Final = "https://eulen.test"

RECAP: Final[dict[str, object]] = {"recap_id": str(uuid.uuid4()), "week_start": "2026-11-23"}
USAGE_LOW: Final[dict[str, object]] = {
    "pool": "general",
    "window": "5h",
    "reset": False,
    "windows": ["5h"],
}
SEAT_NOTICE: Final[dict[str, object]] = {
    "seat_ends_on": "2026-12-10",
    "institution": "Jordan University of Science and Technology",
    "charge": False,
}
"""Each category's payload as its sender records it (`retention/jobs.py`, `analytics/jobs.py`,
`billing/seats.py`): an email is written from these facts, so a test that raises one raises it
with the facts its real sender would."""


async def account(session: AsyncSession, *, language: Language = Language.EN) -> User:
    user = User(
        email="student@example.edu.jo",
        email_verified_at=datetime.now(UTC),
        preferred_language=language,
    )
    session.add(user)
    await session.flush()
    return user


# ------------------------------------------------------------------ the closed enum ---


def test_the_category_enum_is_exactly_section_17_4s_seven() -> None:
    """§17.4 names seven (the reminder a student sets for themselves is the seventh, §32.142),
    and the enum being closed is what enforces "no notification category exists purely to drive
    re-engagement"."""
    assert {category.value for category in NotificationCategory} == {
        "streak_milestone",
        "agent_task_result",
        "council_ready",
        "weekly_recap",
        "study_reminder",
        "usage_window",
        "billing",
    }


# ---------------------------------------------------------------- durable delivery ---


class RecordingStream:
    """A notification stream that records what was published, and can be made to fail.

    Fills `eulen.services.notifications.NotificationPublisher` the way
    `chat.streaming.NotificationStream` does: the tier hands over facts, and the event a
    client would receive is built here.
    """

    def __init__(self, *, fails: bool = False) -> None:
        self.published: list[tuple[str, object]] = []
        self.fails = fails

    async def publish(self, user_id: str, event: object) -> object:
        if self.fails:
            raise ConnectionError("redis is unreachable")
        self.published.append((user_id, event))
        return event

    async def publish_notification(
        self, user_id: str, *, notification_id: str, category: str, payload: Mapping[str, Any]
    ) -> None:
        await self.publish(
            user_id,
            notification_event(notification_id=notification_id, category=category, payload=payload),
        )


class RecordingMailer:
    """A mailer that records what it was asked to send."""

    def __init__(self, *, configured: bool = True, sends: bool = True) -> None:
        self._configured = configured
        self._sends = sends
        self.sent: list[DesignedMessage] = []

    @property
    def is_configured(self) -> bool:
        return self._configured

    async def send(self, message: DesignedMessage) -> bool:
        self.sent.append(message)
        return self._sends


UNSUBSCRIBE_KEY: Final = bytes(range(32))
UNSUBSCRIBE: Final = notifications.UnsubscribeLinks(
    api_origin="https://api.eulen.test",
    tokens=notifications.UnsubscribeTokens([UNSUBSCRIBE_KEY]),
)


def notifier(
    database: object,
    stream: object,
    mailer: object,
    *,
    client_origin: str | None = CLIENT_ORIGIN,
    unsubscribe: notifications.UnsubscribeLinks | None = UNSUBSCRIBE,
) -> notifications.Notifier:
    return notifications.Notifier(
        database,  # type: ignore[arg-type]
        stream,  # type: ignore[arg-type]
        mailer,  # type: ignore[arg-type]
        client_origin=client_origin,
        unsubscribe=unsubscribe,
    )


async def test_a_notification_is_a_durable_row_and_both_deliveries(
    database: object, session: AsyncSession
) -> None:
    """§17.4: durable rows so a student who was offline sees them on return."""
    user = await account(session)
    await session.commit()
    stream = RecordingStream()
    mailer = RecordingMailer()

    row = await notifier(database, stream, mailer).raise_for(
        user.id,
        category=NotificationCategory.WEEKLY_RECAP,
        payload={**RECAP, "recap_id": str(uuid.uuid4())},
        at=datetime.now(UTC),
    )

    assert row is not None
    assert len(stream.published) == 1
    assert len(mailer.sent) == 1
    listed = (await notifications.listing(session, user.id)).items
    assert [entry.category for entry in listed] == [NotificationCategory.WEEKLY_RECAP]


async def test_an_unreachable_stream_costs_the_ping_and_not_the_fact(
    database: object, session: AsyncSession
) -> None:
    """The row is durable by the time the stream is touched, so a Redis outage costs the
    student an immediate ping and nothing else."""
    user = await account(session)
    await session.commit()

    row = await notifier(database, RecordingStream(fails=True), RecordingMailer()).raise_for(
        user.id,
        category=NotificationCategory.COUNCIL_READY,
        payload={"council_session_id": str(uuid.uuid4())},
        at=datetime.now(UTC),
    )

    assert row is not None
    assert len((await notifications.listing(session, user.id)).items) == 1


async def test_recording_with_the_cause_is_durable_without_attempting_channels(
    database: object,
    session: AsyncSession,
) -> None:
    user = await account(session)
    await session.commit()
    stream, mailer = RecordingStream(), RecordingMailer()
    service = notifier(database, stream, mailer)
    row = await service.record_for(
        session,
        user.id,
        category=NotificationCategory.COUNCIL_READY,
        payload={"council_session_id": str(uuid.uuid4())},
    )
    assert row is not None
    await session.commit()
    assert stream.published == [] and mailer.sent == []
    assert [item.id for item in (await notifications.listing(session, user.id)).items] == [row.id]


async def test_rolling_the_cause_back_rolls_its_notification_back_too(
    database: object,
    session: AsyncSession,
) -> None:
    user = await account(session)
    await session.commit()
    user_id = user.id
    service = notifier(database, RecordingStream(), RecordingMailer())
    assert (
        await service.record_for(
            session,
            user_id,
            category=NotificationCategory.COUNCIL_READY,
            payload={"council_session_id": str(uuid.uuid4())},
        )
        is not None
    )
    await session.rollback()
    assert (await notifications.listing(session, user_id)).items == ()


async def test_an_unconfigured_mailer_sends_nothing_and_fails_nothing(
    database: object, session: AsyncSession
) -> None:
    """§32.44: absent means the channel is unavailable, never that the notification is."""
    user = await account(session)
    await session.commit()
    mailer = RecordingMailer(configured=False)

    row = await notifier(database, RecordingStream(), mailer).raise_for(
        user.id,
        category=NotificationCategory.BILLING,
        payload=SEAT_NOTICE,
        at=datetime.now(UTC),
    )

    assert row is not None
    assert mailer.sent == []
    stored = (await notifications.listing(session, user.id)).items[0]
    assert stored.emailed_at is None


async def test_a_sent_email_is_recorded_on_the_row(database: object, session: AsyncSession) -> None:
    """`emailed_at` records which of the two deliveries actually happened."""
    user = await account(session)
    await session.commit()
    at = datetime.now(UTC)

    await notifier(database, RecordingStream(), RecordingMailer()).raise_for(
        user.id, category=NotificationCategory.USAGE_WINDOW, payload=USAGE_LOW, at=at
    )

    stored = (await notifications.listing(session, user.id)).items[0]
    assert stored.emailed_at is not None


@pytest.mark.parametrize("field", ["deleted_at", "suspended_at", "closed_at"])
async def test_an_account_nobody_can_open_is_told_nothing(
    database: object, session: AsyncSession, field: str
) -> None:
    """§4.6 hides a deleted account from Eulen's future responses, and an email to it is exactly
    such a response. One an operator shut out is written to about that, and nothing else (§5.8)."""
    user = await account(session)
    setattr(user, field, datetime.now(UTC))
    await session.commit()
    mailer = RecordingMailer()

    row = await notifier(database, RecordingStream(), mailer).raise_for(
        user.id, category=NotificationCategory.WEEKLY_RECAP, payload=RECAP, at=datetime.now(UTC)
    )

    assert row is None
    assert mailer.sent == []


# -------------------------------------------------------------------- preferences ---


async def test_notifications_are_on_by_default_with_no_rows_stored(
    session: AsyncSession,
) -> None:
    """§17.4: "rare and factual by default, each category independently toggleable".

    An account that has never opened its settings has no rows at all, so the common case
    is an empty result rather than twelve rows per student.
    """
    user = await account(session)

    stored = await notifications.preferences(session, user.id)

    assert len(stored) == len(NotificationCategory)
    assert all(row.in_app and row.email for row in stored)


async def mute(
    session: AsyncSession,
    user: User,
    category: NotificationCategory,
    *channels: NotificationChannel,
) -> None:
    for channel in channels:
        await notifications.set_preference(
            session, user.id, category=category, channel=channel, enabled=False
        )
    await session.commit()


async def test_a_category_muted_on_every_channel_produces_no_row_at_all(
    database: object, session: AsyncSession
) -> None:
    """§32.56: a muted category creates no notification. A row written for it would sit in
    `GET /v1/notifications` waiting to interrupt later."""
    user = await account(session)
    await mute(
        session,
        user,
        NotificationCategory.STREAK_MILESTONE,
        NotificationChannel.IN_APP,
        NotificationChannel.EMAIL,
    )
    stream = RecordingStream()
    mailer = RecordingMailer()

    row = await notifier(database, stream, mailer).raise_for(
        user.id,
        category=NotificationCategory.STREAK_MILESTONE,
        payload={"days": 7},
        at=datetime.now(UTC),
    )

    assert row is None
    assert stream.published == []
    assert mailer.sent == []
    assert (await notifications.listing(session, user.id)).items == ()


async def test_muting_in_app_alone_still_sends_the_email(
    database: object, session: AsyncSession
) -> None:
    """§17.4's "independently toggleable", in the direction it used to fail: switching a
    category off in-app took its email with it, because no row was written to deliver from.
    The row is written for the email and kept out of every in-app surface."""
    user = await account(session)
    await mute(session, user, NotificationCategory.WEEKLY_RECAP, NotificationChannel.IN_APP)
    stream = RecordingStream()
    mailer = RecordingMailer()

    row = await notifier(database, stream, mailer).raise_for(
        user.id, category=NotificationCategory.WEEKLY_RECAP, payload=RECAP, at=datetime.now(UTC)
    )

    assert row is not None and row.in_app is False
    assert len(mailer.sent) == 1
    assert stream.published == [], "nothing is streamed to a student who switched it off"
    assert (await notifications.listing(session, user.id)).items == ()
    assert (await notifications.listing(session, user.id, unread_only=True)).items == ()
    assert await notifications.mark_read(session, user.id, row.id, at=datetime.now(UTC)) is None
    stored = await session.get(Notification, row.id)
    assert stored is not None and stored.emailed_at is not None, "the email is on the record"


async def test_switching_in_app_back_on_does_not_list_what_was_emailed_while_it_was_off(
    database: object, session: AsyncSession
) -> None:
    """Whether a student was told in-app is a fact about the moment it was recorded."""
    user = await account(session)
    await mute(session, user, NotificationCategory.BILLING, NotificationChannel.IN_APP)
    await notifier(database, RecordingStream(), RecordingMailer()).raise_for(
        user.id, category=NotificationCategory.BILLING, payload=SEAT_NOTICE, at=datetime.now(UTC)
    )

    await notifications.set_preference(
        session,
        user.id,
        category=NotificationCategory.BILLING,
        channel=NotificationChannel.IN_APP,
        enabled=True,
    )
    await session.commit()

    assert (await notifications.listing(session, user.id)).items == ()


async def test_muting_email_alone_keeps_the_durable_row(
    database: object, session: AsyncSession
) -> None:
    """The two channels are independent: a student who wants no email still has a record."""
    user = await account(session)
    await notifications.set_preference(
        session,
        user.id,
        category=NotificationCategory.WEEKLY_RECAP,
        channel=NotificationChannel.EMAIL,
        enabled=False,
    )
    await session.commit()
    mailer = RecordingMailer()

    stream = RecordingStream()

    row = await notifier(database, stream, mailer).raise_for(
        user.id, category=NotificationCategory.WEEKLY_RECAP, payload=RECAP, at=datetime.now(UTC)
    )

    assert row is not None and row.in_app is True
    assert mailer.sent == []
    assert len(stream.published) == 1
    assert [entry.id for entry in (await notifications.listing(session, user.id)).items] == [row.id]


async def test_a_muted_channel_is_honoured_at_delivery_as_well_as_at_recording(
    database: object, session: AsyncSession
) -> None:
    """A row recorded with the cause and delivered after commit (§32.56) reads the
    preferences as they stand then: a switch turned off in between is honoured."""
    user = await account(session)
    await session.commit()
    stream, mailer = RecordingStream(), RecordingMailer()
    service = notifier(database, stream, mailer)
    row = await service.record_for(
        session, user.id, category=NotificationCategory.COUNCIL_READY, payload={}
    )
    await session.commit()
    assert row is not None
    await mute(session, user, NotificationCategory.COUNCIL_READY, NotificationChannel.EMAIL)

    await service.deliver(row, at=datetime.now(UTC))

    assert len(stream.published) == 1
    assert mailer.sent == []


async def test_a_delivery_repeated_after_the_email_went_out_does_not_send_it_again(
    database: object, session: AsyncSession
) -> None:
    """A job that delivers, then is retried, re-runs its delivery; the email is the one
    channel a student cannot un-receive."""
    user = await account(session)
    await session.commit()
    mailer = RecordingMailer()
    service = notifier(database, RecordingStream(), mailer)
    row = await service.raise_for(
        user.id,
        category=NotificationCategory.USAGE_WINDOW,
        payload=USAGE_LOW,
        at=datetime.now(UTC),
    )
    assert row is not None

    await service.deliver(row, at=datetime.now(UTC))

    assert len(mailer.sent) == 1


# -------------------------------------------------------------------- occurrences ---


async def test_one_occurrence_is_recorded_once_however_often_it_is_raised(
    database: object, session: AsyncSession
) -> None:
    """§24.3's at-least-once execution: the second raise for the same event is refused by
    the database and delivers nothing."""
    user = await account(session)
    await session.commit()
    stream, mailer = RecordingStream(), RecordingMailer()
    service = notifier(database, stream, mailer)

    raised = [
        await service.raise_for(
            user.id,
            category=NotificationCategory.STREAK_MILESTONE,
            payload={"days": 7},
            at=datetime.now(UTC),
            occurrence="2026-10-14:7",
        )
        for _ in range(3)
    ]

    assert raised[0] is not None and raised[1:] == [None, None]
    assert len((await notifications.listing(session, user.id)).items) == 1
    assert len(stream.published) == 1
    assert len(mailer.sent) == 1


async def test_distinct_occurrences_and_unnamed_ones_are_each_recorded(
    database: object, session: AsyncSession
) -> None:
    """The constraint binds only a named occurrence: a rebuilt streak reaching the same rung
    is a new achievement, and a notification that names none is never refused."""
    user = await account(session)
    await session.commit()
    service = notifier(database, RecordingStream(), RecordingMailer())

    for occurrence in ("2026-10-01:7", "2026-10-20:7", None, None):
        assert (
            await service.raise_for(
                user.id,
                category=NotificationCategory.STREAK_MILESTONE,
                payload={"days": 7},
                at=datetime.now(UTC),
                occurrence=occurrence,
            )
            is not None
        )

    assert len((await notifications.listing(session, user.id)).items) == 4


async def test_two_workers_recording_one_occurrence_at_once_produce_one_row(
    database: Database, session: AsyncSession
) -> None:
    """Concurrent transactions on the same occurrence: the second blocks on the first's
    uncommitted row, then finds it — one row, one `None`, and no unique violation."""
    user = await account(session)
    await session.commit()
    service = notifier(database, RecordingStream(), RecordingMailer())

    async def record() -> Notification | None:
        async with database.session() as writer:
            return await service.record_for(
                writer,
                user.id,
                category=NotificationCategory.STREAK_MILESTONE,
                payload={"days": 3},
                occurrence="2026-10-19:3",
            )

    async with database.session() as first:
        held = await service.record_for(
            first,
            user.id,
            category=NotificationCategory.STREAK_MILESTONE,
            payload={"days": 3},
            occurrence="2026-10-19:3",
        )
        second = asyncio.create_task(record())
        await until_waiting_on_a_lock(database)
    assert held is not None
    assert await second is None
    assert len((await notifications.listing(session, user.id)).items) == 1


async def test_toggling_the_same_switch_twice_writes_one_row(session: AsyncSession) -> None:
    """An upsert on `(user_id, category, channel)`, so a student cannot race themselves into
    a unique violation."""
    user = await account(session)

    await notifications.set_preference(
        session,
        user.id,
        category=NotificationCategory.BILLING,
        channel=NotificationChannel.EMAIL,
        enabled=False,
    )
    await notifications.set_preference(
        session,
        user.id,
        category=NotificationCategory.BILLING,
        channel=NotificationChannel.EMAIL,
        enabled=True,
    )
    stored = {row.category: row for row in await notifications.preferences(session, user.id)}

    assert stored[NotificationCategory.BILLING].email is True


# ----------------------------------------------------------------------- reading ---


async def test_marking_read_is_idempotent_and_never_un_reads(session: AsyncSession) -> None:
    """When a student read something is a fact about the past — the same rule §4.6's
    account soft delete follows."""
    user = await account(session)
    row = Notification(user_id=user.id, category=NotificationCategory.COUNCIL_READY, payload={})
    session.add(row)
    await session.flush()
    first = datetime.now(UTC)

    await notifications.mark_read(session, user.id, row.id, at=first)
    await notifications.mark_read(session, user.id, row.id, at=datetime.now(UTC))

    assert row.read_at == first


async def test_marking_one_read_never_overwrites_an_instant_written_meanwhile(
    database: Database,
) -> None:
    """A `PATCH` that saw the row unread, then a mark-through that commits its own `read_at`,
    then the `PATCH`'s write: the mark-through's instant stands. The client compares rows
    with the instant the mark-through answered, so overwriting it would misreport which
    rows that visit marked."""
    async with database.session() as setup:
        user = await account(setup)
        row = Notification(user_id=user.id, category=NotificationCategory.BILLING, payload={})
        setup.add(row)
        await setup.flush()
        user_id, row_id = user.id, row.id
    through = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)

    async with database.session() as patching:
        seen = await patching.get(Notification, row_id)
        assert seen is not None
        assert seen.read_at is None
        async with database.session() as visit:
            done = await notifications.mark_read_through(visit, user_id, row_id, at=through)
            assert done == notifications.ReadThrough(remaining=0, read_at=through)

        marked = await notifications.mark_read(patching, user_id, row_id, at=datetime.now(UTC))
        assert marked is not None
        assert marked.read_at == through

    async with database.session() as check:
        stored = await check.get(Notification, row_id)
        assert stored is not None
        assert stored.read_at == through


async def test_another_students_notification_is_not_found(session: AsyncSession) -> None:
    """The tenant filter is in the query rather than a check after it (§32.21)."""
    owner = await account(session)
    row = Notification(user_id=owner.id, category=NotificationCategory.BILLING, payload={})
    session.add(row)
    await session.flush()

    stranger = await notifications.mark_read(session, uuid.uuid4(), row.id, at=datetime.now(UTC))

    assert stranger is None


async def test_unread_only_is_what_a_badge_counts(session: AsyncSession) -> None:
    """Counting client-side would mean fetching every notification a student ever had."""
    user = await account(session)
    unread = Notification(user_id=user.id, category=NotificationCategory.WEEKLY_RECAP, payload={})
    read = Notification(
        user_id=user.id,
        category=NotificationCategory.BILLING,
        payload=SEAT_NOTICE,
        read_at=datetime.now(UTC),
    )
    session.add_all([unread, read])
    await session.flush()

    assert len((await notifications.listing(session, user.id, unread_only=True)).items) == 1
    assert len((await notifications.listing(session, user.id)).items) == 2


def _at(minutes: int) -> datetime:
    """A recording instant `minutes` after a fixed origin, so an order is the test's choice."""
    return datetime(2026, 12, 1, 9, 0, tzinfo=UTC) + timedelta(minutes=minutes)


async def test_the_list_pages_newest_first_without_skipping_or_repeating(
    session: AsyncSession,
) -> None:
    """The platform's keyset over `(created_at, id)`: rows recorded in one instant are still
    totally ordered, so a page boundary between them loses none and repeats none (§26.3)."""
    user = await account(session)
    older = Notification(
        user_id=user.id, category=NotificationCategory.BILLING, payload={}, created_at=_at(0)
    )
    together = [
        Notification(
            user_id=user.id,
            category=NotificationCategory.WEEKLY_RECAP,
            payload={},
            created_at=_at(5),
        )
        for _ in range(3)
    ]
    session.add_all([older, *together])
    await session.flush()

    first = await notifications.listing(session, user.id, limit=2)
    assert first.next is not None
    second = await notifications.listing(session, user.id, limit=2, cursor=first.next)
    assert second.next is None

    seen = [row.id for row in (*first.items, *second.items)]
    newest_first = sorted(together, key=lambda row: row.id, reverse=True)
    assert seen == [row.id for row in newest_first] + [older.id]


async def test_a_final_page_of_exactly_the_limit_announces_nothing(session: AsyncSession) -> None:
    user = await account(session)
    session.add_all(
        [
            Notification(user_id=user.id, category=NotificationCategory.BILLING, payload={})
            for _ in range(2)
        ]
    )
    await session.flush()

    page = await notifications.listing(session, user.id, limit=2)

    assert len(page.items) == 2
    assert page.next is None


async def test_unread_only_pages_the_same_order(session: AsyncSession) -> None:
    user = await account(session)
    rows = [
        Notification(
            user_id=user.id,
            category=NotificationCategory.COUNCIL_READY,
            payload={},
            created_at=_at(minute),
            read_at=_at(60) if minute == 2 else None,
        )
        for minute in range(4)
    ]
    session.add_all(rows)
    await session.flush()

    first = await notifications.listing(session, user.id, limit=2, unread_only=True)
    second = await notifications.listing(
        session, user.id, limit=2, unread_only=True, cursor=first.next
    )

    assert [row.id for row in first.items] == [rows[3].id, rows[1].id]
    assert [row.id for row in second.items] == [rows[0].id]
    assert second.next is None


async def test_the_unread_count_is_what_the_list_shows_unread(session: AsyncSession) -> None:
    """Read rows, rows recorded only for email, and another student's rows are not counted."""
    user = await account(session)
    stranger = await account(session)
    session.add_all(
        [
            Notification(user_id=user.id, category=NotificationCategory.BILLING, payload={}),
            Notification(user_id=user.id, category=NotificationCategory.WEEKLY_RECAP, payload={}),
            Notification(
                user_id=user.id,
                category=NotificationCategory.COUNCIL_READY,
                payload={},
                read_at=datetime.now(UTC),
            ),
            Notification(
                user_id=user.id,
                category=NotificationCategory.STREAK_MILESTONE,
                payload={},
                in_app=False,
            ),
            Notification(user_id=stranger.id, category=NotificationCategory.BILLING, payload={}),
        ]
    )
    await session.flush()

    assert await notifications.unread_count(session, user.id) == 2
    assert await notifications.unread_count(session, uuid.uuid4()) == 0


async def test_marking_read_through_a_point_leaves_what_came_after_it_unread(
    session: AsyncSession,
) -> None:
    """A client names the newest row it showed; one recorded after it was never seen."""
    user = await account(session)
    oldest, seen, newer = (
        Notification(
            user_id=user.id,
            category=NotificationCategory.AGENT_TASK_RESULT,
            payload={},
            created_at=_at(minute),
        )
        for minute in (0, 1, 2)
    )
    session.add_all([oldest, seen, newer])
    await session.flush()
    at = datetime.now(UTC)

    done = await notifications.mark_read_through(session, user.id, seen.id, at=at)
    for row in (oldest, seen, newer):
        await session.refresh(row)

    assert done == notifications.ReadThrough(remaining=1, read_at=at)
    assert (oldest.read_at, seen.read_at, newer.read_at) == (at, at, None)


async def test_marking_read_through_breaks_a_shared_instant_by_id(session: AsyncSession) -> None:
    """Rows recorded in one transaction share `created_at`; "at or before" follows the list's
    own tie-break, so exactly the rows below the point in the list are marked."""
    user = await account(session)
    rows = [
        Notification(
            user_id=user.id,
            category=NotificationCategory.BILLING,
            payload={},
            created_at=_at(0),
        )
        for _ in range(3)
    ]
    session.add_all(rows)
    await session.flush()
    listed = (await notifications.listing(session, user.id)).items
    point = listed[1]

    done = await notifications.mark_read_through(session, user.id, point.id, at=datetime.now(UTC))

    for row in listed:
        await session.refresh(row)
    assert done is not None
    assert done.remaining == 1
    assert listed[0].read_at is None
    assert listed[1].read_at is not None
    assert listed[2].read_at is not None


async def test_marking_read_through_is_idempotent_and_never_un_reads(
    session: AsyncSession,
) -> None:
    user = await account(session)
    earlier_read = _at(30)
    read = Notification(
        user_id=user.id,
        category=NotificationCategory.BILLING,
        payload={},
        created_at=_at(0),
        read_at=earlier_read,
    )
    point = Notification(
        user_id=user.id, category=NotificationCategory.BILLING, payload={}, created_at=_at(1)
    )
    session.add_all([read, point])
    await session.flush()
    first = datetime.now(UTC)

    assert await notifications.mark_read_through(
        session, user.id, point.id, at=first
    ) == notifications.ReadThrough(remaining=0, read_at=first)
    # Nothing left to mark: no instant was written, and none is claimed.
    assert await notifications.mark_read_through(
        session, user.id, point.id, at=_at(90)
    ) == notifications.ReadThrough(remaining=0, read_at=None)
    await session.refresh(read)
    await session.refresh(point)

    assert read.read_at == earlier_read
    assert point.read_at == first


async def test_marking_read_through_touches_only_the_rows_the_caller_was_shown(
    session: AsyncSession,
) -> None:
    """A point that is another student's row, or one recorded only for email, is not found;
    and a valid point never reaches another student's rows, an email-only row or one the
    caller's plan hides, which is back unread with the plan (§32.142)."""
    user = await account(session)
    stranger = await account(session)
    theirs = Notification(
        user_id=stranger.id, category=NotificationCategory.BILLING, payload={}, created_at=_at(0)
    )
    email_only = Notification(
        user_id=user.id,
        category=NotificationCategory.BILLING,
        payload={},
        created_at=_at(0),
        in_app=False,
    )
    milestone = Notification(
        user_id=user.id,
        category=NotificationCategory.STREAK_MILESTONE,
        payload={},
        created_at=_at(0),
    )
    point = Notification(
        user_id=user.id, category=NotificationCategory.BILLING, payload={}, created_at=_at(1)
    )
    session.add_all([theirs, email_only, milestone, point])
    await session.flush()
    at = datetime.now(UTC)

    assert await notifications.mark_read_through(session, user.id, theirs.id, at=at) is None
    assert await notifications.mark_read_through(session, user.id, email_only.id, at=at) is None
    assert await notifications.mark_read_through(session, user.id, uuid.uuid4(), at=at) is None
    assert await notifications.mark_read_through(
        session,
        user.id,
        point.id,
        at=at,
        hidden=frozenset({NotificationCategory.STREAK_MILESTONE}),
    ) == notifications.ReadThrough(remaining=0, read_at=at)
    for unshown in (theirs, email_only, milestone):
        await session.refresh(unshown)

    assert [row.read_at for row in (theirs, email_only, milestone)] == [None, None, None]


# ------------------------------------------------------------------- the SSE event ---


def test_the_stream_event_carries_facts_rather_than_a_rendered_sentence() -> None:
    """A stored sentence would freeze one language into a stream event a client in the
    other language then has to ignore (§22.1)."""
    event = notification_event(
        notification_id="n-1", category="streak_milestone", payload={"days": 7}
    )

    assert event.kind is EventKind.NOTIFICATION
    assert event.data == {"id": "n-1", "category": "streak_milestone", "payload": {"days": 7}}


# ----------------------------------------------------------------------- the mailer ---

MESSAGE: Final = DesignedMessage(
    to="student@example.edu.jo",
    subject="ملخّص أسبوعك",
    html='<!DOCTYPE html><html lang="ar" dir="rtl"><body>ملخّص أسبوعك</body></html>',
    text="ملخّص أسبوعك\n",
    inline_images=(APP_ICON,),
    idempotency_key="eulen-notification/00000000-0000-0000-0000-000000000001",
)


def test_the_null_mailer_is_an_honest_unavailable_rather_than_a_none() -> None:
    """ "Not configured" is a state the system has and should be able to name — a `None`
    collaborator makes every caller responsible for remembering it (§32.44)."""
    assert NullMailer().is_configured is False


async def test_the_null_mailer_sends_nothing_and_says_so() -> None:
    assert await NullMailer().send(MESSAGE) is False


async def test_an_unreachable_provider_is_a_failed_send_rather_than_an_exception() -> None:
    """A transactional email is the second of two channels for the same fact, and an
    exception would fail a job whose durable half already succeeded."""
    import httpx2

    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("unreachable", request=request)

    mailer = ResendMailer(
        httpx2.AsyncClient(transport=httpx2.MockTransport(refuse)),
        api_key="re_test",
        from_address="eulen@example.com",
        endpoint=ENDPOINT,
    )

    assert await mailer.send(MESSAGE) is False


@pytest.mark.parametrize(
    ("api_key", "from_address", "configured"),
    [
        ("re_test", "eulen@example.com", True),
        (None, "eulen@example.com", False),
        ("re_test", None, False),
    ],
)
def test_the_mailer_needs_both_a_key_and_a_sender(
    api_key: str | None, from_address: str | None, configured: bool
) -> None:
    import httpx2

    mailer = ResendMailer(
        httpx2.AsyncClient(), api_key=api_key, from_address=from_address, endpoint=ENDPOINT
    )

    assert mailer.is_configured is configured


async def test_a_configured_mailer_posts_both_parts_the_icon_and_the_key_to_the_provider() -> None:
    """§32.15's launch implementation, over a recorded contract rather than a live account.

    A notification is sent as the account emails are (founder decision D22): the designed HTML
    beside the plain-text part, the app icon as an inline attachment the HTML references by
    `cid:`, and the message's own idempotency key, so a re-asked send is never a second email.
    """
    import base64

    import httpx2

    seen: list[dict[str, object]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("Authorization"),
                "key": request.headers.get("Idempotency-Key"),
                "body": json.loads(request.content),
            }
        )
        return httpx2.Response(200, json={"id": "re_1"})

    mailer = ResendMailer(
        httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        api_key="re_test",
        from_address="eulen@example.com",
        endpoint=ENDPOINT,
    )

    sent = await mailer.send(MESSAGE)

    assert sent is True
    assert seen[0]["url"] == ENDPOINT
    assert seen[0]["auth"] == "Bearer re_test"
    assert seen[0]["key"] == MESSAGE.idempotency_key
    body = seen[0]["body"]
    assert isinstance(body, dict)
    assert body["from"] == "eulen@example.com"
    assert body["to"] == ["student@example.edu.jo"]
    assert body["subject"] == MESSAGE.subject
    assert body["html"] == MESSAGE.html
    assert body["text"] == MESSAGE.text
    assert body["attachments"] == [
        {
            "content": base64.b64encode(APP_ICON.data).decode("ascii"),
            "filename": APP_ICON.filename,
            "content_type": APP_ICON.content_type,
            "content_id": APP_ICON.content_id,
        }
    ]


async def test_a_rejected_send_is_reported_rather_than_raised() -> None:
    """A transactional email is the second of two channels for the same fact."""
    import httpx2

    mailer = ResendMailer(
        httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _request: httpx2.Response(422, json={}))
        ),
        api_key="re_test",
        from_address="eulen@example.com",
        endpoint=ENDPOINT,
    )

    assert await mailer.send(MESSAGE) is False


def test_the_process_mailer_is_null_where_nothing_is_configured() -> None:
    """§32.44: "not configured" is a state the system has and should be able to name."""
    import httpx2

    from config import Environment, load_settings

    assert build_mailer(load_settings(Environment.TEST), httpx2.AsyncClient()).is_configured is (
        False
    )


async def test_a_rate_limited_send_is_re_asked_after_the_wait_resend_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resend allows 10 requests a second per team and answers the 11th with a `429` named
    `rate_limit_exceeded` and a `retry-after`; a short wait clears it, so the email is not lost."""
    import httpx2

    from eulen.services import mail

    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(mail, "sleep", record)
    answers = [
        httpx2.Response(429, headers={"retry-after": "2"}, json={"name": "rate_limit_exceeded"}),
        httpx2.Response(200, json={"id": "re_1"}),
    ]
    mailer = ResendMailer(
        httpx2.AsyncClient(transport=httpx2.MockTransport(lambda _request: answers.pop(0))),
        api_key="re_test",
        from_address="eulen@example.com",
        endpoint=ENDPOINT,
    )

    assert await mailer.send(MESSAGE) is True
    assert waits == [2.0]


async def test_a_spent_quota_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """`daily_quota_exceeded` and `monthly_quota_exceeded` are also `429`s, and no wait inside a
    job changes them."""
    import httpx2

    from eulen.services import mail

    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(mail, "sleep", record)
    calls: list[int] = []

    def respond(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        return httpx2.Response(429, json={"name": "monthly_quota_exceeded"})

    mailer = ResendMailer(
        httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        api_key="re_test",
        from_address="eulen@example.com",
        endpoint=ENDPOINT,
    )

    assert await mailer.send(MESSAGE) is False
    assert len(calls) == 1
    assert waits == []


async def test_a_rate_limit_that_persists_gives_up_after_two_retries_and_a_long_wait_is_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx2

    from eulen.services import mail

    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(mail, "sleep", record)
    calls: list[int] = []

    def respond(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        return httpx2.Response(
            429, headers={"retry-after": "600"}, json={"name": "rate_limit_exceeded"}
        )

    mailer = ResendMailer(
        httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        api_key="re_test",
        from_address="eulen@example.com",
        endpoint=ENDPOINT,
    )

    assert await mailer.send(MESSAGE) is False
    assert len(calls) == mail.RATE_LIMIT_RETRIES + 1
    assert waits == [mail.MAXIMUM_RATE_LIMIT_WAIT_SECONDS] * mail.RATE_LIMIT_RETRIES


async def test_a_re_asked_send_carries_the_same_idempotency_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider returns its first answer for a key it has seen, so a send re-asked after a
    rate limit is one email however many requests it took."""
    import httpx2

    from eulen.services import mail

    async def record(_seconds: float) -> None:
        return None

    monkeypatch.setattr(mail, "sleep", record)
    keys: list[str | None] = []
    answers = [
        httpx2.Response(429, json={"name": "rate_limit_exceeded"}),
        httpx2.Response(200, json={"id": "re_1"}),
    ]

    def respond(request: httpx2.Request) -> httpx2.Response:
        keys.append(request.headers.get("Idempotency-Key"))
        return answers.pop(0)

    mailer = ResendMailer(
        httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        api_key="re_test",
        from_address="eulen@example.com",
        endpoint=ENDPOINT,
    )

    assert await mailer.send(MESSAGE) is True
    assert keys == [MESSAGE.idempotency_key, MESSAGE.idempotency_key]


# ------------------------------------------------------------- the email a row sends ---


@pytest.mark.parametrize(
    ("language", "opening"),
    [
        (Language.EN, '<!DOCTYPE html><html lang="en" dir="ltr">'),
        (Language.AR, '<!DOCTYPE html><html lang="ar" dir="rtl">'),
    ],
)
async def test_the_email_is_the_rows_designed_message_in_the_students_language(
    database: object, session: AsyncSession, language: Language, opening: str
) -> None:
    """D22 and D23: the row's email is rendered in Eulen's one design, in the language the
    student saved, with the icon inline and the row's own key."""
    from eulen.accounts.email_layout import render
    from eulen.services import copy

    user = await account(session, language=language)
    await session.commit()
    mailer = RecordingMailer()

    row = await notifier(database, RecordingStream(), mailer).raise_for(
        user.id, category=NotificationCategory.USAGE_WINDOW, payload=USAGE_LOW, at=datetime.now(UTC)
    )

    assert row is not None
    [message] = mailer.sent
    link = UNSUBSCRIBE.link(
        user.id, NotificationCategory.USAGE_WINDOW, today=datetime.now(UTC).date()
    )
    expected = render(
        copy.email(
            NotificationCategory.USAGE_WINDOW,
            language,
            USAGE_LOW,
            client_origin=CLIENT_ORIGIN,
            unsubscribe_link=link,
        ),
        language,
    )
    assert message.to == "student@example.edu.jo"
    assert (message.subject, message.html, message.text) == (
        expected.subject,
        expected.html,
        expected.text,
    )
    assert message.html.startswith(opening)
    assert message.inline_images == (APP_ICON,)
    assert message.idempotency_key == f"eulen-notification/{row.id}"
    assert f'href="{CLIENT_ORIGIN}/"' in message.html
    assert f"{CLIENT_ORIGIN}/" in message.text.splitlines()
    assert message.headers == {
        "List-Unsubscribe": f"<{link}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }
    assert link in message.text.splitlines()


async def test_without_unsubscribe_links_the_email_carries_no_unsubscribe_header(
    database: object, session: AsyncSession
) -> None:
    """A development deployment has no key to sign with; it sends the email without the
    headers rather than with a link nothing would honour."""
    user = await account(session)
    await session.commit()
    mailer = RecordingMailer()

    await notifier(database, RecordingStream(), mailer, unsubscribe=None).raise_for(
        user.id, category=NotificationCategory.WEEKLY_RECAP, payload=RECAP, at=datetime.now(UTC)
    )

    [message] = mailer.sent
    assert message.headers == {}
    assert "unsubscribe" not in message.html


async def test_without_a_client_origin_the_email_has_the_same_words_and_no_button(
    database: object, session: AsyncSession
) -> None:
    """A deployment with no client origin cannot say where the client is, so it sends the words
    without a link rather than a button that goes nowhere."""
    user = await account(session)
    await session.commit()
    mailer = RecordingMailer()

    await notifier(
        database, RecordingStream(), mailer, client_origin=None, unsubscribe=None
    ).raise_for(
        user.id, category=NotificationCategory.WEEKLY_RECAP, payload=RECAP, at=datetime.now(UTC)
    )

    [message] = mailer.sent
    assert "<a " not in message.html
    assert "http" not in message.text


async def test_a_row_reaches_the_provider_as_one_designed_message_and_is_marked_emailed(
    database: object, session: AsyncSession
) -> None:
    """The whole path a worker takes, against the real mailer: the durable row, the email
    rendered in the student's language, the request Resend receives — both parts, the icon, the
    row's key — and `emailed_at` written once the provider accepts it."""
    import httpx2

    user = await account(session, language=Language.AR)
    await session.commit()
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json={"id": "re_1"})

    mailer = ResendMailer(
        httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        api_key="re_test",
        from_address="Eulen <no-reply@eulen.test>",
        endpoint=ENDPOINT,
    )
    at = datetime.now(UTC)

    row = await notifier(database, RecordingStream(), mailer).raise_for(
        user.id, category=NotificationCategory.BILLING, payload=SEAT_NOTICE, at=at
    )

    assert row is not None
    [request] = requests
    assert request.headers["Idempotency-Key"] == f"eulen-notification/{row.id}"
    body = json.loads(request.content)
    assert body["to"] == ["student@example.edu.jo"]
    assert (
        body["subject"]
        == "ينتهي اشتراكك عبر Jordan University of Science and Technology في ١٠ ديسمبر ٢٠٢٦"
    )
    assert body["html"].startswith('<!DOCTYPE html><html lang="ar" dir="rtl">')
    # A billing email's button opens the student's plan page, where billing settings are.
    assert f'href="{CLIENT_ORIGIN}/plan"' in body["html"]
    assert "إعدادات الإشعارات" in body["text"]
    assert [attachment["content_id"] for attachment in body["attachments"]] == [APP_ICON.content_id]
    assert body["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert body["headers"]["List-Unsubscribe"].startswith(
        "<https://api.eulen.test/v1/notifications/unsubscribe?token="
    )
    stored = await session.get(Notification, row.id, populate_existing=True)
    assert stored is not None and stored.emailed_at == at


async def test_a_payload_its_email_cannot_be_written_from_costs_the_email_and_not_the_caller(
    database: object, session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """The row is committed and streamed before the email is written, so a payload a sender
    got wrong loses the email and nothing else: the sender's job is not failed after its durable
    half succeeded, nothing is sent, `emailed_at` stays empty, and the failure is an error that
    names the category and no payload value."""
    user = await account(session)
    await session.commit()
    stream, mailer = RecordingStream(), RecordingMailer()

    row = await notifier(database, stream, mailer).raise_for(
        user.id,
        category=NotificationCategory.USAGE_WINDOW,
        payload={"reset": False, "secret-ish": "do-not-log"},
        at=datetime.now(UTC),
    )

    assert row is not None
    assert len(stream.published) == 1
    assert mailer.sent == []
    stored = await session.get(Notification, row.id, populate_existing=True)
    assert stored is not None and stored.emailed_at is None
    [record] = [r for r in caplog.records if r.getMessage().startswith("Notification email")]
    assert record.levelname == "ERROR"
    assert record.notification_category == "usage_window"  # type: ignore[attr-defined]
    assert "do-not-log" not in record.getMessage()
