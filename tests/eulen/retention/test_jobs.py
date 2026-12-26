"""§17's background work: the activity roll and the weekly recap sweep.

The two properties Phase 12's verification names for this half:

- **A week with nothing to report generates no recap and no notification.** Held here as
  the *eligibility query*, so a quiet student is never selected at all — there is no path
  on which the sweep spends a model call to discover it has nothing to say.
- **The streak counts a message sent and answered.** A generation that failed, was
  cancelled or is still streaming rolls nothing.

Plus §24.3's standing requirement, held for both: a retried job produces neither a
duplicated turn count nor a second recap for the same seven days.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from eulen.accounts import consent
from eulen.accounts.models import Language, User
from eulen.accounts.reasoning import reasoning_levels
from eulen.accounts.subscriptions import (
    BillingInterval,
    Subscription,
    SubscriptionStatus,
    Tier,
)
from eulen.chat.models import Generation, GenerationStatus, Message, MessageRole, Thread
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork
from eulen.inference.client import Completion, Usage
from eulen.inference.metered import AdmissionDeadlineError
from eulen.inference.wire import Message as WireMessage
from eulen.knowledge.models import CorpusDocument, DocumentKind
from eulen.retention import jobs as retention_jobs
from eulen.retention import recap as recaps
from eulen.retention.streak import MILESTONES, current, local_day, resolve_zone
from eulen.services.models import DailyActivity, Notification, NotificationCategory, Recap
from eulen.services.notifications import Notifier
from eulen.workspace.cards import DueCards, ReviewedCards
from eulen.workspace.models import (
    CardSet,
    CardSetAttempt,
    CardSetCreator,
    CardSetKind,
    PageRead,
)
from eulen.workspace.reading import PagesRead
from tests.conftest import until_waiting_on_a_lock
from tests.eulen.services.written import CLIENT_ORIGIN, UNSUBSCRIBE, WritingMailer, written

AMMAN = "Asia/Amman"

pytestmark = pytest.mark.usefixtures("emails_are_written")


class RecordingNotifier:
    """A notifier that records what it was asked to raise, and with which occurrence.

    Every raise is recorded as raised, so what it shows is what the job asked for; whether
    the database then refuses a repeated occurrence is the real `Notifier`'s, held below and
    in `test_notifications.py`.
    """

    def __init__(self) -> None:
        self.raised: list[tuple[uuid.UUID, NotificationCategory, dict[str, Any]]] = []
        self.occurrences: list[str | None] = []
        self.delivered: list[Notification] = []

    async def raise_for(
        self,
        user_id: uuid.UUID,
        *,
        category: NotificationCategory,
        payload: dict[str, Any],
        at: datetime,
        occurrence: str | None = None,
    ) -> Notification | None:
        written(category, payload)
        self.raised.append((user_id, category, payload))
        self.occurrences.append(occurrence)
        return Notification(user_id=user_id, category=category, payload=payload)

    async def record_for(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        *,
        category: NotificationCategory,
        payload: dict[str, Any],
        occurrence: str | None = None,
    ) -> Notification | None:
        written(category, payload)
        self.raised.append((user_id, category, payload))
        self.occurrences.append(occurrence)
        return Notification(user_id=user_id, category=category, payload=payload)

    async def deliver(self, row: Notification, *, at: datetime) -> None:
        self.delivered.append(row)


class NullStream:
    async def publish(self, user_id: str, event: object) -> object:
        return event

    async def publish_notification(
        self, user_id: str, *, notification_id: str, category: str, payload: Mapping[str, object]
    ) -> None:
        return None


def real_notifier(database: Database) -> Notifier:
    """The production `Notifier`, so the database's own uniqueness is what is exercised."""
    return Notifier(
        database,
        NullStream(),
        WritingMailer(),
        client_origin=CLIENT_ORIGIN,
        unsubscribe=UNSUBSCRIBE,
    )


class RefusingInference:
    """A metered path whose provider is unreachable.

    Used to prove the sweep's failure posture: §17.3 makes silence the default, so a failed
    phrasing call degrades to the product's own default rather than to an error somebody
    has to handle.
    """

    def platform(self, *, on_behalf_of: Any = None) -> Any:
        from contextlib import asynccontextmanager

        from eulen.inference.client import InferenceError

        @asynccontextmanager
        async def opened() -> Any:
            class Work:
                async def complete(self, _request: Any, **_: Any) -> Any:
                    raise InferenceError("unreachable")

            yield Work()

        return opened()


def jobs(database: Database, notifier: Any, metered: Any = None) -> retention_jobs.RetentionJobs:
    return retention_jobs.RetentionJobs(
        database=database,
        cards=ReviewedCards(),
        pages=PagesRead(),
        due=DueCards(),
        notifier=notifier,
        metered=metered or RefusingInference(),  # type: ignore[arg-type]
    )


def context(built: retention_jobs.RetentionJobs) -> dict[str, Any]:
    return {retention_jobs.CONTEXT_RETENTION: built}


async def account(
    session: AsyncSession,
    *,
    tier: Tier = Tier.PLUS,
    timezone: str | None = AMMAN,
    agreed: bool = True,
) -> User:
    user = User(
        email=f"{uuid.uuid4().hex[:8]}@example.edu.jo",
        email_verified_at=datetime.now(UTC),
        timezone=timezone,
    )
    session.add(user)
    await session.flush()
    session.add(
        Subscription(
            user_id=user.id,
            tier=tier,
            billing_interval=BillingInterval.YEAR,
            status=SubscriptionStatus.ACTIVE,
        )
    )
    await session.flush()
    if agreed:
        await consent.accept(session, user.id, language=user.preferred_language)
    return user


async def answered_turn(
    session: AsyncSession,
    user: User,
    *,
    at: datetime,
    status: GenerationStatus = GenerationStatus.COMPLETE,
    content: str = "An answer",
) -> Generation:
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


# ------------------------------------------------------------------ the activity roll ---


async def test_a_completed_turn_rolls_the_students_local_day(
    database: Database, session: AsyncSession
) -> None:
    user = await account(session)
    generation = await answered_turn(session, user, at=datetime.now(UTC))
    await session.commit()

    result = await retention_jobs.record_activity(
        context(jobs(database, RecordingNotifier())), str(generation.id)
    )

    assert result in {"rolled", "milestone"}
    async with database.session() as reread:
        rows = list((await reread.execute(select(DailyActivity))).scalars().all())
    assert [row.local_day for row in rows] == [
        local_day(generation.created_at, resolve_zone(AMMAN))
    ]


async def test_a_generation_that_did_not_complete_rolls_nothing(
    database: Database, session: AsyncSession
) -> None:
    """ "A message sent **and answered**" — the generation is the only row that knows
    whether the second half happened."""
    user = await account(session)
    generation = await answered_turn(
        session, user, at=datetime.now(UTC), status=GenerationStatus.FAILED
    )
    await session.commit()

    result = await retention_jobs.record_activity(
        context(jobs(database, RecordingNotifier())), str(generation.id)
    )

    assert result == "not_qualifying"
    async with database.session() as reread:
        assert (await reread.execute(select(DailyActivity))).scalars().all() == []


