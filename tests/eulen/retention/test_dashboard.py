"""§17.1's Dashboard: nothing fabricated to fill a surface, and a live usage widget.

The two properties Phase 12's verification names, plus the ones that make them hold:

- **Idle receives no dashboard payload** — `None`, not an empty one. "Until agent tasks
  and a real usage history exist there is nothing genuine to put on it, and an empty
  dashboard would violate the never-fabricate line."
- **The usage widget is never stale.** It reads live bucket state through the same
  `CreditService` a turn is admitted against, so the Dashboard and the block cannot
  disagree about what is left (§18.8, §32.23).

Everything else is a widget that is *absent* when its source is empty rather than present
and zeroed — a "0 tasks found" card for a student with no tasks is a card about nothing.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx2
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.entitlements import DashboardAccess
from eulen.accounts.events.tinybird import CostLedgerStream
from eulen.accounts.models import Exam, User
from eulen.accounts.subscriptions import (
    BillingInterval,
    Subscription,
    SubscriptionStatus,
    Tier,
)
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.agent.models import (
    GroupRole,
    ScheduledTask,
    ScheduleKind,
    StudyGroup,
    StudyGroupMember,
    TaskKind,
    TaskRun,
    TaskRunStatus,
    TaskStatus,
)
from eulen.chat.models import Message, MessageRole, Thread
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.retention import dashboard as dashboards
from eulen.retention import streak as streaks
from eulen.retention.streak import local_day, resolve_zone
from eulen.services.labels import MAX_LABEL_CHARACTERS, label
from eulen.services.models import DailyActivity, Recap
from eulen.workspace import cards
from eulen.workspace.cards import DueCards
from eulen.workspace.models import Card, CardKind, CardSchedule, CardScheduleState, CardSetKind
from tests.conftest import catalogue_course
from tests.eulen.retention.test_streak import turn

AMMAN = "Asia/Amman"
NOW = datetime.now(UTC)


def metering(settings: AppSettings) -> CreditService:
    """The same `CreditService` the request path uses, over the real Redis (§29.3).

    Real rather than stubbed because the property under test is that §17.1's usage widget
    reads **live** bucket state (§32.23) — a widget backed by a fake engine would prove
    nothing about whether the Dashboard and a §18.8 block can disagree.

    The cost stream is unconfigured: a Dashboard read spends nothing, so there is no cost
    row for it to append (§25.2).
    """
    return CreditService(
        settings,
        BucketEngine(RedisConnection(settings)),
        CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused"),
        database=Database(settings),
        overage_purchasable=False,
    )


async def account(session: AsyncSession, tier: Tier, *, status: SubscriptionStatus) -> User:
    user = User(email="student@example.edu.jo", email_verified_at=NOW, timezone=AMMAN)
    session.add(user)
    await session.flush()
    session.add(
        Subscription(
            user_id=user.id,
            tier=tier,
            billing_interval=BillingInterval.YEAR,
            status=status,
        )
    )
    await session.flush()
    return user


async def subscription_of(session: AsyncSession, user: User) -> Subscription:
    return await resolve_subscription(session, user.id)


# ------------------------------------------------------------------------- Idle ---


async def test_idle_receives_no_dashboard_payload_at_all(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§17.1's own words: "the backend returns no dashboard payload at all for Idle rather
    than an empty one"."""
    user = await account(session, Tier.IDLE, status=SubscriptionStatus.ACTIVE)

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is None


