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

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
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
from eulen.inference.wire import Message as WireMessage
from eulen.retention import jobs as retention_jobs
from eulen.retention import recap as recaps
from eulen.retention.models import DailyActivity, Notification, NotificationCategory, Recap
from eulen.retention.streak import MILESTONES, local_day, resolve_zone

AMMAN = "Asia/Amman"


class RecordingNotifier:
    """A notifier that records what it was asked to raise."""

    def __init__(self) -> None:
        self.raised: list[tuple[uuid.UUID, NotificationCategory, dict[str, Any]]] = []

    async def raise_for(
        self,
        user_id: uuid.UUID,
        *,
        category: NotificationCategory,
        payload: dict[str, Any],
        at: datetime,
    ) -> Notification | None:
        self.raised.append((user_id, category, payload))
        return None


class RefusingInference:
    """A metered path whose provider is unreachable.

    Used to prove the sweep's failure posture: §17.3 makes silence the default, so a failed
    phrasing call degrades to the product's own default rather than to an error somebody
    has to handle.
    """

    def platform(self) -> Any:
        from contextlib import asynccontextmanager

        from eulen.inference.client import InferenceError

        @asynccontextmanager
        async def opened() -> Any:
            class Work:
                async def complete(self, _request: Any) -> Any:
                    raise InferenceError("unreachable")

            yield Work()

        return opened()


def jobs(database: Database, notifier: Any, metered: Any = None) -> retention_jobs.RetentionJobs:
    return retention_jobs.RetentionJobs(
        database=database,
        notifier=notifier,
        metered=metered or RefusingInference(),  # type: ignore[arg-type]
    )


def context(built: retention_jobs.RetentionJobs) -> dict[str, Any]:
    return {retention_jobs.CONTEXT_RETENTION: built}


async def account(
    session: AsyncSession, *, tier: Tier = Tier.MACH, timezone: str | None = AMMAN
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
    return user


async def answered_turn(
    session: AsyncSession,
    user: User,
    *,
    at: datetime,
    status: GenerationStatus = GenerationStatus.COMPLETE,
) -> Generation:
    thread = Thread(user_id=user.id)
    session.add(thread)
    await session.flush()
    message = Message(
        thread_id=thread.id,
        role=MessageRole.ASSISTANT,
        content="An answer",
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

    assert active.id in eligible
    assert quiet.id not in eligible


async def test_a_student_whose_week_is_already_written_is_not_selected_again(
    session: AsyncSession,
) -> None:
    """What makes the sweep re-runnable, and what stops a full batch's successor from
    regenerating the batch before it."""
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

    assert user.id not in eligible


async def test_the_sweep_schedules_its_successor_and_generates_nothing_for_a_quiet_week(
    database: Database, session: AsyncSession
) -> None:
    """A quiet week costs a schedule and nothing else — no recap row and no notification."""
    await account(session)
    await session.commit()
    notifier = RecordingNotifier()

    result = await retention_jobs.generate_weekly_recaps(context(jobs(database, notifier)))

    assert result == "0"
    assert notifier.raised == []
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
        assert len(rows) == 1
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
    """§10.2's matrix puts the weekly recap on Mach and Escape.

    The tier is re-derived through `entitlements_for` at generation time rather than
    filtered on `subscriptions.tier`, because a paused subscriber's row still says Escape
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

    def platform(self) -> Any:
        from contextlib import asynccontextmanager

        recorder = self

        @asynccontextmanager
        async def opened() -> Any:
            class Work:
                async def complete(self, request: Any) -> Completion:
                    recorder.requests.append(request)
                    return Completion(
                        message=WireMessage.assistant(recorder.summary),
                        usage=Usage(input_tokens=0, cached_input_tokens=0, output_tokens=0),
                        finish_reason=recorder.finish_reason,
                        provider_request_id=None,
                    )

            yield Work()

        return opened()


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

    # The recurring row plus the window-specific follow-up.
    assert len(rows) == 2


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
        )
        is False
    )
