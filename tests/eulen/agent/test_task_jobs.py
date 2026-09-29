"""`run_scheduled_task`, run the way the dispatcher's job runs it (§14.1–§14.5).

Each task is created through its route — so the task, its run and its `due_work` row are the
ones a student's request leaves — and the job is then called with the id the dispatcher
would hand it, which is the run's own (`eulen/agent/tasks.py`).

What is pinned is §14.1's shared contract and §14.3's honesty rule: **a real result, or an
honest degraded state, never a silent "nothing new" for a target that is gone**; **silence
when there is genuinely nothing to report**; **dormancy is a skipped run, not a deleted
schedule** (§14.5); and **a task's skill is applied exactly as a turn's is** (§15.2).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import Purpose
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.agent import tasks
from eulen.agent.models import (
    DeepResearchRun,
    ScheduledTask,
    ScheduleKind,
    Skill,
    SkillProvenance,
    SkillStatus,
    TaskKind,
    TaskRun,
    TaskRunStatus,
    TaskStatus,
)
from eulen.agent.runtime import AgentRuntime
from eulen.analytics.vendors import Vendor
from eulen.chat.models import Message, MessageRole
from eulen.data.redis import RedisConnection
from eulen.knowledge.external.firecrawl import FirecrawlClient, ScrapedPage
from eulen.retention.models import Notification, NotificationCategory
from tests.conftest import StubIdentityProvider, bearer, catalog_pricing
from tests.eulen.agent.conftest import (
    Provider,
    RecordingQueue,
    answer,
    install,
    open_thread,
    signed_in,
)

Subscribe = Callable[..., Awaitable[Subscription]]

TOKEN = "planner"
URL = "https://example.edu/syllabus"
PAGE = "<html><body><p>" + ("The midterm moves to week nine. " * 20) + "</p></body></html>"
AGENT_TASK = Purpose.AGENT_TASK.value


class _Firecrawl:
    """The two members `monitoring.check` reads, and nothing else — the same narrow double
    `test_monitoring.py` uses. Firecrawl is a vendor SDK with its own transport; the
    extraction, fingerprinting and every decision after the fetch are the real code."""

    def __init__(self, page: ScrapedPage | None) -> None:
        self.page = page
        self.fetched: list[str] = []

    @property
    def is_configured(self) -> bool:
        return True

    @property
    def scrape_credit_bound(self) -> int:
        """What a check's hold is sized at: the page and four PDF pages."""
        return 5

    async def scrape(self, url: str, *, track_changes: bool = False) -> ScrapedPage | None:
        self.fetched.append(url)
        return self.page


def _collaborators(
    runtime: AgentRuntime,
    firecrawl: _Firecrawl | FirecrawlClient | None = None,
    metering: CreditService | None = None,
) -> tasks.TaskCollaborators:
    """Exactly the collaborators `eulen/worker.py` parks under `CONTEXT_TASKS` — with a
    credit service that prices Firecrawl where a test fetches through it (`priced`)."""
    return tasks.TaskCollaborators(
        database=runtime.database,
        client=runtime.client,
        structured=runtime.structured,
        admission=runtime.admission,
        knowledge=runtime.knowledge,
        firecrawl=firecrawl if firecrawl is not None else runtime.firecrawl,  # type: ignore[arg-type]
        notifications=runtime.notifications,
        notifier=runtime.notifier,
        settings=runtime.settings,
        credits=metering if metering is not None else runtime.credits,
    )


@pytest.fixture
def priced(agent: AgentRuntime, redis: RedisConnection) -> CreditService:
    """The runtime's credit service, over a catalog that prices Firecrawl.

    A monitoring check is a Firecrawl scrape charged to its student (§18.9), and the shipped
    catalog carries no Firecrawl price — so in production the runtime never configures the
    scraper, and a check reports no fetch capability. These tests fetch through a double,
    which needs the price the production path would have.
    """
    return CreditService(
        agent.settings,
        BucketEngine(redis),
        agent.credits.stream,
        database=agent.database,
        overage_purchasable=False,
        catalog=catalog_pricing(Vendor.FIRECRAWL, "1"),
    )


def _ctx(collaborators: tasks.TaskCollaborators) -> dict[str, object]:
    return {tasks.CONTEXT_TASKS: collaborators}


@pytest.fixture
def agent(
    api_app: FastAPI, provider: Provider, queue: RecordingQueue, fresh_pacing: None
) -> AgentRuntime:
    return install(api_app, provider, queue=queue)