@pytest.mark.parametrize(("content", "result"), [("", "not_qualifying"), ("Half of it", "rolled")])
async def test_a_stopped_answer_counts_where_some_of_it_was_shown(
    database: Database, session: AsyncSession, content: str, result: str
) -> None:
    """§32.142: the job keeps the rule the conductor queued it by."""
    user = await account(session)
    generation = await answered_turn(
        session, user, at=datetime.now(UTC), status=GenerationStatus.CANCELLED, content=content
    )
    await session.commit()

    assert result == await retention_jobs.record_activity(
        context(jobs(database, RecordingNotifier())), str(generation.id)
    )


async def test_a_missing_generation_is_reported_rather_than_raised(
    database: Database,
) -> None:
    """§24.3 assumes at-least-once execution, so a job for a row that is gone is ordinary."""
    result = await retention_jobs.record_activity(
        context(jobs(database, RecordingNotifier())), str(uuid.uuid4())
    )

    assert result == "missing"


async def test_a_retried_roll_does_not_inflate_the_turn_count(
    database: Database, session: AsyncSession
) -> None:
    """The roll counts rather than increments, and §17.3's recap reports the figure straight
    back to the student."""
    user = await account(session)
    generation = await answered_turn(session, user, at=datetime.now(UTC))
    await session.commit()
    built = jobs(database, RecordingNotifier())

    await retention_jobs.record_activity(context(built), str(generation.id))
    await retention_jobs.record_activity(context(built), str(generation.id))

    async with database.session() as reread:
        [row] = list((await reread.execute(select(DailyActivity))).scalars().all())
    assert row.turns == 1


async def reviewed(session: AsyncSession, user: User, *, at: datetime, total: int) -> CardSet:
    """A saved review of `total` cards at `at`."""
    card_set = CardSet(
        user_id=user.id,
        title="Waves",
        kind=CardSetKind.FLASHCARDS,
        created_by=CardSetCreator.USER,
    )
    session.add(card_set)
    await session.flush()
    session.add(
        CardSetAttempt(
            user_id=user.id, card_set_id=card_set.id, score=0, total=total, created_at=at
        )
    )
    await session.flush()
    return card_set


async def test_a_card_review_alone_counts_its_day_and_a_repeat_adds_nothing(
    database: Database, session: AsyncSession
) -> None:
    """§32.135: no message that day, every review of it counted together, whatever the score."""
    user = await account(session)
    at = datetime.now(UTC)
    await reviewed(session, user, at=at, total=3)
    await reviewed(session, user, at=at, total=2)
    await session.commit()
    built = context(jobs(database, RecordingNotifier()))

    for _ in range(2):
        result = await retention_jobs.record_card_review(built, str(user.id), at.isoformat())
        assert result == "rolled"

    async with database.session() as reread:
        [row] = (await reread.execute(select(DailyActivity))).scalars().all()
        streak = await current(reread, user.id, at=at, timezone_name=AMMAN)
    assert (row.local_day, row.turns, row.cards_reviewed) == (
        local_day(at, resolve_zone(AMMAN)),
        0,
        5,
    )
    assert (streak.days, streak.active_today) == (1, True)


async def test_messages_and_reviews_on_one_day_are_one_day_and_keep_both_counts(
    database: Database, session: AsyncSession
) -> None:
    user = await account(session)
    at = datetime.now(UTC)
    generation = await answered_turn(session, user, at=at)
    await reviewed(session, user, at=at, total=4)
    await session.commit()
    built = context(jobs(database, RecordingNotifier()))

    await asyncio.gather(
        retention_jobs.record_activity(built, str(generation.id)),
        retention_jobs.record_card_review(built, str(user.id), at.isoformat()),
    )

    async with database.session() as reread:
        [row] = (await reread.execute(select(DailyActivity))).scalars().all()
    assert (row.turns, row.cards_reviewed) == (1, 4)


async def test_a_deleted_sets_reviews_still_count_the_day_they_were_studied(
    database: Database, session: AsyncSession
) -> None:
    user = await account(session)
    at = datetime.now(UTC)
    deleted = await reviewed(session, user, at=at, total=9)
    await reviewed(session, user, at=at, total=1)
    await session.commit()
    built = context(jobs(database, RecordingNotifier()))
    await retention_jobs.record_card_review(built, str(user.id), at.isoformat())
    await session.execute(delete(CardSetAttempt).where(CardSetAttempt.card_set_id == deleted.id))
    await session.commit()

    await retention_jobs.record_card_review(built, str(user.id), at.isoformat())

    async with database.session() as reread:
        [row] = (await reread.execute(select(DailyActivity))).scalars().all()
    assert row.cards_reviewed == 10


async def test_a_review_job_with_nothing_to_count_writes_nothing(
    database: Database, session: AsyncSession
) -> None:
    """Another day's review is not today's, and an account that is gone has no day."""
    user = await account(session)
    now = datetime.now(UTC)
    await reviewed(session, user, at=now - timedelta(days=2), total=3)
    await session.commit()
    built = context(jobs(database, RecordingNotifier()))

    today = await retention_jobs.record_card_review(built, str(user.id), now.isoformat())
    gone = await retention_jobs.record_card_review(built, str(uuid.uuid4()), now.isoformat())

    assert (today, gone) == ("not_qualifying", "missing")
    async with database.session() as reread:
        assert (await reread.execute(select(DailyActivity))).scalars().all() == []


async def test_a_card_review_reaches_a_milestone(database: Database, session: AsyncSession) -> None:
    user = await account(session)
    at = datetime.now(UTC)
    today = local_day(at, resolve_zone(AMMAN))
    for offset in range(1, MILESTONES[0]):
        session.add(
            DailyActivity(user_id=user.id, local_day=today - timedelta(days=offset), turns=1)
        )
    await reviewed(session, user, at=at, total=1)
    await session.commit()
    notifier = RecordingNotifier()

    result = await retention_jobs.record_card_review(
        context(jobs(database, notifier)), str(user.id), at.isoformat()
    )

    assert result == "milestone"
    assert notifier.raised == [
        (user.id, NotificationCategory.STREAK_MILESTONE, {"days": MILESTONES[0]})
    ]


async def read_pages(session: AsyncSession, user: User, *, at: datetime, pages: int) -> None:
    document = CorpusDocument(
        kind=DocumentKind.USER_UPLOAD, title="Lecture 5", language="en", owner_user_id=user.id
    )
    session.add(document)
    await session.flush()
    for page in range(1, pages + 1):
        session.add(PageRead(user_id=user.id, document_id=document.id, page=page, read_at=at))
    await session.flush()


async def test_three_pages_across_two_files_are_a_day_of_study(
    database: Database, session: AsyncSession
) -> None:
    """§32.142. Yesterday's pages are yesterday's, and two pages are not yet a day."""
    user = await account(session)
    at = datetime.now(UTC)
    await read_pages(session, user, at=at - timedelta(days=1), pages=8)
    await read_pages(session, user, at=at, pages=2)
    await session.commit()
    built = context(jobs(database, RecordingNotifier()))

    before = await retention_jobs.record_reading(built, str(user.id), at.isoformat())
    await read_pages(session, user, at=at, pages=1)
    await session.commit()
    after = await retention_jobs.record_reading(built, str(user.id), at.isoformat())

    assert (before, after) == ("not_qualifying", "rolled")
    async with database.session() as reread:
        [row] = (await reread.execute(select(DailyActivity))).scalars().all()
    assert (row.local_day, row.pages_read) == (local_day(at, resolve_zone(AMMAN)), 3)