async def test_a_paused_max_subscriber_resolves_to_idle_and_gets_none(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§32.58's computed dormancy showing through.

    Nothing was rewritten on downgrade — the row still says Max — and the dashboard is
    absent because the *resolver* answers Idle today.
    """
    user = await account(session, Tier.MAX, status=SubscriptionStatus.PAUSED)

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is None


# ------------------------------------------------------------ Plus and Pro ---


async def test_plus_gets_the_basic_widget_set_and_no_agent_widgets(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§17.1's split: "basic on Plus and Pro, full on Max".

    The two Max-only widgets are not queried at all on Plus rather than queried and
    discarded — a Plus student has no agent tasks, so both queries would be round trips
    guaranteed to return nothing.
    """
    user = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.access is DashboardAccess.BASIC
    assert built.upcoming_deadlines == ()
    assert built.monitoring_results == ()


async def test_max_gets_its_deadlines_and_monitoring_results(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§17.1: "upcoming deadlines and recurring-monitoring results (Max only)"."""
    user = await account(session, Tier.MAX, status=SubscriptionStatus.ACTIVE)
    task = ScheduledTask(
        user_id=user.id,
        kind=TaskKind.DEADLINE_PREP,
        instruction="Prepare me for the thermodynamics midterm",
        schedule_kind=ScheduleKind.RECURRING,
        rrule="FREQ=DAILY",
        timezone=AMMAN,
        next_run_at=NOW + timedelta(days=1),
        deadline_at=NOW + timedelta(days=5),
        status=TaskStatus.ACTIVE,
    )
    session.add(task)
    await session.flush()
    session.add(
        TaskRun(
            task_id=task.id,
            scheduled_instant=NOW - timedelta(days=1),
            started_at=NOW - timedelta(days=1),
            finished_at=NOW - timedelta(days=1),
            status=TaskRunStatus.SUCCEEDED,
            surfaced=True,
            result_ref="thread:1",
        )
    )
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.access is DashboardAccess.FULL
    assert [card.task_id for card in built.upcoming_deadlines] == [task.id]
    assert [card.task_id for card in built.monitoring_results] == [task.id]
    # A reference that is not a message id leads nowhere.
    assert built.monitoring_results[0].thread_id is None
    assert built.monitoring_results[0].message_id is None


async def test_a_monitoring_run_that_surfaced_nothing_is_not_a_result(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§14.1 makes silence the default and a result the exception.

    A dashboard listing every run would invert that — most of them found nothing, which is
    the ordinary outcome rather than a finding.
    """
    user = await account(session, Tier.MAX, status=SubscriptionStatus.ACTIVE)
    task = ScheduledTask(
        user_id=user.id,
        kind=TaskKind.RECURRING_MONITORING,
        instruction="Watch the syllabus page",
        schedule_kind=ScheduleKind.RECURRING,
        rrule="FREQ=DAILY",
        timezone=AMMAN,
        next_run_at=NOW + timedelta(hours=1),
        status=TaskStatus.ACTIVE,
    )
    session.add(task)
    await session.flush()
    session.add(
        TaskRun(
            task_id=task.id,
            scheduled_instant=NOW - timedelta(hours=1),
            finished_at=NOW - timedelta(hours=1),
            status=TaskRunStatus.SUCCEEDED,
            surfaced=False,
        )
    )
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.monitoring_results == ()


# --------------------------------------------------------------- widget honesty ---


async def test_a_widget_with_no_source_is_absent_rather_than_zeroed(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """A card about nothing is worse than no card (§17.1, §17.5)."""
    user = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.latest_recap is None
    # No community-skill card: the library is Eulen's, and a suggestion with nothing real behind
    # it would be the fabrication §17.1 rules out (§32.112).
    assert not hasattr(built, "suggested_skill")
    assert built.recent_threads == ()
    # The streak is the one exception: zero is genuinely true for a student who has not
    # studied, and §17.2 requires it to be stated plainly.
    assert built.streak.days == 0


async def test_an_archived_thread_stays_off_the_dashboard(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """A student who archived a conversation has said they do not want it in front of
    them, and a dashboard is exactly in front of them."""
    user = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)
    session.add(Thread(user_id=user.id, title="Live", archived_at=None))
    session.add(Thread(user_id=user.id, title="Archived", archived_at=NOW))
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert [card.title for card in built.recent_threads] == ["Live"]


async def test_a_shared_conversation_the_student_takes_part_in_is_theirs_to_come_back_to(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§16.5.1: a thread someone else started, in a group the student is in, is on their
    dashboard once they have written in it — and not before, and not once they have left
    the group (their copy of it is one of their own threads)."""
    user = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)
    classmate = User(email="classmate@example.edu.jo", email_verified_at=NOW)
    session.add(classmate)
    await session.flush()
    joined = StudyGroup(owner_user_id=classmate.id, name="Revision")
    left = StudyGroup(owner_user_id=classmate.id, name="Old group")
    session.add_all([joined, left])
    await session.flush()
    session.add(StudyGroupMember(group_id=joined.id, user_id=user.id, role=GroupRole.CONTRIBUTOR))
    taken_part = Thread(user_id=classmate.id, title="Taken part", shared_thread_id=joined.id)
    only_read = Thread(user_id=classmate.id, title="Only read", shared_thread_id=joined.id)
    departed = Thread(user_id=classmate.id, title="Departed", shared_thread_id=left.id)
    session.add_all([taken_part, only_read, departed])
    await session.flush()
    for thread in (taken_part, departed):
        session.add(
            Message(
                thread_id=thread.id,
                role=MessageRole.USER,
                author_user_id=user.id,
                content="A question",
                branch_root_id=uuid.uuid4(),
                sequence=0,
            )
        )
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert [card.title for card in built.recent_threads] == ["Taken part"]


# ------------------------------------------------------------ the streak and recap ---


async def test_the_streak_widget_reads_the_roll_in_the_students_own_day(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§17.2's local day, reaching the surface a student actually looks at."""
    user = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)
    today = local_day(NOW, resolve_zone(AMMAN))
    session.add(DailyActivity(user_id=user.id, local_day=today, turns=4, timezone=AMMAN))
    session.add(
        DailyActivity(user_id=user.id, local_day=today - timedelta(days=1), turns=2, timezone=AMMAN)
    )
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.streak.days == 2
    assert built.streak.active_today is True


async def test_the_latest_recap_is_the_one_the_student_already_has(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§17.3: the full recap is the student's first, in the Dashboard, complete."""
    user = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)
    session.add(
        Recap(
            user_id=user.id,
            week_start=(NOW - timedelta(days=14)).date(),
            facts={"days_studied": 2},
            summary="An older week.",
        )
    )
    session.add(
        Recap(
            user_id=user.id,
            week_start=(NOW - timedelta(days=7)).date(),
            facts={"days_studied": 5},
            summary="You studied five days.",
        )
    )
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.latest_recap is not None
    assert built.latest_recap.summary == "You studied five days."


# ------------------------------------------------------- the usage widget is live ---


async def test_the_usage_widget_reads_both_pools_live(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§17.1's one exception to the staleness bound (§32.23).

    "A stale remaining-credits number would defeat the entire purpose of disclosing limits
    before they are hit" (§18.8) — and §18.2's two pools are two independent budgets, so a
    student out of web search is never told they are out of messages.
    """
    user = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.usage.general.remaining_5h > Decimal(0)
    assert built.usage.general.pool.value == "general"
    assert built.usage.web_search.pool.value == "web_search"


def test_the_staleness_bound_is_published_and_is_section_17_1s_five_minutes() -> None:
    """A ceiling, stated because §17.1 requires it to be documented rather than to be
    whatever the implementation happens to achieve."""
    assert timedelta(minutes=5) == dashboards.STALENESS_BOUND


async def test_an_unknown_account_cannot_be_read_through_another_students_dashboard(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """Every query is scoped to the principal's own id; there is no route that takes one."""
    owner = await account(session, Tier.MAX, status=SubscriptionStatus.ACTIVE)
    stranger = await account(session, Tier.MAX, status=SubscriptionStatus.ACTIVE)
    session.add(Thread(user_id=owner.id, title="Owner's thread"))
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=stranger,
        subscription=await subscription_of(session, stranger),
        now=NOW,
    )

    assert built is not None
    assert built.recent_threads == ()


def test_a_dashboard_card_names_a_task_the_same_way_the_recap_does() -> None:
    """One truncation rule, so a task does not read differently on a card than in the
    recap that mentions it."""
    overlong = "x" * (MAX_LABEL_CHARACTERS + 50)

    assert len(label(overlong)) == MAX_LABEL_CHARACTERS
    assert label("  spaced   out  ") == "spaced out"


# ------------------------------------------------------------- the recent threads ---


async def test_recent_threads_are_the_most_recently_active_first(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """ "Continue where you left off" means the conversation the student was last in: an old
    thread with fresh activity comes before a newer one left idle, as in `GET /v1/threads`."""
    user = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)
    old = Thread(
        user_id=user.id,
        title="Old, active again",
        created_at=NOW - timedelta(days=30),
        last_activity_at=NOW - timedelta(minutes=5),
    )
    idle = Thread(
        user_id=user.id,
        title="Newer, idle",
        created_at=NOW - timedelta(days=1),
        last_activity_at=NOW - timedelta(days=1),
    )
    session.add_all([idle, old])
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert [card.title for card in built.recent_threads] == ["Old, active again", "Newer, idle"]
    assert built.recent_threads[0].last_activity_at == NOW - timedelta(minutes=5)
    assert built.recent_threads[0].created_at == NOW - timedelta(days=30)


# ----------------------------------------------------------------------- cards due ---


async def _scheduled(session: AsyncSession, user: User, due: list[datetime]) -> None:
    """One set of the student's with a reviewed card per entry, each due at its instant."""
    card_set = await cards.create_set(
        session,
        user.id,
        title="Cells",
        kind=CardSetKind.FLASHCARDS,
        cards=[
            cards.NewCard(CardKind.FLASHCARD, f"Prompt {index}", "Answer")
            for index in range(len(due))
        ],
    )
    stored = (
        (await session.execute(select(Card).where(Card.card_set_id == card_set.id))).scalars().all()
    )
    for card, at in zip(stored, due, strict=True):
        session.add(
            CardSchedule(
                card_id=card.id,
                user_id=user.id,
                state=CardScheduleState.REVIEW,
                due_at=at,
                last_reviewed_at=NOW - timedelta(days=10),
                reps=1,
                lapses=0,
            )
        )
    await session.flush()


async def test_cards_due_is_the_review_queues_total_and_zero_is_a_number(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """The count the review queue reports as `total_due`, at the same instant, across every set;
    a card not yet due and another student's card are not counted, and nothing due is `0`."""
    user = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)
    other = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)

    async def built_due() -> int:
        built = await dashboards.build(
            session,
            metering(api_settings),
            DueCards(),
            user=user,
            subscription=await subscription_of(session, user),
            now=NOW,
        )
        assert built is not None
        return built.cards_due

    assert await built_due() == 0
    assert (await cards.due_queue(session, user.id, limit=50, now=NOW))[1] == 0

    await _scheduled(session, user, [NOW - timedelta(days=2), NOW, NOW + timedelta(seconds=1)])
    await _scheduled(session, user, [NOW - timedelta(hours=1)])
    await _scheduled(session, other, [NOW - timedelta(days=1)])

    _, total = await cards.due_queue(session, user.id, limit=1, now=NOW)
    assert total == 3
    assert await built_due() == total


# ----------------------------------------------------------------------- study days ---


def test_the_study_days_window_holds_eight_whole_weeks_whatever_day_they_start_on() -> None:
    """The week in progress plus the eight whole weeks before it reach back
    `into_week + 56` days, at most 62 when today is the week's last day — so 63 days is the
    least that holds them whichever day a client's week starts on."""
    reaches = [into_week + 8 * 7 for into_week in range(7)]

    assert max(reaches) == dashboards.STUDY_DAYS - 1
    assert dashboards.STUDY_DAYS == 63


async def test_study_days_are_the_students_own_days_inside_the_window(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """The window is `[today - 62, today]` in the student's own days; a day outside either
    edge is not listed, and the list is oldest first with no volume attached."""
    user = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)
    today = local_day(NOW, resolve_zone(AMMAN))
    since = today - timedelta(days=62)
    for day, turns in (
        (since - timedelta(days=1), 3),
        (since, 1),
        (today - timedelta(days=10), 9),
        (today, 2),
        (today + timedelta(days=1), 1),
    ):
        session.add(DailyActivity(user_id=user.id, local_day=day, turns=turns, timezone=AMMAN))
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.activity.today == today
    assert built.activity.since == since
    assert built.activity.days == (since, today - timedelta(days=10), today)


async def test_a_turn_at_one_in_the_morning_counts_on_the_students_own_day(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§17.2's local day reaching the chart: 01:00 in Amman is still the previous day in UTC,
    and the student studied on their date, not UTC's."""
    user = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)
    zone = resolve_zone(AMMAN)
    one_am = datetime(2026, 12, 10, 1, 0, tzinfo=zone)
    assert one_am.astimezone(UTC).date() == date(2026, 12, 9)
    await turn(session, user, at=one_am)
    await streaks.record_turn(session, user.id, at=one_am, timezone_name=AMMAN)

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=one_am + timedelta(minutes=30),
    )

    assert built is not None
    assert built.activity.today == date(2026, 12, 10)
    assert built.activity.days == (date(2026, 12, 10),)
    assert built.streak.active_today is True


async def test_a_student_who_has_not_studied_has_no_study_days(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """An empty list, not an absent widget: "you have not studied in these weeks" is true."""
    user = await account(session, Tier.PLUS, status=SubscriptionStatus.ACTIVE)

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.activity.days == ()
    assert built.activity.since == built.activity.today - timedelta(days=62)


# ------------------------------------------------------- where a monitoring result leads ---


async def test_a_monitoring_result_leads_to_its_message_only_while_the_student_may_open_it(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """Resolved as `GET /v1/notifications` resolves an `agent_task_result`: a result posted as
    a message the student may open gives its id and its thread; a result they deleted, and one
    recorded as text, give null for both. `result_ref` is kept as it was."""
    user = await account(session, Tier.MAX, status=SubscriptionStatus.ACTIVE)
    thread = Thread(user_id=user.id, title="Syllabus watch")
    session.add(thread)
    await session.flush()
    posted, deleted = (
        Message(
            thread_id=thread.id,
            role=MessageRole.ASSISTANT,
            author_user_id=None,
            content=content,
            branch_root_id=uuid.uuid4(),
            sequence=sequence,
            deleted_at=deleted_at,
        )
        for sequence, content, deleted_at in ((0, "The exam moved.", None), (1, "Gone.", NOW))
    )
    session.add_all([posted, deleted])
    task = ScheduledTask(
        user_id=user.id,
        kind=TaskKind.RECURRING_MONITORING,
        instruction="Watch the syllabus page",
        schedule_kind=ScheduleKind.RECURRING,
        rrule="FREQ=DAILY",
        timezone=AMMAN,
        next_run_at=NOW + timedelta(hours=1),
        status=TaskStatus.ACTIVE,
        thread_id=thread.id,
    )
    session.add(task)
    await session.flush()
    references = {
        str(posted.id): 1,
        str(deleted.id): 2,
        "The page now lists the exam date.": 3,
    }
    for reference, hours in references.items():
        session.add(
            TaskRun(
                task_id=task.id,
                scheduled_instant=NOW - timedelta(hours=hours),
                started_at=NOW - timedelta(hours=hours),
                finished_at=NOW - timedelta(hours=hours),
                status=TaskRunStatus.SUCCEEDED,
                surfaced=True,
                result_ref=reference,
            )
        )
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert [
        (card.result_ref, card.thread_id, card.message_id) for card in built.monitoring_results
    ] == [
        (str(posted.id), thread.id, posted.id),
        (str(deleted.id), None, None),
        ("The page now lists the exam date.", None, None),
    ]


def test_a_result_reference_names_a_message_only_when_it_is_an_id() -> None:
    """The one rule the Dashboard and the notifications read `result_ref` by."""
    identifier = uuid.uuid4()

    assert dashboards.result_message(str(identifier)) == identifier
    assert dashboards.result_message("The page now lists the exam date.") is None
    assert dashboards.result_message(None) is None
    assert dashboards.result_message(42) is None


async def _prep(
    session: AsyncSession, user: User, state: TaskStatus, *, days: int, course: uuid.UUID | None
) -> ScheduledTask:
    task = ScheduledTask(
        user_id=user.id,
        kind=TaskKind.DEADLINE_PREP,
        instruction="Prepare me for the midterm",
        schedule_kind=ScheduleKind.DEADLINE,
        timezone=AMMAN,
        next_run_at=NOW + timedelta(days=days - 1),
        deadline_at=NOW + timedelta(days=days),
        course_id=course,
        status=state,
    )
    session.add(task)
    await session.flush()
    return task


async def test_an_exam_stays_until_it_happens_though_its_preparation_has_run(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """A one-off preparation runs a day ahead and completes, and the exam is still tomorrow. One
    the student paused or ended is not listed, nor one whose deadline has passed."""
    user = await account(session, Tier.MAX, status=SubscriptionStatus.ACTIVE)
    done = await _prep(session, user, TaskStatus.COMPLETED, days=1, course=None)
    for state, days in (
        (TaskStatus.COMPLETED, -1),
        (TaskStatus.PAUSED, 2),
        (TaskStatus.CANCELLED, 2),
    ):
        await _prep(session, user, state, days=days, course=None)

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert [card.task_id for card in built.upcoming_deadlines] == [done.id]


async def test_an_exams_preparation_does_not_take_a_later_deadlines_place(
    session: AsyncSession, api_settings: AppSettings, database: Database
) -> None:
    """As many exams, each with its preparation, as the list has places for deadlines."""
    course = await catalogue_course(database)
    user = await account(session, Tier.MAX, status=SubscriptionStatus.ACTIVE)
    ahead = range(1, dashboards.UPCOMING_DEADLINES + 1)
    for days in ahead:
        due = NOW + timedelta(days=days)
        session.add(
            Exam(
                user_id=user.id,
                course_id=course,
                title=f"Exam {days}",
                on_date=due.astimezone(ZoneInfo(AMMAN)).date(),
                timezone=AMMAN,
                updated_at=NOW,
            )
        )
        await _prep(session, user, TaskStatus.ACTIVE, days=days, course=course)
    later = await _prep(session, user, TaskStatus.ACTIVE, days=len(ahead) + 1, course=None)

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert len(built.upcoming_exams) == len(ahead)
    assert [card.task_id for card in built.upcoming_deadlines] == [later.id]


@pytest.mark.parametrize("tier", [Tier.PLUS, Tier.PRO, Tier.MAX])
async def test_saved_exams_are_listed_once_on_every_plan_with_a_dashboard(
    session: AsyncSession, api_settings: AppSettings, database: Database, tier: Tier
) -> None:
    """The preparation for the same course on the same day is that exam, not a second one."""
    course = await catalogue_course(database)
    user = await account(session, tier, status=SubscriptionStatus.ACTIVE)
    day = (NOW + timedelta(days=5)).astimezone(ZoneInfo(AMMAN)).date()
    for title, on in (("Midterm", day), ("Over", day - timedelta(days=30))):
        session.add(
            Exam(
                user_id=user.id,
                course_id=course,
                title=title,
                on_date=on,
                timezone=AMMAN,
                updated_at=NOW,
            )
        )
    await _prep(session, user, TaskStatus.ACTIVE, days=5, course=course)
    other = await _prep(session, user, TaskStatus.ACTIVE, days=6, course=course)

    built = await dashboards.build(
        session,
        metering(api_settings),
        DueCards(),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert [entry.exam.title for entry in built.upcoming_exams] == ["Midterm"]
    expected = [other.id] if tier is Tier.MAX else []
    assert [card.task_id for card in built.upcoming_deadlines] == expected
