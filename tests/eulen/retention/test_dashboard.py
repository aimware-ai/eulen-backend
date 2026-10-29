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
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx2
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.entitlements import DashboardAccess
from eulen.accounts.events.tinybird import CostLedgerStream
from eulen.accounts.models import User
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
    Skill,
    SkillProvenance,
    SkillPublication,
    SkillPublicationStatus,
    SkillStatus,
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
from eulen.retention.models import DailyActivity, Recap
from eulen.retention.recap import MAX_LABEL_CHARACTERS, label
from eulen.retention.streak import local_day, resolve_zone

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
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is None


async def test_a_paused_escape_subscriber_resolves_to_idle_and_gets_none(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§32.58's computed dormancy showing through.

    Nothing was rewritten on downgrade — the row still says Escape — and the dashboard is
    absent because the *resolver* answers Idle today.
    """
    user = await account(session, Tier.ESCAPE, status=SubscriptionStatus.PAUSED)

    built = await dashboards.build(
        session,
        metering(api_settings),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is None


# ------------------------------------------------------------ Mach and Escape ---


async def test_mach_gets_the_basic_widget_set_and_no_agent_widgets(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§17.1's split: "basic on Mach, full on Escape".

    The two Escape-only widgets are not queried at all on Mach rather than queried and
    discarded — a Mach student has no agent tasks, so both queries would be round trips
    guaranteed to return nothing.
    """
    user = await account(session, Tier.MACH, status=SubscriptionStatus.ACTIVE)

    built = await dashboards.build(
        session,
        metering(api_settings),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.access is DashboardAccess.BASIC
    assert built.upcoming_deadlines == ()
    assert built.monitoring_results == ()


async def test_escape_gets_its_deadlines_and_monitoring_results(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§17.1: "upcoming deadlines and recurring-monitoring results (Escape only)"."""
    user = await account(session, Tier.ESCAPE, status=SubscriptionStatus.ACTIVE)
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
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.access is DashboardAccess.FULL
    assert [card.task_id for card in built.upcoming_deadlines] == [task.id]
    assert [card.task_id for card in built.monitoring_results] == [task.id]


async def test_a_monitoring_run_that_surfaced_nothing_is_not_a_result(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§14.1 makes silence the default and a result the exception.

    A dashboard listing every run would invert that — most of them found nothing, which is
    the ordinary outcome rather than a finding.
    """
    user = await account(session, Tier.ESCAPE, status=SubscriptionStatus.ACTIVE)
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
    user = await account(session, Tier.MACH, status=SubscriptionStatus.ACTIVE)

    built = await dashboards.build(
        session,
        metering(api_settings),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.latest_recap is None
    assert built.suggested_skill is None
    assert built.recent_threads == ()
    # The streak is the one exception: zero is genuinely true for a student who has not
    # studied, and §17.2 requires it to be stated plainly.
    assert built.streak.days == 0


async def test_an_archived_thread_stays_off_the_dashboard(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """A student who archived a conversation has said they do not want it in front of
    them, and a dashboard is exactly in front of them."""
    user = await account(session, Tier.MACH, status=SubscriptionStatus.ACTIVE)
    session.add(Thread(user_id=user.id, title="Live", archived_at=None))
    session.add(Thread(user_id=user.id, title="Archived", archived_at=NOW))
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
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
    user = await account(session, Tier.MACH, status=SubscriptionStatus.ACTIVE)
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
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert [card.title for card in built.recent_threads] == ["Taken part"]


async def test_the_suggested_skill_is_a_real_published_row_the_student_lacks(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§17.1's "suggested skill", without inventing a recommendation model."""
    user = await account(session, Tier.MACH, status=SubscriptionStatus.ACTIVE)
    author = await account(session, Tier.ESCAPE, status=SubscriptionStatus.ACTIVE)
    skill = Skill(
        owner_user_id=author.id,
        provenance=SkillProvenance.USER_CREATED,
        name="Exam drill",
        description="Turns a syllabus into a drill",
        body="Instructions",
        status=SkillStatus.ACTIVE,
    )
    session.add(skill)
    await session.flush()
    session.add(SkillPublication(skill_id=skill.id, status=SkillPublicationStatus.LISTED))
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.suggested_skill is not None
    assert built.suggested_skill.name == "Exam drill"


async def test_a_skill_the_student_already_adopted_is_not_suggested(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """Adoption copies the body (§15.4), so `adopted_from_skill_id` is the only record that
    the student already has it — and a suggestion they already took is not a suggestion."""
    user = await account(session, Tier.MACH, status=SubscriptionStatus.ACTIVE)
    author = await account(session, Tier.ESCAPE, status=SubscriptionStatus.ACTIVE)
    published = Skill(
        owner_user_id=author.id,
        provenance=SkillProvenance.USER_CREATED,
        name="Exam drill",
        description="Turns a syllabus into a drill",
        body="Instructions",
        status=SkillStatus.ACTIVE,
    )
    session.add(published)
    await session.flush()
    session.add(SkillPublication(skill_id=published.id, status=SkillPublicationStatus.LISTED))
    session.add(
        Skill(
            owner_user_id=user.id,
            provenance=SkillProvenance.USER_CREATED,
            name="Exam drill",
            description="Turns a syllabus into a drill",
            body="Instructions",
            status=SkillStatus.ACTIVE,
            adopted_from_skill_id=published.id,
        )
    )
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
        user=user,
        subscription=await subscription_of(session, user),
        now=NOW,
    )

    assert built is not None
    assert built.suggested_skill is None


# ------------------------------------------------------------ the streak and recap ---


async def test_the_streak_widget_reads_the_roll_in_the_students_own_day(
    session: AsyncSession, api_settings: AppSettings
) -> None:
    """§17.2's local day, reaching the surface a student actually looks at."""
    user = await account(session, Tier.MACH, status=SubscriptionStatus.ACTIVE)
    today = local_day(NOW, resolve_zone(AMMAN))
    session.add(DailyActivity(user_id=user.id, local_day=today, turns=4, timezone=AMMAN))
    session.add(
        DailyActivity(user_id=user.id, local_day=today - timedelta(days=1), turns=2, timezone=AMMAN)
    )
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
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
    user = await account(session, Tier.MACH, status=SubscriptionStatus.ACTIVE)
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
    user = await account(session, Tier.MACH, status=SubscriptionStatus.ACTIVE)

    built = await dashboards.build(
        session,
        metering(api_settings),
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
    owner = await account(session, Tier.ESCAPE, status=SubscriptionStatus.ACTIVE)
    stranger = await account(session, Tier.ESCAPE, status=SubscriptionStatus.ACTIVE)
    session.add(Thread(user_id=owner.id, title="Owner's thread"))
    await session.flush()

    built = await dashboards.build(
        session,
        metering(api_settings),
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