@pytest.mark.parametrize(
    ("tier", "status"),
    [(Tier.IDLE, SubscriptionStatus.ACTIVE), (Tier.MAX, SubscriptionStatus.PAUSED)],
)
async def test_a_plan_without_a_dashboard_is_told_of_no_milestone_and_still_counts_the_day(
    database: Database, session: AsyncSession, tier: Tier, status: SubscriptionStatus
) -> None:
    """§32.142: such a student can neither open the streak nor find the switch, so nothing is
    raised, on either channel; the day is theirs all the same."""
    user = await account(session, tier=tier)
    await session.execute(
        update(Subscription).where(Subscription.user_id == user.id).values(status=status)
    )
    at = datetime.now(UTC)
    await streak_at_rung(session, user, at, MILESTONES[0])
    generation = await answered_turn(session, user, at=at)
    await session.commit()
    notifier = RecordingNotifier()

    result = await retention_jobs.record_activity(
        context(jobs(database, notifier)), str(generation.id)
    )

    assert (result, notifier.raised) == ("rolled", [])
    async with database.session() as reread:
        streak = await current(reread, user.id, at=at, timezone_name=AMMAN)
    assert streak.days == MILESTONES[0]


async def test_a_milestone_raises_exactly_one_notification(
    database: Database, session: AsyncSession
) -> None:
    """§17.2's ladder, reaching §17.4's `streak_milestone` category and no other."""
    user = await account(session)
    at = datetime.now(UTC)
    today = local_day(at, resolve_zone(AMMAN))
    rung = MILESTONES[0]
    for offset in range(1, rung):
        session.add(
            DailyActivity(
                user_id=user.id,
                local_day=today - timedelta(days=offset),
                turns=1,
                timezone=AMMAN,
            )
        )
    generation = await answered_turn(session, user, at=at)
    await session.commit()
    notifier = RecordingNotifier()

    result = await retention_jobs.record_activity(
        context(jobs(database, notifier)), str(generation.id)
    )

    assert result == "milestone"
    assert [category for _, category, _ in notifier.raised] == [
        NotificationCategory.STREAK_MILESTONE
    ]
    assert notifier.raised[0][2] == {"days": rung}


async def streak_at_rung(session: AsyncSession, user: User, at: datetime, rung: int) -> None:
    """The days before `at` that put the student one turn short of `rung`."""
    today = local_day(at, resolve_zone(AMMAN))
    for offset in range(1, rung):
        session.add(
            DailyActivity(
                user_id=user.id, local_day=today - timedelta(days=offset), turns=1, timezone=AMMAN
            )
        )
    await session.flush()


async def milestones(database: Database, user: User) -> list[Notification]:
    async with database.session() as reread:
        return list(
            (
                await reread.execute(
                    select(Notification)
                    .where(Notification.user_id == user.id)
                    .where(Notification.category == NotificationCategory.STREAK_MILESTONE)
                )
            )
            .scalars()
            .all()
        )


async def test_every_turn_on_the_milestone_day_and_every_retry_notifies_once(
    database: Database, session: AsyncSession
) -> None:
    """The defect this holds: the streak is at its rung for the whole day it reached it, so
    every answered turn that day — and every retry of the job behind each — raised the
    milestone again. The occurrence is the streak's first day and the rung, and the database
    records it once."""
    user = await account(session)
    at = datetime.now(UTC)
    rung = MILESTONES[1]
    await streak_at_rung(session, user, at, rung)
    first = await answered_turn(session, user, at=at)
    second = await answered_turn(session, user, at=at + timedelta(seconds=1))
    await session.commit()
    built = jobs(database, real_notifier(database))

    results = [
        await retention_jobs.record_activity(context(built), str(first.id)),
        await retention_jobs.record_activity(context(built), str(second.id)),
        await retention_jobs.record_activity(context(built), str(first.id)),
    ]

    assert results == ["milestone", "rolled", "rolled"]
    [notified] = await milestones(database, user)
    today = local_day(at, resolve_zone(AMMAN))
    assert notified.payload == {"days": rung}
    assert notified.occurrence == f"{(today - timedelta(days=rung - 1)).isoformat()}:{rung}"


async def test_two_workers_rolling_the_milestone_day_at_once_notify_once(
    database: Database, session: AsyncSession
) -> None:
    """Concurrency rather than sequence: two turns' jobs reaching the rung together."""
    user = await account(session)
    at = datetime.now(UTC)
    rung = MILESTONES[0]
    await streak_at_rung(session, user, at, rung)
    turns = [await answered_turn(session, user, at=at + timedelta(seconds=n)) for n in range(2)]
    await session.commit()
    built = jobs(database, real_notifier(database))

    results = await asyncio.gather(
        *(retention_jobs.record_activity(context(built), str(turn.id)) for turn in turns)
    )

    assert sorted(results) == ["milestone", "rolled"]
    assert len(await milestones(database, user)) == 1


async def test_a_streak_rebuilt_after_a_break_is_told_its_rung_again(
    database: Database, session: AsyncSession
) -> None:
    """Once per streak and rung, not once per account: a run that broke and was rebuilt
    reaching the same rung is a new achievement, and its first day says so."""
    user = await account(session)
    at = datetime.now(UTC)
    rung = MILESTONES[0]
    await streak_at_rung(session, user, at, rung)
    earlier_start = local_day(at, resolve_zone(AMMAN)) - timedelta(days=40)
    session.add(
        Notification(
            user_id=user.id,
            category=NotificationCategory.STREAK_MILESTONE,
            payload={"days": rung},
            occurrence=f"{earlier_start.isoformat()}:{rung}",
        )
    )
    turn = await answered_turn(session, user, at=at)
    await session.commit()

    result = await retention_jobs.record_activity(
        context(jobs(database, real_notifier(database))), str(turn.id)
    )

    assert result == "milestone"
    assert len(await milestones(database, user)) == 2


async def test_a_day_that_is_not_a_rung_notifies_nobody(
    database: Database, session: AsyncSession
) -> None:
    """§17.4's "rare and factual by default"."""
    user = await account(session)
    generation = await answered_turn(session, user, at=datetime.now(UTC))
    await session.commit()
    notifier = RecordingNotifier()

    await retention_jobs.record_activity(context(jobs(database, notifier)), str(generation.id))

    assert notifier.raised == []


# ------------------------------------------------------------- the weekly sweep ---


async def studied(session: AsyncSession, user: User, week_start: date, *, days: int) -> None:
    for offset in range(days):
        session.add(
            DailyActivity(
                user_id=user.id,
                local_day=week_start + timedelta(days=offset),
                turns=2,
                timezone=AMMAN,
            )
        )
    await session.flush()


async def test_only_students_who_studied_in_the_window_are_selected(session: AsyncSession) -> None:
    """§17.3's "no recap generates for a week with nothing genuinely worth reporting",
    implemented where it costs nothing rather than after a model call has been spent."""
    active = await account(session)
    quiet = await account(session)
    week_start, week_end = recaps.week_bounds(date(2026, 9, 7))
    await studied(session, active, week_start, days=3)
    await session.flush()

    eligible = await retention_jobs.eligible_for_recap(
        session, week_start=week_start, week_end=week_end, limit=100
    )

    assert active.id in eligible.candidates
    assert quiet.id not in eligible.candidates
    assert eligible.next_after is None


