"""§17.2's streak: the student's own day, counted from what actually happened.

Three properties carry the whole surface and each would fail silently if it broke:

1. **A message sent *and answered*.** A generation that failed, was stopped before its first
   word or is still streaming is not a study interaction, and counting one would inflate a
   number the student is shown.
2. **The student's local day, not UTC's.** §17.2: "a day boundary computed in UTC would
   break a streak for a student studying at 1am local time, which would be a fabricated
   loss."
3. **The roll counts rather than increments.** §24.3 assumes at-least-once execution, so
   the job runs twice sooner or later — and an increment would fabricate a turn that
   §17.3's recap then reports back to the student.

And one property that is an absence: **there is no notification for a broken streak**, and
`NotificationCategory` contains no member that could express one (§17.2, §17.4).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.chat.models import (
    Generation,
    GenerationStatus,
    Message,
    MessageRole,
    Thread,
    was_answered,
)
from eulen.retention import streak as streaks
from eulen.services.models import DailyActivity, NotificationCategory

AMMAN = "Asia/Amman"
"""Jordan's zone — the product's primary audience (`AIMWARE_CONCEPT.md` §4.3.1), and three
hours ahead of UTC, which is what makes the 1am case §17.2 names reproducible."""


async def account(session: AsyncSession, *, timezone: str | None = AMMAN) -> User:
    user = User(
        email="student@example.edu.jo", email_verified_at=datetime.now(UTC), timezone=timezone
    )
    session.add(user)
    await session.flush()
    return user


async def turn(
    session: AsyncSession,
    user: User,
    *,
    at: datetime,
    status: GenerationStatus = GenerationStatus.COMPLETE,
    content: str = "An answer",
) -> Generation:
    """One turn whose generation reached `status` at `at`, with `content` stored."""
    thread = Thread(user_id=user.id)
    session.add(thread)
    await session.flush()
    message = Message(
        thread_id=thread.id,
        role=MessageRole.ASSISTANT,
        content=content,
        branch_root_id=uuid.uuid4(),
        sequence=1,
    )
    session.add(message)
    await session.flush()
    generation = Generation(
        user_id=user.id,
        message_id=message.id,
        status=status,
        purpose="chat",
        reasoning_effort="high",
        created_at=at,
    )
    session.add(generation)
    await session.flush()
    return generation


# --------------------------------------------------------------- the local day ---


def test_a_1am_local_session_is_counted_on_the_local_day() -> None:
    """§17.2's own example, and the reason the roll is not computed in UTC.

    A student in Amman studying at 1am on the 7th is at 22:00 UTC on the 6th. A UTC day
    boundary would file the session on the previous day — and a streak that "broke" because
    of it would be a fabricated loss.
    """
    at = datetime(2026, 9, 6, 22, 0, tzinfo=UTC)

    assert streaks.local_day(at, streaks.resolve_zone(AMMAN)) == date(2026, 9, 7)
    assert streaks.local_day(at, streaks.resolve_zone(None)) == date(2026, 9, 6)


def test_an_unrecognised_zone_falls_back_rather_than_refusing() -> None:
    """Unlike §14.2's scheduler, which refuses one outright — and the difference is what
    each is deciding.

    A task refusing to be created because its timezone is unknown is an honest refusal a
    student can act on. A turn that has already been answered must still be counted;
    dropping it would silently shorten a streak to protect a label.
    """
    assert streaks.resolve_zone("Mars/Olympus") is UTC
    assert streaks.resolve_zone(None) is UTC


# ------------------------------------------------------- what counts as qualifying ---


async def test_only_a_completed_generation_rolls_the_day(session: AsyncSession) -> None:
    """ "A message sent and answered. Not app opens, not idle sessions"."""
    user = await account(session)
    at = datetime.now(UTC)
    await turn(session, user, at=at, status=GenerationStatus.FAILED)

    assert await streaks.record_turn(session, user.id, at=at, timezone_name=AMMAN) is None

    await turn(session, user, at=at, status=GenerationStatus.COMPLETE)
    rolled = await streaks.record_turn(session, user.id, at=at, timezone_name=AMMAN)

    assert rolled is not None
    assert rolled.turns == 1


async def test_an_answer_that_ran_out_of_room_still_rolls_the_day(session: AsyncSession) -> None:
    """A `truncated` turn was answered: delivered, stored and charged (founder, 2026-10-17).
    It is a study interaction like any other, so it counts toward the streak."""
    user = await account(session)
    at = datetime.now(UTC)
    await turn(session, user, at=at, status=GenerationStatus.TRUNCATED)

    rolled = await streaks.record_turn(session, user.id, at=at, timezone_name=AMMAN)

    assert rolled is not None
    assert rolled.turns == 1


@pytest.mark.parametrize("status", list(GenerationStatus))
@pytest.mark.parametrize("content", ["", "A first sentence"])
async def test_a_stopped_answer_counts_where_some_of_it_was_shown(
    session: AsyncSession, status: GenerationStatus, content: str
) -> None:
    """§32.142's one rule, held against every status: the roll's query and the predicate the
    conductor and the job read say the same of the same turn."""
    user = await account(session)
    at = datetime.now(UTC)
    await turn(session, user, at=at, status=status, content=content)

    rolled = await streaks.record_turn(session, user.id, at=at, timezone_name=AMMAN)

    answered = status in (GenerationStatus.COMPLETE, GenerationStatus.TRUNCATED) or (
        status is GenerationStatus.CANCELLED and content != ""
    )
    assert was_answered(status, content) is answered
    assert (rolled is not None) is answered


async def test_the_roll_counts_rather_than_increments_so_a_retry_cannot_inflate_it(
    session: AsyncSession,
) -> None:
    """§24.3's at-least-once execution, made safe.

    An increment would fabricate a turn — and §17.3's recap reports the figure straight
    back to the student as "messages exchanged".
    """
    user = await account(session)
    at = datetime.now(UTC)
    await turn(session, user, at=at)
    await turn(session, user, at=at)

    first = await streaks.record_turn(session, user.id, at=at, timezone_name=AMMAN)
    second = await streaks.record_turn(session, user.id, at=at, timezone_name=AMMAN)

    assert first is not None and second is not None
    assert first.turns == second.turns == 2


async def test_the_zone_the_day_was_computed_in_is_recorded_on_the_row(
    session: AsyncSession,
) -> None:
    """So a streak that looks wrong is diagnosable rather than mysterious."""
    user = await account(session, timezone=None)
    at = datetime.now(UTC)
    await turn(session, user, at=at)

    rolled = await streaks.record_turn(session, user.id, at=at, timezone_name=None)

    assert rolled is not None
    assert rolled.timezone is None


# ---------------------------------------------------------------- counting back ---


async def roll(session: AsyncSession, user: User, *days: date) -> None:
    for day in days:
        session.add(DailyActivity(user_id=user.id, local_day=day, turns=1, timezone=AMMAN))
    await session.flush()


async def test_consecutive_days_count_and_a_gap_ends_the_streak(session: AsyncSession) -> None:
    user = await account(session)
    at = datetime.now(UTC)
    today = streaks.local_day(at, streaks.resolve_zone(AMMAN))
    await roll(
        session,
        user,
        today,
        today - timedelta(days=1),
        today - timedelta(days=2),
        # A gap: the day before this one is missing, so the streak stops at three.
        today - timedelta(days=4),
    )

    current = await streaks.current(session, user.id, at=at, timezone_name=AMMAN)

    assert current.days == 3
    assert current.last_active_day == today
    assert current.active_today is True


async def test_today_not_yet_studied_does_not_break_a_live_streak(
    session: AsyncSession,
) -> None:
    """The day is not over. A streak that ended yesterday is still live; one that ended the
    day before is not."""
    user = await account(session)
    at = datetime.now(UTC)
    today = streaks.local_day(at, streaks.resolve_zone(AMMAN))
    await roll(session, user, today - timedelta(days=1), today - timedelta(days=2))

    current = await streaks.current(session, user.id, at=at, timezone_name=AMMAN)

    assert current.days == 2
    assert current.active_today is False


async def test_a_broken_streak_is_stated_plainly_with_the_last_active_day(
    session: AsyncSession,
) -> None:
    """§17.2: "a broken streak is stated plainly if the student looks for it".

    Zero alone would be unusable copy — "you last studied on Thursday" needs the day, which
    is why `Streak` carries three fields rather than a number.
    """
    user = await account(session)
    at = datetime.now(UTC)
    today = streaks.local_day(at, streaks.resolve_zone(AMMAN))
    await roll(session, user, today - timedelta(days=5))

    current = await streaks.current(session, user.id, at=at, timezone_name=AMMAN)

    assert current.days == 0
    assert current.last_active_day == today - timedelta(days=5)


async def test_an_account_that_has_never_studied_has_no_last_active_day(
    session: AsyncSession,
) -> None:
    """`None` rather than a date, because there is no day to name."""
    user = await account(session)

    current = await streaks.current(session, user.id, at=datetime.now(UTC), timezone_name=AMMAN)

    assert current.days == 0
    assert current.last_active_day is None


class Pages:
    """`streak.PagesRead` with a fixed answer."""

    def __init__(self, read: int) -> None:
        self.read = read

    async def between(self, *_: object, **__: object) -> int:
        return self.read


async def test_reading_counts_from_three_pages_and_never_lowers_the_day(
    session: AsyncSession,
) -> None:
    user = await account(session)
    at = datetime.now(UTC)

    async def read(pages: int) -> DailyActivity | None:
        return await streaks.record_reading(
            session, user.id, Pages(pages), at=at, timezone_name=AMMAN
        )

    assert await read(streaks.READING_PAGES - 1) is None
    day = await read(streaks.READING_PAGES + 2)
    assert day is not None
    assert (day.pages_read, day.turns, day.cards_reviewed) == (5, 0, 0)
    # Two of those pages were read again on a later day, so they are no longer this day's.
    again = await read(streaks.READING_PAGES)
    assert again is not None
    await session.refresh(again)
    assert again.pages_read == 5
    assert (await streaks.current(session, user.id, at=at, timezone_name=AMMAN)).days == 1


async def test_the_record_keeps_what_a_break_ends(session: AsyncSession) -> None:
    """Longest run, every day, and each rung on the first day it was reached: a second run through
    the same rung does not move it, and today's shorter run does not lower the longest."""
    user = await account(session)
    first, second = date(2026, 9, 1), date(2026, 10, 1)
    await roll(session, user, *(first + timedelta(days=offset) for offset in range(8)))
    await roll(session, user, *(second + timedelta(days=offset) for offset in range(4)))

    record = await streaks.study_record(session, user.id)

    assert (record.longest_streak, record.study_days) == (8, 12)
    assert record.milestones == (
        streaks.Reached(days=3, on=date(2026, 9, 3)),
        streaks.Reached(days=7, on=date(2026, 9, 7)),
    )


