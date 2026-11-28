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
4. **Every category's copy exists in both languages** (§22.1). There is no way to declare
   a user-visible string here while writing only one of them.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

import pytest
from babel import Locale
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts.copy import CountedText
from eulen.accounts.models import Language, User
from eulen.chat.streaming import EventKind, notification_event
from eulen.data.engine import Database
from eulen.retention.streak import MILESTONES
from eulen.services import copy as retention_copy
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


def test_the_category_enum_is_exactly_section_17_4s_six() -> None:
    """§17.4 names six, and the enum being closed is what enforces "no notification
    category exists purely to drive re-engagement"."""
    assert {category.value for category in NotificationCategory} == {
        "streak_milestone",
        "agent_task_result",
        "council_ready",
        "weekly_recap",
        "usage_window",
        "billing",
    }


def test_every_category_has_copy_in_both_languages() -> None:
    """§22.1's first binding consequence: there is no English-only path.

    A category added without copy is a `KeyError` here rather than an email that sends an
    empty message.
    """
    for category in NotificationCategory:
        for language in Language:
            values = {"days": 7, "task": "Watch the syllabus page", "degraded": False}
            assert retention_copy.subject(category, language, **values)
            assert retention_copy.body(category, language, **values)


def test_the_streak_copy_states_the_count_and_nothing_about_losing_it() -> None:
    """§17.2's rule reaching the one place a model or a writer could supply enthusiasm.

    No "don't lose it" clause anywhere: a broken streak is never pushed as a loss, and copy
    that pre-emptively warns about one is the same pressure applied earlier.
    """
    english = retention_copy.body(NotificationCategory.STREAK_MILESTONE, Language.EN, days=7)

    assert "7" in english
    for forbidden in ("don't lose", "keep it", "streak alive", "!"):
        assert forbidden not in english.lower()


# ------------------------------------------------ the rungs' count agreement (§17.2) ---
#
# F5: the counted noun's shape is the number's, so one fixed Arabic noun form cannot serve
# the ladder. The category of every rung is asked of `babel` at run time — the same CLDR
# rules `CountedText` selects with — so a rule change re-checks every rung instead of
# leaving an expectation written under the old rules in place.

ARABIC_NOUN: Final[dict[str, str]] = {"few": "أيام", "many": "يومًا", "other": "يوم"}
"""The counted-noun form each Arabic category selects, per MSA agreement: 3–10 take the
plural, 11–99 the singular accusative, and 100 with its multiples the singular genitive —
after مئتان the noun is that same singular genitive; only the numeral is a dual."""

ARABIC_BY_RUNG: Final[dict[int, tuple[str, str]]] = {
    3: ("لقد درست ٣ أيام على التوالي.", "٣ أيام على التوالي"),
    7: ("لقد درست ٧ أيام على التوالي.", "٧ أيام على التوالي"),
    14: ("لقد درست ١٤ يومًا على التوالي.", "١٤ يومًا على التوالي"),
    30: ("لقد درست ٣٠ يومًا على التوالي.", "٣٠ يومًا على التوالي"),
    60: ("لقد درست ٦٠ يومًا على التوالي.", "٦٠ يومًا على التوالي"),
    100: ("لقد درست ١٠٠ يوم على التوالي.", "١٠٠ يوم على التوالي"),
    200: ("لقد درست ٢٠٠ يوم على التوالي.", "٢٠٠ يوم على التوالي"),
    365: ("لقد درست ٣٦٥ يومًا على التوالي.", "٣٦٥ يومًا على التوالي"),
}
"""Each rung's authored Arabic, as `(body, subject)`, so the wording is pinned and not
just the noun form the categories above name. The count is in Arabic-Indic digits, the
digit system Eulen's Arabic interface uses (founder decision, 2026-11-21), so an email and
the screen it points back to write the same number the same way."""

_ARABIC_INDIC: Final = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


def test_the_expected_arabic_covers_the_whole_ladder() -> None:
    """A guard on the checks below: a rung added to `MILESTONES` without an authored
    sentence fails here rather than going unrendered."""
    assert set(ARABIC_BY_RUNG) == set(MILESTONES)


@pytest.mark.parametrize("days", sorted(ARABIC_BY_RUNG))
def test_every_rung_renders_its_own_authored_arabic(days: int) -> None:
    body_text, subject_text = ARABIC_BY_RUNG[days]

    assert retention_copy.body(NotificationCategory.STREAK_MILESTONE, Language.AR, days=days) == (
        body_text
    )
    assert (
        retention_copy.subject(NotificationCategory.STREAK_MILESTONE, Language.AR, days=days)
        == subject_text
    )