async def test_a_student_whose_week_is_already_written_is_not_selected_again(
    session: AsyncSession,
) -> None:
    """What makes the sweep re-runnable, and what stops a later pass from regenerating what
    an earlier one served."""
    user = await account(session)
    week_start, week_end = recaps.week_bounds(date(2026, 9, 7))
    await studied(session, user, week_start, days=3)
    session.add(
        Recap(
            user_id=user.id,
            week_start=week_start,
            facts={"days_studied": 3},
            summary="Three days.",
        )
    )
    await session.flush()

    eligible = await retention_jobs.eligible_for_recap(
        session, week_start=week_start, week_end=week_end, limit=100
    )

    assert user.id not in eligible.candidates


async def test_a_page_is_cut_from_the_population_so_the_next_one_starts_past_it(
    session: AsyncSession,
) -> None:
    """A served student still occupies their place in the page, so the cursor moves past
    them: cut from the students still waiting, a page of students the generator declines
    would be the first page for ever."""
    week_start, week_end = recaps.week_bounds(date(2026, 9, 7))
    students = sorted([await account(session) for _ in range(3)], key=lambda user: user.id)
    for user in students:
        await studied(session, user, week_start, days=1)
    session.add(Recap(user_id=students[0].id, week_start=week_start, facts={}, summary="Served."))
    await session.flush()

    first = await retention_jobs.eligible_for_recap(
        session, week_start=week_start, week_end=week_end, limit=2
    )
    rest = await retention_jobs.eligible_for_recap(
        session, week_start=week_start, week_end=week_end, limit=2, after=first.next_after
    )

    assert first.candidates == (students[1].id,)
    assert first.next_after == students[1].id
    assert rest.candidates == (students[2].id,)
    assert rest.next_after is None


async def test_a_deleted_account_is_not_part_of_the_population(session: AsyncSession) -> None:
    user = await account(session)
    user.deleted_at = datetime.now(UTC)
    week_start, week_end = recaps.week_bounds(date(2026, 9, 7))
    await studied(session, user, week_start, days=2)

    eligible = await retention_jobs.eligible_for_recap(
        session, week_start=week_start, week_end=week_end, limit=10
    )

    assert eligible.candidates == ()


async def test_the_sweep_schedules_its_successor_and_generates_nothing_for_a_quiet_week(
    database: Database, session: AsyncSession
) -> None:
    """A quiet week costs its schedules and nothing else — no recap row and no notification.
    The schedules are next Monday's run and this week's next pass, both laid down before any
    work."""
    await account(session)
    await session.commit()
    notifier = RecordingNotifier()

    result = await retention_jobs.generate_weekly_recaps(context(jobs(database, notifier)))

    assert result == "0"
    assert notifier.raised == []
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    assert await sweep_references(database) == {
        retention_jobs.GENERATE_WEEKLY_RECAPS,
        page_reference(week_start, 2),
    }
    async with database.session() as reread:
        assert (await reread.execute(select(Recap))).scalars().all() == []


async def test_a_failed_phrasing_call_produces_no_recap_and_no_notification(
    database: Database, session: AsyncSession
) -> None:
    """§17.3 makes silence the default, so a provider failure degrades to exactly the
    product's own default rather than to an error somebody has to handle."""
    user = await account(session)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=4)
    await session.commit()
    notifier = RecordingNotifier()

    result = await retention_jobs.generate_weekly_recaps(context(jobs(database, notifier)))

    assert result == "0"
    assert notifier.raised == []
    async with database.session() as reread:
        assert (await reread.execute(select(Recap))).scalars().all() == []


async def test_an_idle_student_gets_no_recap_even_after_studying(
    database: Database, session: AsyncSession
) -> None:
    """§10.2's matrix puts the weekly recap on Plus, Pro and Max.

    The tier is re-derived through `entitlements_for` at generation time rather than
    filtered on `subscriptions.tier`, because a paused subscriber's row still says its plan
    and only the resolver knows that means Idle today (§32.58).
    """
    user = await account(session, tier=Tier.IDLE)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=5)
    await session.commit()
    notifier = RecordingNotifier()

    await retention_jobs.generate_weekly_recaps(context(jobs(database, notifier)))

    assert notifier.raised == []
    async with database.session() as reread:
        assert (await reread.execute(select(Recap))).scalars().all() == []


async def test_the_dispatcher_seeds_the_weekly_row_at_the_coming_monday(
    database: Database,
) -> None:
    """Due at the next Monday rather than immediately: a fresh deployment has no week of
    history to summarise, so running the sweep at boot would walk an empty query."""
    now = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)

    await retention_jobs.ensure_retention_schedules(database, now)
    await retention_jobs.ensure_retention_schedules(database, now)

    async with database.session() as session:
        rows = list(
            (
                await session.execute(
                    select(DueWork).where(DueWork.kind == retention_jobs.GENERATE_WEEKLY_RECAPS)
                )
            )
            .scalars()
            .all()
        )

    assert len(rows) == 1
    assert rows[0].next_run_at == datetime(2026, 9, 14, tzinfo=UTC)


# ----------------------------------------------------------------- study reminders ---


@pytest.mark.parametrize(
    ("chosen", "now", "day"),
    [
        # Amman is three hours ahead of UTC all year.
        (time(18, 0), datetime(2026, 9, 7, 15, 0, 1, tzinfo=UTC), date(2026, 9, 7)),
        (time(18, 0), datetime(2026, 9, 7, 15, 14, tzinfo=UTC), date(2026, 9, 7)),
        (time(18, 0), datetime(2026, 9, 7, 14, 59, tzinfo=UTC), None),
        (time(18, 0), datetime(2026, 9, 7, 15, 16, tzinfo=UTC), None),
        # Just past midnight, a time late in the evening is still the evening's.
        (time(23, 55), datetime(2026, 9, 7, 21, 4, tzinfo=UTC), date(2026, 9, 7)),
        (time(0, 0), datetime(2026, 9, 7, 21, 4, tzinfo=UTC), date(2026, 9, 8)),
    ],
)
async def test_a_reminder_is_due_at_the_chosen_time_on_the_students_own_clock(
    session: AsyncSession, chosen: time, now: datetime, day: date | None
) -> None:
    user = await account(session, tier=Tier.IDLE)
    user.study_reminder_time = chosen
    # Nobody who chose no time is ever in the answer.
    await account(session)
    await session.flush()

    due = await retention_jobs.reminders_due(session, now)

    assert [(entry.user_id, entry.day) for entry in due] == (
        [] if day is None else [(user.id, day)]
    )


async def test_nobody_is_reminded_on_a_day_they_studied_or_after_leaving(
    session: AsyncSession,
) -> None:
    now = datetime(2026, 9, 7, 15, 1, tzinfo=UTC)
    studied_today, studied_yesterday, gone = [await account(session) for _ in range(3)]
    for user in (studied_today, studied_yesterday, gone):
        user.study_reminder_time = time(18, 0)
    gone.deleted_at = now
    session.add(DailyActivity(user_id=studied_today.id, local_day=date(2026, 9, 7), turns=1))
    session.add(DailyActivity(user_id=studied_yesterday.id, local_day=date(2026, 9, 6), turns=1))
    await session.flush()

    due = await retention_jobs.reminders_due(session, now)

    assert [entry.user_id for entry in due] == [studied_yesterday.id]