async def _student(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> uuid.UUID:
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.ESCAPE)
    return user_id


async def _task(api: httpx2.AsyncClient, **overrides: Any) -> tuple[uuid.UUID, uuid.UUID]:
    """A task created through its route: `(task_id, thread_id)`."""
    thread_id = await open_thread(api, TOKEN)
    body: dict[str, Any] = {
        "thread_id": str(thread_id),
        "kind": TaskKind.RECURRING_MONITORING.value,
        "instruction": "Tell me when the syllabus changes",
        "schedule_kind": ScheduleKind.RECURRING.value,
        "timezone": "Asia/Amman",
        "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        "monitoring_target_url": URL,
    }
    body.update(overrides)
    created = await api.post("/v1/tasks", json=body, headers=bearer(TOKEN))
    assert created.status_code == 200, created.text
    return uuid.UUID(created.json()["id"]), thread_id


async def _pending_run(runtime: AgentRuntime, task_id: uuid.UUID) -> uuid.UUID:
    """The one occurrence still waiting — what the dispatcher would hand the job."""
    async with runtime.database.session() as session:
        found = await session.execute(
            select(TaskRun.id).where(
                TaskRun.task_id == task_id, TaskRun.status == TaskRunStatus.RUNNING
            )
        )
        return found.scalar_one()


async def _runs(runtime: AgentRuntime, task_id: uuid.UUID) -> list[TaskRun]:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(TaskRun).where(TaskRun.task_id == task_id).order_by(TaskRun.created_at)
        )
        return list(found.scalars().all())


async def _task_row(runtime: AgentRuntime, task_id: uuid.UUID) -> ScheduledTask:
    async with runtime.database.session() as session:
        task = await session.get(ScheduledTask, task_id)
        assert task is not None
        session.expunge(task)
        return task


async def _notifications(runtime: AgentRuntime, user_id: uuid.UUID) -> list[Notification]:
    async with runtime.database.session() as session:
        found = await session.execute(select(Notification).where(Notification.user_id == user_id))
        return list(found.scalars().all())


async def _thread_messages(runtime: AgentRuntime, thread_id: uuid.UUID) -> list[Message]:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(Message).where(
                Message.thread_id == thread_id, Message.role == MessageRole.ASSISTANT
            )
        )
        return list(found.scalars().all())


async def _run_next(
    runtime: AgentRuntime, task_id: uuid.UUID, collaborators: tasks.TaskCollaborators
) -> str:
    run_id = await _pending_run(runtime, task_id)
    return await tasks.run_scheduled_task(_ctx(collaborators), str(run_id))


# -------------------------------------------------------------------------- dormancy ---


async def test_a_dormant_owner_gets_a_skipped_run_and_the_schedule_keeps_ticking(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    provider: Provider,
) -> None:
    """§14.5: dormancy is computed at every tick and recorded, never stored. The next
    occurrence is scheduled exactly as it would have been, so a re-upgrade resumes on time."""
    user_id = await _student(api, identity, subscribe)
    task_id, _ = await _task(api)
    await subscribe(user_id, Tier.MACH)

    outcome = await _run_next(agent, task_id, _collaborators(agent, _Firecrawl(None)))

    assert outcome == "skipped_dormant"
    first, second = await _runs(agent, task_id)
    assert first.status is TaskRunStatus.SKIPPED
    assert first.started_at is not None and first.finished_at is not None
    assert first.failure_reason is not None and "tier" in first.failure_reason
    assert second.status is TaskRunStatus.RUNNING
    assert (await _task_row(agent, task_id)).status is TaskStatus.ACTIVE
    assert provider.requests == []


async def test_a_deleted_account_gets_a_skipped_run_and_its_task_ends(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    provider: Provider,
) -> None:
    """§4.6 hides a deleted account from Eulen's future responses. A run nobody can read
    would still spend the account's own windows, and — before this — would have gone on
    doing so at every occurrence. The run is skipped, says why, and nothing follows it."""
    await _student(api, identity, subscribe)
    task_id, _ = await _task(api)
    assert (
        await api.delete("/v1/me", headers=bearer(TOKEN))
    ).status_code == status.HTTP_204_NO_CONTENT

    outcome = await _run_next(agent, task_id, _collaborators(agent, _Firecrawl(None)))

    assert outcome == "skipped_deleted"
    [run] = await _runs(agent, task_id)
    assert run.status is TaskRunStatus.SKIPPED
    assert run.failure_reason == "This account was deleted."
    assert (await _task_row(agent, task_id)).status is TaskStatus.CANCELLED
    assert provider.requests == []