@pytest.mark.parametrize("days", MILESTONES)
def test_the_arabic_agrees_with_the_category_babel_files_the_rung_under(days: int) -> None:
    """The grammar is the category's: the noun in each rendered string is the form
    authored for the category `babel` reports for that rung, asked at run time — so a
    CLDR rule change fails here rather than rendering a form whose category moved under
    it. The phrase after the noun is what makes the check exact: `يوم` is a substring of
    `يومًا`, so only the full `{noun} على التوالي` distinguishes the two."""
    noun = ARABIC_NOUN[Locale("ar").plural_form(days)]

    body_text = retention_copy.body(NotificationCategory.STREAK_MILESTONE, Language.AR, days=days)
    subject_text = retention_copy.subject(
        NotificationCategory.STREAK_MILESTONE, Language.AR, days=days
    )

    assert f"{noun} على التوالي" in body_text
    assert f"{noun} على التوالي" in subject_text
    assert str(days).translate(_ARABIC_INDIC) in body_text
    assert str(days).translate(_ARABIC_INDIC) in subject_text
    assert not re.search(r"[0-9]", body_text + subject_text)


def test_the_ladder_reaches_only_categories_the_streak_copy_authors() -> None:
    """The `KeyError` contract read from the other side: every rung lands on an authored
    form, and every authored form is reachable — so the authored set is exactly what the
    ladder can ask for."""
    reached = {Locale("ar").plural_form(days) for days in MILESTONES}
    subject_text = retention_copy._SUBJECTS[NotificationCategory.STREAK_MILESTONE]

    assert isinstance(subject_text, CountedText)
    assert reached == set(retention_copy.STREAK_MILESTONE.ar)
    assert reached == set(subject_text.ar)


@pytest.mark.parametrize("days", MILESTONES)
def test_the_english_copy_is_correct_at_every_rung(days: int) -> None:
    """English authors the one category its rules reach here (`other`), and every rung
    renders it — the type is not Arabic-special-cased (`CountedText`)."""
    assert (
        retention_copy.body(NotificationCategory.STREAK_MILESTONE, Language.EN, days=days)
        == f"You've studied {days} days in a row."
    )
    assert (
        retention_copy.subject(NotificationCategory.STREAK_MILESTONE, Language.EN, days=days)
        == f"{days} days in a row"
    )


@pytest.mark.parametrize("days", [1, 2])
def test_a_count_outside_the_ladder_raises_rather_than_borrowing_a_form(days: int) -> None:
    """CLDR's `one` and `two` are deliberately unauthored — the ladder starts at three —
    and the failure is loud. Rendering `أيام` for a count that selected nothing is exactly
    the defect this change removes, so it must not come back as a fallback."""
    with pytest.raises(KeyError):
        retention_copy.body(NotificationCategory.STREAK_MILESTONE, Language.AR, days=days)
    with pytest.raises(KeyError):
        retention_copy.subject(NotificationCategory.STREAK_MILESTONE, Language.AR, days=days)


def test_a_degraded_task_reads_differently_from_one_that_found_nothing() -> None:
    """§14.3: a task that cannot locate its target surfaces a degraded state, "never
    'nothing new'" — two opposite facts that one sentence would blur."""
    result = retention_copy.body(
        NotificationCategory.AGENT_TASK_RESULT, Language.EN, task="Watch it", degraded=False
    )
    degraded = retention_copy.body(
        NotificationCategory.AGENT_TASK_RESULT, Language.EN, task="Watch it", degraded=True
    )

    assert result != degraded
    assert "couldn't reach" in degraded


def test_the_billing_copy_names_no_amount() -> None:
    """Stripe is the sole source of truth for money (§19.1).

    A notification that summarised an amount would be a second source for it — one that
    could disagree, in an email, about somebody's card.
    """
    english = retention_copy.body(NotificationCategory.BILLING, Language.EN)

    assert "$" not in english
    assert not any(character.isdigit() for character in english)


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
        self.sent: list[tuple[str, str, str]] = []

    @property
    def is_configured(self) -> bool:
        return self._configured

    async def send(self, *, to: str, subject: str, body: str) -> bool:
        self.sent.append((to, subject, body))
        return self._sends


def notifier(database: object, stream: object, mailer: object) -> notifications.Notifier:
    return notifications.Notifier(database, stream, mailer)  # type: ignore[arg-type]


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
        payload={"recap_id": str(uuid.uuid4())},
        at=datetime.now(UTC),
    )

    assert row is not None
    assert len(stream.published) == 1
    assert len(mailer.sent) == 1
    listed = await notifications.listing(session, user.id)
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
    assert len(await notifications.listing(session, user.id)) == 1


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
    assert [item.id for item in await notifications.listing(session, user.id)] == [row.id]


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
    assert await notifications.listing(session, user_id) == []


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
        payload={},
        at=datetime.now(UTC),
    )

    assert row is not None
    assert mailer.sent == []
    stored = (await notifications.listing(session, user.id))[0]
    assert stored.emailed_at is None