async def test_a_run_of_any_length_is_counted_whole_and_agrees_with_the_record(
    session: AsyncSession,
) -> None:
    """A bound on the look back would make the current streak shorter than the longest."""
    user = await account(session)
    last = date(2026, 12, 23)
    await roll(session, user, *(last - timedelta(days=offset) for offset in range(450)))

    current = await streaks.as_of(session, user.id, day=last)
    record = await streaks.study_record(session, user.id)

    assert (current.days, record.longest_streak) == (450, 450)
    assert [reached.days for reached in record.milestones] == list(streaks.MILESTONES)


async def test_an_account_that_has_never_studied_has_an_empty_record(
    session: AsyncSession,
) -> None:
    user = await account(session)

    assert await streaks.study_record(session, user.id) == streaks.StudyRecord(0, 0, ())


async def test_a_past_days_streak_is_what_it_was_that_day_whatever_came_after(
    session: AsyncSession,
) -> None:
    """The defect this holds: the weekly recap read the streak at the moment its sweep ran, so
    a turn on the Monday it was generated lengthened the streak it reported for the week before.
    `as_of` reads nothing after the day it is asked about."""
    user = await account(session)
    sunday = date(2026, 9, 6)
    await roll(
        session,
        user,
        *(sunday - timedelta(days=offset) for offset in range(4)),
        sunday + timedelta(days=1),
        sunday + timedelta(days=2),
    )

    then = await streaks.as_of(session, user.id, day=sunday)

    assert (then.days, then.last_active_day, then.active_today) == (4, sunday, True)