async def test_nobody_who_has_not_accepted_the_texts_in_force_is_reminded(
    session: AsyncSession,
) -> None:
    """§5.7. Accepting them is all it takes for the next reminder to come."""
    now = datetime(2026, 9, 7, 15, 1, tzinfo=UTC)
    user = await account(session, agreed=False)
    user.study_reminder_time = time(18, 0)
    await session.flush()

    assert await retention_jobs.reminders_due(session, now) == ()

    await consent.accept(session, user.id, language=user.preferred_language)
    assert [entry.user_id for entry in await retention_jobs.reminders_due(session, now)] == [
        user.id
    ]


@pytest.mark.parametrize("field", ["suspended_at", "closed_at"])
async def test_nobody_shut_out_is_reminded(session: AsyncSession, field: str) -> None:
    now = datetime(2026, 9, 7, 15, 1, tzinfo=UTC)
    user = await account(session)
    user.study_reminder_time = time(18, 0)
    setattr(user, field, now)
    await session.flush()

    assert await retention_jobs.reminders_due(session, now) == ()


async def test_a_reminder_goes_out_once_a_day_and_the_sweep_schedules_the_next(
    database: Database, session: AsyncSession
) -> None:
    """Two sweeps meet the same time, as overlapping ones do; the database keeps one."""
    user = await account(session, tier=Tier.IDLE)
    now = datetime.now(UTC)
    user.study_reminder_time = now.astimezone(resolve_zone(AMMAN)).time().replace(microsecond=0)
    await session.commit()
    built = context(jobs(database, real_notifier(database)))

    results = [await retention_jobs.send_study_reminders(built) for _ in range(2)]

    assert results == ["1", "0"]
    async with database.session() as reread:
        [row] = (await reread.execute(select(Notification))).scalars().all()
        [work] = (await reread.execute(select(DueWork))).scalars().all()
    assert (row.category, row.payload) == (NotificationCategory.STUDY_REMINDER, {"cards_due": 0})
    assert work.kind == retention_jobs.SEND_STUDY_REMINDERS
    assert now < work.next_run_at <= datetime.now(UTC) + retention_jobs.REMINDER_INTERVAL


def test_the_reminder_sweep_keeps_to_five_minute_marks() -> None:
    at = datetime(2026, 9, 7, 17, 55, tzinfo=UTC)

    assert retention_jobs._next_reminders(at) == datetime(2026, 9, 7, 18, 0, tzinfo=UTC)
    assert retention_jobs._next_reminders(at + timedelta(minutes=4, seconds=59)) == datetime(
        2026, 9, 7, 18, 0, tzinfo=UTC
    )


def test_the_cadence_does_not_drift_with_a_late_run() -> None:
    """§17.3 makes the recap "a fixed weekly cadence, not a rolling per-user timer".

    A schedule that computed "seven days from whenever this ran" would become exactly that
    after one delayed sweep.
    """
    monday = datetime(2026, 9, 7, 0, 0, tzinfo=UTC)
    late = datetime(2026, 9, 9, 17, 30, tzinfo=UTC)

    assert retention_jobs._next_monday(monday) == datetime(2026, 9, 14, tzinfo=UTC)
    assert retention_jobs._next_monday(late) == datetime(2026, 9, 14, tzinfo=UTC)


class PhrasingInference:
    """A metered platform path that answers with one phrased paragraph.

    Stands in for `MeteredInference.platform` (§18.9 Group A), whose own contract —
    admitted at the Standard class, recorded against no student, moving no bucket — is
    held by `tests/eulen/inference/test_metered.py`. What this exercises is the sweep
    around it.
    """

    def __init__(
        self, summary: str = "You studied four days this week.", *, finish_reason: str = "stop"
    ) -> None:
        self.summary = summary
        self.finish_reason = finish_reason
        self.requests: list[Any] = []
        self.on_behalf_of: list[Any] = []
        # The recap's request reads the served model's levels from the metered client.
        self.client = SimpleNamespace(levels=reasoning_levels(load_settings(Environment.TEST)))

    def saturated_for(self, _call: int) -> bool:
        """Whether call number `_call` waits for admission for ever. Never, here."""
        return False

    def platform(self, *, on_behalf_of: Any = None) -> Any:
        from contextlib import asynccontextmanager

        recorder = self
        self.on_behalf_of.append(on_behalf_of)

        @asynccontextmanager
        async def opened() -> Any:
            class Work:
                async def complete(
                    self, request: Any, *, admit_by: float | None = None
                ) -> Completion:
                    if recorder.saturated_for(len(recorder.requests) + 1):
                        # Waiting for capacity that never frees, until the caller's deadline —
                        # what `PlatformWork.complete` does with `admit_by`.
                        try:
                            async with asyncio.timeout_at(admit_by):
                                await asyncio.Event().wait()
                        except TimeoutError as error:
                            raise AdmissionDeadlineError from error
                    recorder.requests.append(request)
                    return Completion(
                        message=WireMessage.assistant(recorder.summary),
                        usage=Usage(input_tokens=0, cached_input_tokens=0, output_tokens=0),
                        finish_reason=recorder.finish_reason,
                        provider_request_id=None,
                    )

            yield Work()

        return opened()


async def test_no_recap_is_phrased_before_consent(
    database: Database, session: AsyncSession
) -> None:
    """§5.7: what their week held is read for nobody who has not accepted the texts in force."""
    user = await account(session, agreed=False)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=4)
    await session.commit()
    phrasing = PhrasingInference()

    result = await retention_jobs.generate_weekly_recaps(
        context(jobs(database, RecordingNotifier(), phrasing))
    )

    assert (result, phrasing.requests) == ("0", [])


@pytest.mark.parametrize("field", ["suspended_at", "closed_at"])
async def test_no_recap_is_phrased_for_an_account_shut_out(
    database: Database, session: AsyncSession, field: str
) -> None:
    """§5.8: it could not be read, and is not paid for."""
    user = await account(session)
    setattr(user, field, datetime.now(UTC))
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=4)
    await session.commit()
    phrasing = PhrasingInference()

    result = await retention_jobs.generate_weekly_recaps(
        context(jobs(database, RecordingNotifier(), phrasing))
    )

    assert (result, phrasing.requests) == ("0", [])


async def test_a_week_with_something_in_it_produces_one_recap_and_one_notification(
    database: Database, session: AsyncSession
) -> None:
    """§17.3's whole path: measured facts, one phrasing call, a stored row, one notice.

    The facts are stored beside the summary precisely so "everything in it actually
    happened" is checkable afterwards — asserted here on the row rather than on the
    generator's return value.
    """
    user = await account(session)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=4)
    await session.commit()
    notifier = RecordingNotifier()
    phrasing = PhrasingInference()

    result = await retention_jobs.generate_weekly_recaps(
        context(jobs(database, notifier, phrasing))
    )

    assert result == "1"
    async with database.session() as reread:
        [stored] = list((await reread.execute(select(Recap))).scalars().all())
    assert stored.week_start == week_start
    assert stored.summary == "You studied four days this week."
    assert stored.facts["days_studied"] == 4
    assert stored.facts["turns"] == 8

    [(notified, category, payload)] = notifier.raised
    assert notified == user.id
    assert category is NotificationCategory.WEEKLY_RECAP
    assert payload["week_start"] == week_start.isoformat()
    # The model saw the measured facts and a no-invention instruction, and nothing else.
    [message] = phrasing.requests[0].messages
    assert "Days studied: 4 of 7" in message.content
    assert stored.language is Language.EN
    # Phrased from this student's week, so made on their behalf (`InferenceRequest.end_user`).
    assert phrasing.on_behalf_of == [user.id]