async def test_a_sent_email_is_recorded_on_the_row(database: object, session: AsyncSession) -> None:
    """`emailed_at` records which of the two deliveries actually happened."""
    user = await account(session)
    await session.commit()
    at = datetime.now(UTC)

    await notifier(database, RecordingStream(), RecordingMailer()).raise_for(
        user.id, category=NotificationCategory.USAGE_WINDOW, payload={"reset": False}, at=at
    )

    stored = (await notifications.listing(session, user.id))[0]
    assert stored.emailed_at is not None


async def test_a_soft_deleted_account_is_told_nothing(
    database: object, session: AsyncSession
) -> None:
    """§4.6 hides the account from Eulen's future responses, and an email to a deleted
    account is exactly such a response."""
    user = await account(session)
    user.deleted_at = datetime.now(UTC)
    await session.commit()
    mailer = RecordingMailer()

    row = await notifier(database, RecordingStream(), mailer).raise_for(
        user.id, category=NotificationCategory.WEEKLY_RECAP, payload={}, at=datetime.now(UTC)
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
    assert await notifications.listing(session, user.id) == []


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
        user.id, category=NotificationCategory.WEEKLY_RECAP, payload={}, at=datetime.now(UTC)
    )

    assert row is not None and row.in_app is False
    assert len(mailer.sent) == 1
    assert stream.published == [], "nothing is streamed to a student who switched it off"
    assert await notifications.listing(session, user.id) == []
    assert await notifications.listing(session, user.id, unread_only=True) == []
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
        user.id, category=NotificationCategory.BILLING, payload={}, at=datetime.now(UTC)
    )

    await notifications.set_preference(
        session,
        user.id,
        category=NotificationCategory.BILLING,
        channel=NotificationChannel.IN_APP,
        enabled=True,
    )
    await session.commit()

    assert await notifications.listing(session, user.id) == []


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
        user.id, category=NotificationCategory.WEEKLY_RECAP, payload={}, at=datetime.now(UTC)
    )

    assert row is not None and row.in_app is True
    assert mailer.sent == []
    assert len(stream.published) == 1
    assert [entry.id for entry in await notifications.listing(session, user.id)] == [row.id]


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
        payload={"reset": False},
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
    assert len(await notifications.listing(session, user.id)) == 1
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

    assert len(await notifications.listing(session, user.id)) == 4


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
    assert len(await notifications.listing(session, user.id)) == 1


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
        payload={},
        read_at=datetime.now(UTC),
    )
    session.add_all([unread, read])
    await session.flush()

    assert len(await notifications.listing(session, user.id, unread_only=True)) == 1
    assert len(await notifications.listing(session, user.id)) == 2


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


def test_the_null_mailer_is_an_honest_unavailable_rather_than_a_none() -> None:
    """ "Not configured" is a state the system has and should be able to name — a `None`
    collaborator makes every caller responsible for remembering it (§32.44)."""
    assert NullMailer().is_configured is False


async def test_the_null_mailer_sends_nothing_and_says_so() -> None:
    assert await NullMailer().send(to="a@b.c", subject="s", body="b") is False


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

    assert await mailer.send(to="student@example.edu.jo", subject="s", body="b") is False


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


async def test_a_configured_mailer_posts_the_message_to_the_provider() -> None:
    """§32.15's launch implementation, over a recorded contract rather than a live account.

    Plain text in both languages, and that is a §22.1 decision rather than a shortcut: HTML
    would need `dir="rtl"` for Arabic and not for English — two templates, of which one gets
    tested. A mail client's own bidi algorithm renders both equally well.
    """
    import httpx2

    seen: list[dict[str, object]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("Authorization"),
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

    sent = await mailer.send(
        to="student@example.edu.jo", subject="ملخّص أسبوعك", body="تم تلخيص أسبوعك."
    )

    assert sent is True
    assert seen[0]["url"] == ENDPOINT
    assert seen[0]["auth"] == "Bearer re_test"
    body = seen[0]["body"]
    assert isinstance(body, dict)
    assert body["to"] == ["student@example.edu.jo"]
    # Text, never HTML — see the docstring.
    assert "html" not in body
    assert body["text"] == "تم تلخيص أسبوعك."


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

    assert await mailer.send(to="a@b.c", subject="s", body="b") is False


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

    assert await mailer.send(to="student@example.edu.jo", subject="s", body="b") is True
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

    assert await mailer.send(to="student@example.edu.jo", subject="s", body="b") is False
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

    assert await mailer.send(to="student@example.edu.jo", subject="s", body="b") is False
    assert len(calls) == mail.RATE_LIMIT_RETRIES + 1
    assert waits == [mail.MAXIMUM_RATE_LIMIT_WAIT_SECONDS] * mail.RATE_LIMIT_RETRIES