async def test_a_past_day_not_yet_studied_keeps_the_run_that_ended_the_day_before(
    session: AsyncSession,
) -> None:
    """The same rule `current` keeps for today, applied to the day asked about — and a run that
    ended two days before it is broken, even if the student studied again afterwards."""
    user = await account(session)
    sunday = date(2026, 9, 6)
    await roll(session, user, sunday - timedelta(days=1), sunday - timedelta(days=2))
    other = User(email="classmate@example.edu.jo", email_verified_at=datetime.now(UTC))
    session.add(other)
    await session.flush()
    await roll(session, other, sunday - timedelta(days=2), sunday + timedelta(days=1))

    live = await streaks.as_of(session, user.id, day=sunday)
    broken = await streaks.as_of(session, other.id, day=sunday)

    assert (live.days, live.active_today) == (2, False)
    assert (broken.days, broken.last_active_day) == (0, sunday - timedelta(days=2))


async def test_the_rungs_a_window_reached_are_exactly_the_days_a_run_reached_them(
    session: AsyncSession,
) -> None:
    """Read day by day, not from the streak's length at the end: a run that started long
    before the window reached its lower rungs then, a run that broke inside the window still
    reached what it reached, and a rung reached again after a break is one rung."""
    user = await account(session)
    monday, sunday = date(2026, 8, 31), date(2026, 9, 6)
    # 27 days before the window, then Monday to Wednesday: the run reaches 30 on Wednesday,
    # having reached 3, 7 and 14 long before. A gap on Thursday; Friday to Sunday rebuild a
    # run that reaches 3 again.
    await roll(
        session,
        user,
        *(monday - timedelta(days=offset) for offset in range(1, 28)),
        monday,
        monday + timedelta(days=1),
        monday + timedelta(days=2),
        monday + timedelta(days=4),
        monday + timedelta(days=5),
        sunday,
    )

    reached = await streaks.milestones_reached(session, user.id, since=monday, until=sunday)

    assert reached == (30, 3)