async def test_a_recap_records_the_language_it_was_phrased_in(
    database: Database, session: AsyncSession
) -> None:
    """The summary is phrased in the account's language when the job runs, and the row says
    which: a student who later switches language still has each recap marked as what it is."""
    user = await account(session)
    user.preferred_language = Language.AR
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=3)
    await session.commit()
    phrasing = PhrasingInference(summary="درست ثلاثة أيام هذا الأسبوع.")

    result = await retention_jobs.generate_weekly_recaps(
        context(jobs(database, RecordingNotifier(), phrasing))
    )

    assert result == "1"
    [message] = phrasing.requests[0].messages
    assert message.content.startswith(recaps.INSTRUCTION_AR)
    async with database.session() as reread:
        [stored] = list((await reread.execute(select(Recap))).scalars().all())
    assert stored.language is Language.AR


async def test_a_second_sweep_over_the_same_week_produces_nothing(
    database: Database, session: AsyncSession
) -> None:
    """§24.3's at-least-once execution: neither a second recap nor a second notification."""
    user = await account(session)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=4)
    await session.commit()
    notifier = RecordingNotifier()
    built = jobs(database, notifier, PhrasingInference())

    await retention_jobs.generate_weekly_recaps(context(built))
    second = await retention_jobs.generate_weekly_recaps(context(built))

    assert second == "0"
    assert len(notifier.raised) == 1
    async with database.session() as reread:
        assert len(list((await reread.execute(select(Recap))).scalars().all())) == 1


async def test_an_unusable_phrasing_stores_no_recap(
    database: Database, session: AsyncSession
) -> None:
    """A blank summary would be the hollow "quiet week" §17.3 forbids, arriving through a
    provider that answered with nothing."""
    user = await account(session)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=2)
    await session.commit()
    notifier = RecordingNotifier()

    result = await retention_jobs.generate_weekly_recaps(
        context(jobs(database, notifier, PhrasingInference(summary="   ")))
    )

    assert result == "0"
    assert notifier.raised == []


async def test_a_phrasing_cut_off_at_its_output_bound_stores_no_recap(
    database: Database, session: AsyncSession
) -> None:
    """A recap that stops mid-sentence is not one the student should open: nobody has read it
    yet, so silence — §17.3's default — is the honest outcome."""
    user = await account(session)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=2)
    await session.commit()
    notifier = RecordingNotifier()

    result = await retention_jobs.generate_weekly_recaps(
        context(
            jobs(
                database,
                notifier,
                PhrasingInference(summary="You studied two days and then", finish_reason="length"),
            )
        )
    )

    assert result == "0"
    assert notifier.raised == []
    async with database.session() as reread:
        assert (await reread.execute(select(Recap))).scalars().all() == []


async def test_a_deleted_account_is_skipped_by_the_sweep(
    database: Database, session: AsyncSession
) -> None:
    """§4.6 hides the account from Eulen's future responses, and a recap is one."""
    user = await account(session)
    user.deleted_at = datetime.now(UTC)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=3)
    await session.commit()

    result = await retention_jobs.generate_weekly_recaps(
        context(jobs(database, RecordingNotifier(), PhrasingInference()))
    )

    assert result == "0"


async def test_a_full_batch_schedules_an_immediate_successor(
    database: Database, session: AsyncSession, monkeypatch: Any
) -> None:
    """The sweep walks the eligible population in bounded pieces rather than holding one
    job open across thousands of model calls and a 900-second timeout."""
    monkeypatch.setattr(retention_jobs, "RECAP_BATCH", 1)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    for _ in range(2):
        user = await account(session)
        await studied(session, user, week_start, days=2)
    await session.commit()

    await retention_jobs.generate_weekly_recaps(
        context(jobs(database, RecordingNotifier(), PhrasingInference()))
    )

    async with database.session() as reread:
        rows = list(
            (
                await reread.execute(
                    select(DueWork).where(DueWork.kind == retention_jobs.GENERATE_WEEKLY_RECAPS)
                )
            )
            .scalars()
            .all()
        )

    # The recurring row, the next pass, and this pass's next page — whose cursor is the
    # last student of this page.
    first = min(row.user_id for row in await subscriptions(database))
    assert {row.reference for row in rows} == {
        retention_jobs.GENERATE_WEEKLY_RECAPS,
        page_reference(week_start, 2),
        page_reference(week_start, 1, first),
    }


async def test_a_missing_user_row_is_skipped_rather_than_raised(
    database: Database, session: AsyncSession
) -> None:
    """A student selected by the eligibility query and gone by generation time is ordinary
    under §24.3's at-least-once execution."""
    user = await account(session)
    week_start, week_end = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=2)
    await session.commit()

    assert (
        await retention_jobs._generate_one(
            jobs(database, RecordingNotifier(), PhrasingInference()),
            uuid.uuid4(),
            week_start=week_start,
            week_end=week_end,
            now=datetime.now(UTC),
            deadline=asyncio.get_running_loop().time() + 60,
        )
        is False
    )


async def subscriptions(database: Database) -> list[Subscription]:
    async with database.session() as reread:
        return list((await reread.execute(select(Subscription))).scalars().all())


def page_reference(week_start: date, attempt: int, after: uuid.UUID | None = None) -> str:
    return f"{retention_jobs.GENERATE_WEEKLY_RECAPS}:{week_start.isoformat()}:{attempt}:" + (
        "" if after is None else str(after)
    )


async def sweep_references(database: Database) -> set[str | None]:
    async with database.session() as reread:
        rows = (
            await reread.execute(
                select(DueWork.reference).where(
                    DueWork.kind == retention_jobs.GENERATE_WEEKLY_RECAPS
                )
            )
        ).scalars()
        return set(rows.all())


async def recapped(database: Database) -> set[uuid.UUID]:
    async with database.session() as reread:
        return set((await reread.execute(select(Recap.user_id))).scalars().all())


async def test_students_the_sweep_declines_never_keep_it_from_the_rest(
    database: Database, session: AsyncSession, monkeypatch: Any
) -> None:
    """The defect this holds: a page was the first `RECAP_BATCH` students still without a
    recap, so a student the generator declines — an Idle tier — or fails for was in every
    page, and a page full of them was the whole sweep for ever. The successor now starts
    past this page, and its cursor travels in its reference."""
    monkeypatch.setattr(retention_jobs, "RECAP_BATCH", 1)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    idle, plus = await account(session, tier=Tier.IDLE), await account(session)
    for user in (idle, plus):
        await studied(session, user, week_start, days=2)
    await session.commit()
    first, second = sorted((idle, plus), key=lambda user: user.id)
    # Whichever sorts first, the declined student is put there by giving it the Idle tier.
    async with database.session() as writer:
        for user, tier in ((first, Tier.IDLE), (second, Tier.PLUS)):
            stored = (
                await writer.execute(select(Subscription).where(Subscription.user_id == user.id))
            ).scalar_one()
            stored.tier = tier
    built = jobs(database, RecordingNotifier(), PhrasingInference())

    assert await retention_jobs.generate_weekly_recaps(context(built)) == "0"
    successor = page_reference(week_start, 1, first.id)
    assert successor in await sweep_references(database)
    assert (
        await retention_jobs.generate_weekly_recaps(
            context(built), str(uuid.uuid4()), _due_work_reference=successor
        )
        == "1"
    )

    assert await recapped(database) == {second.id}