# ------------------------------------------------------------------------ monitoring ---


async def test_a_target_that_cannot_be_fetched_is_a_degraded_result_then_a_self_pause(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    priced: CreditService,
) -> None:
    """§14.3: never "nothing new" for a target that is gone. Each failure reaches the
    student as a degraded result, and after `monitoring_max_consecutive_failures` of them
    the task pauses itself rather than failing forever in silence."""
    user_id = await _student(api, identity, subscribe)
    task_id, _ = await _task(api)
    collaborators = _collaborators(agent, _Firecrawl(None), priced)
    limit = agent.settings.monitoring_max_consecutive_failures

    for attempt in range(1, limit + 1):
        assert await _run_next(agent, task_id, collaborators) == "ok"
        assert (await _task_row(agent, task_id)).consecutive_failures == attempt

    runs = await _runs(agent, task_id)
    assert [run.status for run in runs] == [TaskRunStatus.SUCCEEDED] * limit
    assert all(run.failure_reason == "The page could not be fetched." for run in runs)
    assert all(run.surfaced is False for run in runs)
    assert (await _task_row(agent, task_id)).status is TaskStatus.PAUSED
    notified = await _notifications(agent, user_id)
    assert len(notified) == limit
    assert all(row.category is NotificationCategory.AGENT_TASK_RESULT for row in notified)
    assert all(row.payload["degraded"] is True for row in notified)