async def test_a_run_longer_than_the_top_rung_reaches_nothing_new(session: AsyncSession) -> None:
    """The read starts the top rung before the window. A run older than that is under-counted
    there, and must still never appear to reach a rung — it is past all of them."""
    user = await account(session)
    monday, sunday = date(2026, 8, 31), date(2026, 9, 6)
    top = streaks.MILESTONES[-1]
    await roll(session, user, *(sunday - timedelta(days=offset) for offset in range(top + 40)))

    assert await streaks.milestones_reached(session, user.id, since=monday, until=sunday) == ()


# ------------------------------------------------------------------ milestones ---


def test_a_milestone_fires_only_on_the_day_the_rung_was_reached() -> None:
    """`active_today` is what makes it "just reached" rather than "is currently at".

    Without it, every Dashboard read on a 30-day streak would look like a fresh milestone
    and the notification would fire once per view.
    """
    reached = streaks.Streak(days=7, last_active_day=date(2026, 9, 7), active_today=True)
    standing = streaks.Streak(days=7, last_active_day=date(2026, 9, 6), active_today=False)

    assert streaks.milestone_reached(reached) == 7
    assert streaks.milestone_reached(standing) is None


def test_a_day_that_is_not_a_rung_is_not_a_milestone() -> None:
    """§17.4's "rare and factual by default": a ladder, not every day."""
    assert (
        streaks.milestone_reached(
            streaks.Streak(days=8, last_active_day=date(2026, 9, 7), active_today=True)
        )
        is None
    )


def test_the_ladder_gets_sparser_rather_than_firing_forever() -> None:
    """A student on day 400 has proved the habit; telling them so weekly would be
    re-engagement pressure wearing a milestone's clothes (§17.4)."""
    gaps = [
        later - earlier
        for earlier, later in zip(streaks.MILESTONES, streaks.MILESTONES[1:], strict=False)
    ]

    assert gaps == sorted(gaps)
    assert gaps[-1] > gaps[0]


# ------------------------------------------------------ the notification that is not ---


def test_no_notification_category_can_express_a_broken_streak() -> None:
    """§17.2's enforcement mechanism, asserted rather than described.

    "The backend emits no notification on streak break — that is enforced by the
    notification category enum simply not containing one."
    """
    names = {category.value for category in NotificationCategory}

    assert "streak_milestone" in names
    assert not any("break" in name or "broken" in name or "lost" in name for name in names)


# ------------------------------------------------------------- the recap's window ---


async def test_active_days_is_inclusive_at_both_ends(session: AsyncSession) -> None:
    """A half-open bound on a date is the off-by-one that silently drops a Sunday."""
    user = await account(session)
    monday = date(2026, 8, 31)
    await roll(session, user, monday, monday + timedelta(days=6))

    days = await streaks.active_days(
        session, user.id, since=monday, until=monday + timedelta(days=6)
    )

    assert [day.local_day for day in days] == [monday, monday + timedelta(days=6)]


def test_the_zone_helper_returns_a_real_zone_for_a_known_name() -> None:
    assert streaks.resolve_zone(AMMAN) == ZoneInfo(AMMAN)