async def test_a_failed_phrasing_is_tried_again_by_the_next_pass(
    database: Database, session: AsyncSession
) -> None:
    """A later pass is the sweep's retry: it finds the student the provider failed for,
    while a served one is dropped before any model call."""
    user = await account(session)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=3)
    await session.commit()
    notifier = RecordingNotifier()

    assert await retention_jobs.generate_weekly_recaps(context(jobs(database, notifier))) == "0"
    retry = page_reference(week_start, 2)
    async with database.session() as reread:
        [scheduled] = (
            (await reread.execute(select(DueWork).where(DueWork.reference == retry)))
            .scalars()
            .all()
        )
    assert scheduled.next_run_at > datetime.now(UTC) + retention_jobs.RETRY_PASS_DELAY - timedelta(
        minutes=1
    )

    phrasing = PhrasingInference()
    assert (
        await retention_jobs.generate_weekly_recaps(
            context(jobs(database, notifier, phrasing)),
            str(uuid.uuid4()),
            _due_work_reference=retry,
        )
        == "1"
    )
    assert await recapped(database) == {user.id}
    assert page_reference(week_start, 3) in await sweep_references(database)

    # A further pass over a served week makes no model call at all.
    assert (
        await retention_jobs.generate_weekly_recaps(
            context(jobs(database, notifier, phrasing)),
            str(uuid.uuid4()),
            _due_work_reference=page_reference(week_start, 3),
        )
        == "0"
    )
    assert len(phrasing.requests) == 1


async def test_the_last_pass_schedules_no_further_one(
    database: Database, session: AsyncSession
) -> None:
    """Bounded: a recap that fails on every pass costs that student their week, §17.3's own
    default, rather than a model call on every pass for the rest of the week."""
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await account(session)
    await session.commit()

    await retention_jobs.generate_weekly_recaps(
        context(jobs(database, RecordingNotifier())),
        str(uuid.uuid4()),
        _due_work_reference=page_reference(week_start, retention_jobs.RECAP_PASSES),
    )

    assert await sweep_references(database) == {retention_jobs.GENERATE_WEEKLY_RECAPS}


async def test_a_page_reports_the_week_its_reference_names_not_the_clocks(
    database: Database, session: AsyncSession
) -> None:
    """A page that runs late — after the week has turned — still describes the week its
    pass began on."""
    user = await account(session)
    this_week, _ = recaps.week_bounds(datetime.now(UTC).date())
    earlier = this_week - timedelta(days=7)
    await studied(session, user, earlier, days=2)
    await session.commit()

    result = await retention_jobs.generate_weekly_recaps(
        context(jobs(database, RecordingNotifier(), PhrasingInference())),
        str(uuid.uuid4()),
        _due_work_reference=page_reference(earlier, 2),
    )

    assert result == "1"
    async with database.session() as reread:
        [stored] = (await reread.execute(select(Recap))).scalars().all()
    assert stored.week_start == earlier


async def test_one_students_failure_costs_only_that_students_recap(
    database: Database, session: AsyncSession, monkeypatch: Any
) -> None:
    """An error for one student is logged and the page goes on; the next pass tries that
    student again. Before, it failed the page, and every retry of it, for all of them."""
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    broken, fine = await account(session), await account(session)
    for user in (broken, fine):
        await studied(session, user, week_start, days=2)
    await session.commit()
    collect = recaps.collect

    async def failing_for_one(session: AsyncSession, user_id: uuid.UUID, **kwargs: Any) -> Any:
        if user_id == broken.id:
            raise RuntimeError("this student's facts could not be read")
        return await collect(session, user_id, **kwargs)

    monkeypatch.setattr(recaps, "collect", failing_for_one)

    result = await retention_jobs.generate_weekly_recaps(
        context(jobs(database, RecordingNotifier(), PhrasingInference()))
    )

    assert result == "1"
    assert await recapped(database) == {fine.id}
    assert page_reference(week_start, 2) in await sweep_references(database)


async def test_a_recap_is_never_stored_without_its_notification(
    database: Database, session: AsyncSession
) -> None:
    """The recap and its notification are one transaction (§32.56). Committed apart, a
    worker lost between them left a recap nobody was told about, which every later pass
    then skipped as served."""
    user = await account(session)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=2)
    await session.commit()

    class FailingNotifier(RecordingNotifier):
        async def record_for(self, *args: Any, **kwargs: Any) -> Notification | None:
            raise ConnectionError("the database went away mid-transaction")

    result = await retention_jobs.generate_weekly_recaps(
        context(jobs(database, FailingNotifier(), PhrasingInference()))
    )

    assert result == "0"
    assert await recapped(database) == set()


async def test_the_recap_notification_is_recorded_with_the_recap_and_delivered_after(
    database: Database, session: AsyncSession
) -> None:
    user = await account(session)
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    await studied(session, user, week_start, days=2)
    await session.commit()
    notifier = RecordingNotifier()

    await retention_jobs.generate_weekly_recaps(
        context(jobs(database, notifier, PhrasingInference()))
    )

    [delivered] = notifier.delivered
    assert delivered.category is NotificationCategory.WEEKLY_RECAP


async def test_two_sweeps_storing_one_students_week_at_once_store_one_recap(
    database: Database, session: AsyncSession
) -> None:
    """Passes can overlap; the second writer waits on the first's uncommitted recap and then
    finds it, rather than failing on the unique pair."""
    user = await account(session)
    week_start, week_end = recaps.week_bounds(date(2026, 9, 7))
    await session.commit()
    facts = recaps.Facts(
        week_start=week_start,
        week_end=week_end,
        days_studied=1,
        turns=1,
        streak_days=1,
        topics=(),
        task_results=(),
        milestones=(),
    )

    async def store() -> Recap | None:
        async with database.session() as writer:
            return await recaps.store(
                writer, user.id, facts=facts, summary="Second.", language=Language.EN
            )

    async with database.session() as first:
        held = await recaps.store(
            first, user.id, facts=facts, summary="First.", language=Language.EN
        )
        second = asyncio.create_task(store())
        await until_waiting_on_a_lock(database)

    assert held is not None
    assert await second is None
    async with database.session() as reread:
        [stored] = (await reread.execute(select(Recap))).scalars().all()
    assert stored.summary == "First."


def test_a_page_reference_reads_back_as_the_page_it_names() -> None:
    after = uuid.uuid4()
    page = retention_jobs._SweepPage(week_start=date(2026, 10, 12), attempt=2, after=after)

    assert retention_jobs._sweep_page(page.reference(), datetime.now(UTC)) == page


@pytest.mark.parametrize(
    "reference",
    [
        None,
        retention_jobs.GENERATE_WEEKLY_RECAPS,
        # The follow-up reference written before pages carried a cursor.
        f"{retention_jobs.GENERATE_WEEKLY_RECAPS}:2026-10-12",
        f"{retention_jobs.GENERATE_WEEKLY_RECAPS}:not-a-date:1:",
        f"{retention_jobs.GENERATE_WEEKLY_RECAPS}:2026-10-12:x:",
        f"{retention_jobs.GENERATE_WEEKLY_RECAPS}:2026-10-12:1:not-a-uuid",
    ],
)
def test_an_unreadable_reference_starts_this_weeks_sweep(reference: str | None) -> None:
    """Every page is idempotent, so starting over costs a repeated look, never a second
    recap — and guessing at a cursor could skip students."""
    now = datetime(2026, 10, 19, 0, 5, tzinfo=UTC)

    page = retention_jobs._sweep_page(reference, now)

    assert page == retention_jobs._SweepPage(
        week_start=recaps.week_bounds(now.date())[0], attempt=1, after=None
    )