async def test_an_unconfigured_fetch_capability_is_reported_rather_than_read_as_quiet(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _student(api, identity, subscribe)
    task_id, _ = await _task(api)

    await _run_next(
        agent,
        task_id,
        _collaborators(agent, FirecrawlClient(None, timeout_seconds=5, pdf_max_pages=4)),
    )

    [run, _] = await _runs(agent, task_id)
    assert run.failure_reason is not None
    assert "No fetch capability" in run.failure_reason


async def test_a_changed_page_is_digested_into_the_thread_and_an_unchanged_one_is_silent(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    provider: Provider,
    priced: CreditService,
) -> None:
    user_id = await _student(api, identity, subscribe)
    task_id, thread_id = await _task(api)
    provider.say(AGENT_TASK, answer("The midterm has moved to week nine."))
    firecrawl = _Firecrawl(ScrapedPage(url=URL, html=PAGE))
    collaborators = _collaborators(agent, firecrawl, priced)

    assert await _run_next(agent, task_id, collaborators) == "ok"

    [digest] = await _thread_messages(agent, thread_id)
    assert digest.content == "The midterm has moved to week nine."
    [changed, _] = await _runs(agent, task_id)
    assert changed.surfaced is True
    assert changed.result_ref == str(digest.id)
    assert changed.credits_settled is None
    assert (await _task_row(agent, task_id)).monitoring_fingerprint is not None
    [request] = provider.bodies(AGENT_TASK)
    assert URL in request["messages"][-1]["content"]
    assert [row.payload["degraded"] for row in await _notifications(agent, user_id)] == [False]

    # The same page again: §14.1's silence is the default and a result the exception.
    assert await _run_next(agent, task_id, collaborators) == "ok"
    runs = await _runs(agent, task_id)
    assert runs[1].status is TaskRunStatus.SUCCEEDED
    assert runs[1].surfaced is False
    assert runs[1].failure_reason is None
    assert len(await _notifications(agent, user_id)) == 1
    assert len(provider.bodies(AGENT_TASK)) == 1
    assert firecrawl.fetched == [URL, URL]


async def test_a_digest_the_provider_could_not_write_surfaces_the_raw_excerpt(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    provider: Provider,
    priced: CreditService,
) -> None:
    """The change is the fact, and it is not lost because the phrasing call failed."""
    await _student(api, identity, subscribe)
    task_id, thread_id = await _task(api)
    provider.fail(AGENT_TASK)

    await _run_next(
        agent, task_id, _collaborators(agent, _Firecrawl(ScrapedPage(url=URL, html=PAGE)), priced)
    )

    [run, _] = await _runs(agent, task_id)
    assert run.surfaced is True
    assert run.result_ref is not None and "midterm moves to week nine" in run.result_ref
    assert await _thread_messages(agent, thread_id) == []


# ---------------------------------------------------------------------- deadline prep ---


async def test_a_deadline_prep_increment_is_written_into_the_thread_and_settled(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    provider: Provider,
) -> None:
    await _student(api, identity, subscribe)
    task_id, thread_id = await _task(
        api,
        kind=TaskKind.DEADLINE_PREP.value,
        instruction="my statistics final",
        rrule="FREQ=DAILY;BYHOUR=18;BYMINUTE=0",
        monitoring_target_url=None,
        deadline_at=(datetime.now(UTC) + timedelta(days=10)).isoformat(),
    )
    provider.say(AGENT_TASK, answer("Tonight: five practice questions on hypothesis tests."))

    assert await _run_next(agent, task_id, _collaborators(agent)) == "ok"

    [message] = await _thread_messages(agent, thread_id)
    assert message.content.startswith("Tonight")
    [run, following] = await _runs(agent, task_id)
    assert run.surfaced is True
    assert run.result_ref == str(message.id)
    assert run.credits_settled is not None
    assert following.status is TaskRunStatus.RUNNING
    [request] = provider.bodies(AGENT_TASK)
    assert "my statistics final" in request["messages"][-1]["content"]


async def test_a_failed_deadline_prep_call_is_recorded_and_surfaces_nothing(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    provider: Provider,
) -> None:
    user_id = await _student(api, identity, subscribe)
    task_id, thread_id = await _task(
        api,
        kind=TaskKind.DEADLINE_PREP.value,
        instruction="my statistics final",
        schedule_kind=ScheduleKind.DEADLINE.value,
        rrule=None,
        monitoring_target_url=None,
        deadline_at=(datetime.now(UTC) + timedelta(days=10)).isoformat(),
    )
    provider.fail(AGENT_TASK)

    assert await _run_next(agent, task_id, _collaborators(agent)) == "ok"

    [run] = await _runs(agent, task_id)
    assert run.status is TaskRunStatus.SUCCEEDED
    assert run.surfaced is False
    assert await _thread_messages(agent, thread_id) == []
    assert await _notifications(agent, user_id) == []
    # A one-shot deadline schedule has no further occurrence.
    assert (await _task_row(agent, task_id)).status is TaskStatus.COMPLETED


# ------------------------------------------------------------------ parallel research ---


async def test_a_parallel_research_occurrence_launches_a_real_deep_research_run(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§14.1 item 3, charged as the Deep Research it is rather than as a light task."""
    await _student(api, identity, subscribe)
    task_id, thread_id = await _task(
        api,
        kind=TaskKind.PARALLEL_RESEARCH.value,
        instruction="Compare three theories of motivation",
        monitoring_target_url=None,
    )

    assert await _run_next(agent, task_id, _collaborators(agent)) == "ok"

    [run, _] = await _runs(agent, task_id)
    assert run.result_ref is not None
    async with agent.database.session() as session:
        research = await session.get(DeepResearchRun, uuid.UUID(run.result_ref))
        assert research is not None
        assert research.thread_id == thread_id
        assert research.query == "Compare three theories of motivation"


async def test_an_internal_failure_is_recorded_and_counted_rather_than_raised(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A failed occurrence must not stop the schedule: it is recorded, counted towards
    §14.3's self-pause, and the next occurrence is still booked."""
    await _student(api, identity, subscribe)
    task_id, _ = await _task(api)

    class _Broken(_Firecrawl):
        async def scrape(self, url: str, *, track_changes: bool = False) -> ScrapedPage | None:
            raise RuntimeError("an unexpected failure inside the check")

    assert await _run_next(agent, task_id, _collaborators(agent, _Broken(None))) == "failed"

    [run, following] = await _runs(agent, task_id)
    assert run.status is TaskRunStatus.FAILED
    assert run.failure_reason == "An internal error stopped this run."
    assert following.status is TaskRunStatus.RUNNING
    assert (await _task_row(agent, task_id)).consecutive_failures == 1


async def test_a_redelivered_or_orphaned_job_does_nothing(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _student(api, identity, subscribe)
    task_id, _ = await _task(api)
    collaborators = _collaborators(agent, _Firecrawl(None))
    run_id = await _pending_run(agent, task_id)
    await tasks.run_scheduled_task(_ctx(collaborators), str(run_id))

    assert await tasks.run_scheduled_task(_ctx(collaborators), str(run_id)) == "already_handled"
    assert (
        await tasks.run_scheduled_task(_ctx(collaborators), str(uuid.uuid4())) == "already_handled"
    )


# --------------------------------------------------------------------------- skills ---


async def _skill(runtime: AgentRuntime, user_id: uuid.UUID, *, status: SkillStatus) -> uuid.UUID:
    async with runtime.database.session() as session:
        skill = Skill(
            owner_user_id=user_id,
            provenance=SkillProvenance.USER_CREATED,
            name="Exam Cram",
            description="Dense revision notes.",
            body="Write it as a one-page revision sheet.",
            status=status,
        )
        session.add(skill)
        await session.flush()
        return skill.id


async def test_a_tasks_skill_prefaces_its_instruction_exactly_as_a_turn_invokes_one(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    provider: Provider,
) -> None:
    """The regression: `skill_id` was stored and never read, so a task created with a skill
    ran as if it had none. It is now folded in as `chat/turn.py` folds a turn's (§15.2) —
    ordinary user-role content ahead of the student's own words, and nothing else: the
    request offers no tools and adds no message because a skill is active."""
    user_id = await _student(api, identity, subscribe)
    skill_id = await _skill(agent, user_id, status=SkillStatus.ACTIVE)
    task_id, _ = await _task(
        api,
        kind=TaskKind.DEADLINE_PREP.value,
        instruction="my statistics final",
        rrule="FREQ=DAILY;BYHOUR=18;BYMINUTE=0",
        monitoring_target_url=None,
        deadline_at=(datetime.now(UTC) + timedelta(days=10)).isoformat(),
        skill_id=str(skill_id),
    )
    provider.say(AGENT_TASK, answer("A revision sheet."))

    await _run_next(agent, task_id, _collaborators(agent))

    [request] = provider.bodies(AGENT_TASK)
    content = request["messages"][-1]["content"]
    assert "Write it as a one-page revision sheet.\n\nThe student is preparing for" in content
    assert len(request["messages"]) == 2
    assert "tools" not in request


async def test_a_monitoring_digest_and_a_research_query_carry_the_skill_too(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    provider: Provider,
    priced: CreditService,
) -> None:
    user_id = await _student(api, identity, subscribe)
    skill_id = await _skill(agent, user_id, status=SkillStatus.ACTIVE)
    monitoring_id, _ = await _task(api, skill_id=str(skill_id))
    research_id, _ = await _task(
        api,
        kind=TaskKind.PARALLEL_RESEARCH.value,
        instruction="Compare three theories of motivation",
        monitoring_target_url=None,
        skill_id=str(skill_id),
    )
    provider.say(AGENT_TASK, answer("A digest."))

    await _run_next(
        agent,
        monitoring_id,
        _collaborators(agent, _Firecrawl(ScrapedPage(url=URL, html=PAGE)), priced),
    )
    await _run_next(agent, research_id, _collaborators(agent))

    [digest] = provider.bodies(AGENT_TASK)
    assert digest["messages"][-1]["content"].startswith("Write it as a one-page revision sheet.")
    [run, _] = await _runs(agent, research_id)
    async with agent.database.session() as session:
        research = await session.get(DeepResearchRun, uuid.UUID(str(run.result_ref)))
        assert research is not None
        assert research.query == (
            "Write it as a one-page revision sheet.\n\nCompare three theories of motivation"
        )


async def test_a_skill_switched_off_after_the_task_was_made_is_simply_not_applied(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    provider: Provider,
) -> None:
    """Switching a skill off is the instruction to stop using it; the task runs on its own
    instruction, as one created without a skill does."""
    user_id = await _student(api, identity, subscribe)
    skill_id = await _skill(agent, user_id, status=SkillStatus.ACTIVE)
    task_id, _ = await _task(
        api,
        kind=TaskKind.DEADLINE_PREP.value,
        instruction="my statistics final",
        rrule="FREQ=DAILY;BYHOUR=18;BYMINUTE=0",
        monitoring_target_url=None,
        deadline_at=(datetime.now(UTC) + timedelta(days=10)).isoformat(),
        skill_id=str(skill_id),
    )
    async with agent.database.session() as session:
        skill = await session.get(Skill, skill_id)
        assert skill is not None
        skill.status = SkillStatus.DORMANT
    provider.say(AGENT_TASK, answer("A plan."))

    await _run_next(agent, task_id, _collaborators(agent))

    [request] = provider.bodies(AGENT_TASK)
    assert "revision sheet" not in json.dumps(request)