# ------------------------------------------------------------ a page bounded in time ---


class StallingInference(PhrasingInference):
    """Answers like `PhrasingInference`, except that call number `stall_on` is never admitted —
    a phrasing call queued behind a saturated provider, which admission waits on without a
    deadline of its own (§20.1) and which only the caller's `admit_by` ends."""

    def __init__(self, *, stall_on: int) -> None:
        super().__init__()
        self.stall_on = stall_on

    def saturated_for(self, call: int) -> bool:
        return call == self.stall_on


class TimingOutOnce(PhrasingInference):
    """Answers like `PhrasingInference`, except that the first call raises the client's own
    `TimeoutError` — a read timeout inside the provider call, not the page's budget."""

    def __init__(self) -> None:
        super().__init__()
        self.timed_out = False

    def platform(self, *, on_behalf_of: Any = None) -> Any:
        from contextlib import asynccontextmanager

        recorder = self
        answering = super().platform

        @asynccontextmanager
        async def opened() -> Any:
            if not recorder.timed_out:
                recorder.timed_out = True
                raise TimeoutError("the client's own read timeout")
            async with answering() as work:
                yield work

        return opened()


def budgeted(database: Database, metered: Any, budget: timedelta) -> retention_jobs.RetentionJobs:
    return retention_jobs.RetentionJobs(
        database=database,
        cards=ReviewedCards(),
        pages=PagesRead(),
        due=DueCards(),
        notifier=RecordingNotifier(),  # type: ignore[arg-type]
        metered=metered,
        page_budget=budget,
    )


async def three_students(database: Database, session: AsyncSession) -> tuple[date, list[User]]:
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    students = [await account(session) for _ in range(3)]
    for user in students:
        await studied(session, user, week_start, days=2)
    await session.commit()
    return week_start, sorted(students, key=lambda user: user.id)


def remainder_reference(week_start: date, after: uuid.UUID | None, until: uuid.UUID) -> str:
    return f"{page_reference(week_start, 1, after)}:{until}"


async def test_a_page_out_of_time_hands_its_unfinished_students_on(
    database: Database, session: AsyncSession
) -> None:
    """The defect this holds: a page waiting on a saturated provider ran into its job's timeout
    and failed as a whole, and the students it had not reached waited for the next pass — or,
    on the last, lost their week. The page now stops at its budget, stops waiting for the
    call not yet admitted — never sent, so never billed — and schedules exactly the students
    it did not finish."""
    week_start, (first, second, third) = await three_students(database, session)

    # Long enough that the first student is always served on a slow runner; the second waits
    # out the rest of it.
    result = await retention_jobs.generate_weekly_recaps(
        context(budgeted(database, StallingInference(stall_on=2), timedelta(seconds=3)))
    )

    assert result == "1"
    assert await recapped(database) == {first.id}
    remainder = remainder_reference(week_start, first.id, third.id)
    assert remainder in await sweep_references(database)

    phrasing = PhrasingInference()
    assert (
        await retention_jobs.generate_weekly_recaps(
            context(jobs(database, RecordingNotifier(), phrasing)),
            str(uuid.uuid4()),
            _due_work_reference=remainder,
        )
        == "2"
    )
    assert await recapped(database) == {first.id, second.id, third.id}
    assert len(phrasing.requests) == 2, "nothing finished is redone"


async def test_a_page_with_no_time_left_hands_everybody_on_and_spends_nothing(
    database: Database, session: AsyncSession
) -> None:
    """A remainder whose budget is gone before its first student — a provider saturated for
    the whole of it — hands the same students on again rather than dropping them, and
    schedules no retry pass of its own: only a page cut from the population starts one."""
    week_start, (_first, _second, third) = await three_students(database, session)
    phrasing = PhrasingInference()
    remainder = remainder_reference(week_start, None, third.id)

    result = await retention_jobs.generate_weekly_recaps(
        context(budgeted(database, phrasing, timedelta(0))),
        str(uuid.uuid4()),
        _due_work_reference=remainder,
    )

    assert result == "0"
    assert phrasing.requests == []
    assert await sweep_references(database) == {retention_jobs.GENERATE_WEEKLY_RECAPS, remainder}


async def test_a_timeout_inside_the_provider_client_is_one_students_failure(
    database: Database, session: AsyncSession
) -> None:
    """Only the page's own budget hands students on. A timeout raised by the call itself is
    that student's failure — the next pass tries them — and the page goes on to the rest."""
    week_start, (_first, second, third) = await three_students(database, session)

    result = await retention_jobs.generate_weekly_recaps(
        context(budgeted(database, TimingOutOnce(), timedelta(minutes=5)))
    )

    assert result == "2"
    assert await recapped(database) == {second.id, third.id}
    assert await sweep_references(database) == {
        retention_jobs.GENERATE_WEEKLY_RECAPS,
        page_reference(week_start, 2),
    }, "no remainder: the page finished"


async def test_a_page_hands_nothing_on_past_the_weeks_horizon(database: Database) -> None:
    """The chain of remainders ends: once the next week's sweep has run its own passes, this
    week's students are logged as unserved instead of being chased for ever."""
    week_start = date(2026, 8, 31)
    page = retention_jobs._SweepPage(week_start=week_start, attempt=1, after=None)
    began = datetime.combine(week_start, datetime.min.time(), tzinfo=UTC)
    built = jobs(database, RecordingNotifier())

    assert not await retention_jobs._hand_on(
        built, page, None, uuid.uuid4(), now=began + retention_jobs.RECAP_HORIZON
    )
    assert await sweep_references(database) == set()
    assert await retention_jobs._hand_on(
        built, page, None, uuid.uuid4(), now=began + timedelta(days=1)
    )
    assert len(await sweep_references(database)) == 1


async def test_a_remainder_page_covers_exactly_the_students_it_names(
    session: AsyncSession,
) -> None:
    week_start, _ = recaps.week_bounds(datetime.now(UTC).date())
    students = sorted([await account(session) for _ in range(4)], key=lambda user: user.id)
    for user in students:
        await studied(session, user, week_start, days=1)

    found = await retention_jobs.eligible_for_recap(
        session,
        week_start=week_start,
        week_end=week_start + timedelta(days=6),
        limit=10,
        after=students[0].id,
        until=students[2].id,
    )

    assert found.candidates == (students[1].id, students[2].id)
    assert found.next_after is None


def test_a_remainder_reference_reads_back_as_the_page_it_names() -> None:
    page = retention_jobs._SweepPage(
        week_start=date(2026, 10, 12), attempt=2, after=None, until=uuid.uuid4()
    )

    assert retention_jobs._sweep_page(page.reference(), datetime.now(UTC)) == page


def test_a_page_budget_always_leaves_room_inside_the_job_ceiling() -> None:
    assert retention_jobs.page_budget(timedelta(hours=2)) == retention_jobs.RECAP_PAGE_BUDGET
    assert retention_jobs.page_budget(timedelta(minutes=20)) == timedelta(minutes=10)
