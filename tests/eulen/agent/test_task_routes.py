"""Standing agent tasks over the wire (§14.1, §14.2).

**The schedule and the run share one id** (`eulen/agent/tasks.py`): creating a task opens
a `task_runs` row and the `due_work` row the dispatcher claims, under the same id, so the job
ARQ runs can find its task after the dispatcher has already deleted the work row. Pausing and
cancelling withdraw the pending work; resuming schedules a fresh occurrence from now.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import event, func, select
from sqlalchemy.engine import Connection

from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.agent import tasks
from eulen.agent.models import (
    ScheduledTask,
    ScheduleKind,
    TaskKind,
    TaskRun,
    TaskRunFailure,
    TaskRunStatus,
    TaskStatus,
)
from eulen.agent.runtime import AgentRuntime
from eulen.agent.tasks import RUN_SCHEDULED_TASK
from eulen.chat.models import Thread
from eulen.data.scheduling import DueWork
from eulen.knowledge.external.firecrawl import FirecrawlClient
from eulen.services.pagination import NEXT_CURSOR_HEADER
from tests.conftest import StubIdentityProvider, bearer, catalogue_course, until_waiting_on_a_lock
from tests.eulen.agent.conftest import (
    Provider,
    RecordingQueue,
    install,
    open_thread,
    signed_in,
    signed_in_fresh,
)

Subscribe = Callable[..., Awaitable[Subscription]]

TOKEN = "planner"
OTHER = "someone-else"
AMMAN = "Asia/Amman"


async def _escape(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> uuid.UUID:
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(user_id, Tier.MAX)
    return user_id


def _monitoring(thread_id: uuid.UUID, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "thread_id": str(thread_id),
        "kind": TaskKind.RECURRING_MONITORING.value,
        "instruction": "Tell me when the syllabus changes",
        "schedule_kind": ScheduleKind.RECURRING.value,
        "timezone": AMMAN,
        "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        "monitoring_target_url": "https://example.edu/syllabus",
    }
    body.update(overrides)
    return body


async def _create(api: httpx2.AsyncClient, body: dict[str, Any]) -> httpx2.Response:
    return await api.post("/v1/tasks", json=body, headers=bearer(TOKEN))


async def _pending(runtime: AgentRuntime, task_id: uuid.UUID) -> list[DueWork]:
    """The `due_work` rows still waiting for this task's runs."""
    async with runtime.database.session() as session:
        runs = await session.execute(select(TaskRun.id).where(TaskRun.task_id == task_id))
        ids = [run_id for (run_id,) in runs.all()]
        found = await session.execute(select(DueWork).where(DueWork.id.in_(ids)))
        return list(found.scalars().all())


async def test_a_task_is_scheduled_with_its_run_and_its_work_sharing_one_id(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)

    created = await _create(api, _monitoring(thread_id))

    assert created.status_code == status.HTTP_200_OK, created.text
    task = created.json()
    assert task["status"] == TaskStatus.ACTIVE.value
    assert task["timezone"] == AMMAN
    next_run = datetime.fromisoformat(task["next_run_at"])
    assert next_run > datetime.now(UTC)

    [work] = await _pending(agent, uuid.UUID(task["id"]))
    async with agent.database.session() as session:
        run = await session.get(TaskRun, work.id)
        assert run is not None
        assert run.status is TaskRunStatus.RUNNING
        assert run.scheduled_instant == next_run
        # A run that has not happened has charged nothing yet, absent rather than zero.
        assert run.credits_settled is None
    assert work.kind == RUN_SCHEDULED_TASK
    assert work.next_run_at == next_run

    # The occurrence booked and not yet started is not history: the task's `next_run_at` says
    # when it is due, and the run history lists only what has run or is running.
    runs = await api.get(f"/v1/tasks/{task['id']}/runs", headers=bearer(TOKEN))
    assert runs.status_code == status.HTTP_200_OK
    assert runs.json() == []

    listed = await api.get("/v1/tasks", headers=bearer(TOKEN))
    assert [entry["id"] for entry in listed.json()] == [task["id"]]


async def test_a_monitoring_task_names_what_one_check_costs_when_it_can_run_one(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§18.8: a standing charge names its cost before it is committed. The figure is the
    ceiling for a page that needs the hosted fetch; a deployment without one promises exactly
    what it can deliver — pages the cheap rung reads, for nothing — and a task that is not
    monitoring has no check to price."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    prep = _monitoring(
        thread_id,
        kind=TaskKind.DEADLINE_PREP.value,
        monitoring_target_url=None,
        deadline_at=(datetime.now(UTC) + timedelta(days=10)).isoformat(),
    )

    without_fetch = await _create(api, _monitoring(thread_id))
    monkeypatch.setattr(FirecrawlClient, "is_configured", property(lambda self: True))
    with_fetch = await _create(api, _monitoring(thread_id))
    preparation = await _create(api, prep)
    listed = await api.get("/v1/tasks", headers=bearer(TOKEN))

    assert Decimal(without_fetch.json()["check_credits"]) == 0
    expected = agent.credits.vendor_credits(Vendor.FIRECRAWL, 1, datetime.now(UTC))
    assert Decimal(with_fetch.json()["check_credits"]) == expected > 0
    assert preparation.json()["check_credits"] is None
    by_id = {entry["id"]: entry["check_credits"] for entry in listed.json()}
    assert by_id[with_fetch.json()["id"]] == with_fetch.json()["check_credits"]


@pytest.mark.parametrize(
    ("overrides", "reason", "code"),
    [
        ({"monitoring_target_url": None}, "target URL", "monitoring_url_required"),
        (
            {"monitoring_target_url": "ftp://example.edu/syllabus"},
            "public web page",
            "monitoring_url_not_public",
        ),
        ({"rrule": None}, "recurrence rule", "recurrence_required"),
        (
            {
                "kind": TaskKind.DEADLINE_PREP.value,
                "schedule_kind": ScheduleKind.DEADLINE.value,
                "rrule": None,
                "deadline_at": None,
            },
            "deadline",
            "deadline_required",
        ),
        (
            {
                "kind": TaskKind.DEADLINE_PREP.value,
                "schedule_kind": ScheduleKind.DEADLINE.value,
                "rrule": None,
                "deadline_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
            },
            "no future occurrence",
            "no_future_occurrence",
        ),
    ],
)
async def test_a_task_that_cannot_run_is_refused_with_the_reason(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    overrides: dict[str, Any],
    reason: str,
    code: str,
) -> None:
    """Every refusal carries a stable `details.code` a client words, beside the English
    `details.reason` (frontend-driven enhancement, 2026-12-09)."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)

    response = await _create(api, _monitoring(thread_id, **overrides))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    details = response.json()["error"]["details"]
    assert reason in details["reason"]
    assert details["code"] == code


@pytest.mark.parametrize(
    ("overrides", "reason", "code"),
    [
        ({"timezone": "Mars/Olympus_Mons"}, "IANA", "timezone_invalid"),
        ({"rrule": "EVERY SO OFTEN"}, "could not be parsed", "recurrence_invalid"),
        ({"rrule": "FREQ=MINUTELY;INTERVAL=1"}, "floor", "recurrence_too_dense"),
        (
            {"rrule": "FREQ=DAILY;BYMINUTE=0,10,20,30,31"},
            "at least five minutes apart",
            "recurrence_too_dense",
        ),
        (
            {
                "kind": TaskKind.DEADLINE_PREP.value,
                "schedule_kind": ScheduleKind.DEADLINE.value,
                "rrule": None,
                "monitoring_target_url": None,
                "timezone": "America/New_York",
                "deadline_at": "2027-03-14T02:30:00",
            },
            "does not exist in America/New_York",
            "local_time_nonexistent",
        ),
        (
            {
                "kind": TaskKind.DEADLINE_PREP.value,
                "schedule_kind": ScheduleKind.DEADLINE.value,
                "rrule": None,
                "monitoring_target_url": None,
                "deadline_at": "0001-01-01T00:00:00",
            },
            "a deadline within the years",
            "no_future_occurrence",
        ),
    ],
)
async def test_a_schedule_breaking_a_stated_rule_is_a_validation_refusal_not_a_500(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    overrides: dict[str, Any],
    reason: str,
    code: str,
) -> None:
    """§14.2's rules — an explicit, real timezone; a parseable rule; the five-minute floor —
    raised their own errors, which the route never caught: each was a `500`."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)

    response = await _create(api, _monitoring(thread_id, **overrides))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    details = response.json()["error"]["details"]
    assert reason in details["reason"]
    assert details["code"] == code


@pytest.mark.parametrize(
    ("rrule", "reason", "code"),
    [
        (
            "FREQ=MINUTELY;INTERVAL=5;BYMONTH=2;BYMONTHDAY=30",
            "no occurrence in the next 8 years",
            "no_future_occurrence",
        ),
        (
            "FREQ=WEEKLY;BYDAY=MO;BYSETPOS=2",
            "no occurrence in the next 8 years",
            "no_future_occurrence",
        ),
        # A daily lattice never leaves the hour it starts in, the hour the task is made in:
        # `{away}` is filled with the hour twelve from now in Amman, so no time of day the
        # suite runs at can make the rule reachable (at 03:00 Amman a fixed `BYHOUR=3` was).
        (
            "FREQ=MINUTELY;INTERVAL=1440;BYHOUR={away}",
            "produces no occurrence",
            "recurrence_invalid",
        ),
        # Refused by the request schema's own bound before the scheduler sees it, so it is
        # FastAPI's validation error and carries no refusal code.
        (
            "FREQ=DAILY;BYHOUR=9;BYMINUTE=" + ",".join(["0"] * 300),
            "at most 512 characters",
            None,
        ),
    ],
)
async def test_a_rule_with_no_near_occurrence_is_refused_promptly_and_off_the_loop(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    monkeypatch: pytest.MonkeyPatch,
    rrule: str,
    reason: str,
    code: str | None,
) -> None:
    """BLK-6: a rule no date satisfies walked every day to year 9999 — over 45 seconds on the
    request's own event loop. The walk now ends `HORIZON_YEARS` out, a rule `dateutil` finds
    empty only mid-walk is a refusal rather than a `500`, an over-long rule is refused by its
    length, and the proof and walk run on a worker thread."""
    rrule = rrule.replace("{away}", str((datetime.now(ZoneInfo(AMMAN)).hour + 12) % 24))
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    loop_thread = threading.get_ident()
    walked_on: list[int] = []
    exact = tasks._recurrence_after

    def recording(*arguments: Any, **keywords: Any) -> datetime | None:
        walked_on.append(threading.get_ident())
        return exact(*arguments, **keywords)

    monkeypatch.setattr(tasks, "_recurrence_after", recording)

    started = time.perf_counter()
    response = await _create(api, _monitoring(thread_id, rrule=rrule))
    elapsed = time.perf_counter() - started

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert reason in json.dumps(response.json())
    if code is not None:
        assert response.json()["error"]["details"]["code"] == code
    # The walk this guards against took over 45 s. The bound is that regression's scale, not a race
    # with a shared runner's load, which once held even the schema's own refusal here to 2.1 s
    # (run 50692334453); that the walk stays off the event loop is checked exactly, below.
    assert elapsed < 10.0, f"refused after {elapsed:.2f}s"
    assert loop_thread not in walked_on


async def test_a_deadline_the_clocks_skip_is_refused_and_one_they_repeat_takes_the_earlier_instant(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
) -> None:
    """§14.2: a spring-forward gap is rejected -- nothing is stored for 02:30 that was
    silently moved to 03:30 -- while a fall-back overlap resolves to the earlier instant."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    deadline = _monitoring(
        thread_id,
        kind=TaskKind.DEADLINE_PREP.value,
        schedule_kind=ScheduleKind.DEADLINE.value,
        rrule=None,
        monitoring_target_url=None,
        timezone="America/New_York",
    )

    skipped = await _create(api, {**deadline, "deadline_at": "2037-03-08T02:30:00"})
    repeated = await _create(api, {**deadline, "deadline_at": "2037-11-01T01:30:00"})

    assert skipped.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert repeated.status_code == status.HTTP_200_OK, repeated.text
    assert datetime.fromisoformat(repeated.json()["deadline_at"]) == datetime(
        2037, 11, 1, 5, 30, tzinfo=UTC
    )
    listed = await api.get("/v1/tasks", headers=bearer(TOKEN))
    assert [entry["id"] for entry in listed.json()] == [repeated.json()["id"]]


async def test_agent_tasks_are_max_only(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
    thread_id = await open_thread(api, TOKEN)

    response = await _create(api, _monitoring(thread_id))

    assert response.status_code == status.HTTP_403_FORBIDDEN


async def test_a_task_hands_off_only_from_the_callers_own_thread(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await signed_in(api, identity, OTHER)
    theirs = await open_thread(api, OTHER)
    await _escape(api, identity, subscribe)

    response = await _create(api, _monitoring(theirs))

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_a_task_keeps_the_skills_it_was_given(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Eulen's skills are every plan's (§32.112): a task names any of them by identifier, and the
    task and its response carry them (§15.6)."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)

    response = await _create(api, _monitoring(thread_id, skills=["ieee"]))

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json()["skills"] == ["ieee"]
    async with agent.database.session() as session:
        task = await session.get(ScheduledTask, uuid.UUID(response.json()["id"]))
        assert task is not None
        assert task.skills == ["ieee"]


async def test_a_task_naming_an_unknown_skill_or_two_of_one_category_is_refused(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The one rule every request is held to (§15.6): an identifier the library does not have, and
    two skills of one category, are typed `422`s — and nothing is created."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)

    unknown = await _create(api, _monitoring(thread_id, skills=["vancouver"]))
    chat_only = await _create(api, _monitoring(thread_id, skills=["teach-back"]))
    conflict = await _create(api, _monitoring(thread_id, skills=["apa", "mla"]))

    assert unknown.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert unknown.json()["error"]["code"] == "unknown_skill"
    assert unknown.json()["error"]["details"] == {"skills": ["vancouver"]}
    assert chat_only.json()["error"]["code"] == "unknown_skill"
    assert conflict.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert conflict.json()["error"]["code"] == "skill_conflict"
    assert conflict.json()["error"]["details"] == {
        "category": "citation_style",
        "skills": ["apa", "mla"],
    }
    listed = await api.get("/v1/tasks", headers=bearer(TOKEN))
    assert listed.json() == []


async def test_pause_withdraws_the_pending_run_and_resume_schedules_a_fresh_one(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = uuid.UUID((await _create(api, _monitoring(thread_id))).json()["id"])
    path = f"/v1/tasks/{task_id}"

    # A task that paused itself for repeated failures (§14.3). Resuming is the student saying
    # "try again", so it clears the count — left where the self-pause put it, the very next
    # single failure paused the task again immediately (§14.5).
    async with agent.database.session() as session:
        from eulen.agent.models import ScheduledTask

        row = await session.get(ScheduledTask, task_id)
        assert row is not None
        row.consecutive_failures = agent.settings.monitoring_max_consecutive_failures

    paused = await api.patch(path, params={"action": "pause"}, headers=bearer(TOKEN))
    assert paused.json()["status"] == TaskStatus.PAUSED.value
    assert await _pending(agent, task_id) == []

    resumed = await api.patch(path, params={"action": "resume"}, headers=bearer(TOKEN))
    assert resumed.json()["status"] == TaskStatus.ACTIVE.value
    assert resumed.json()["consecutive_failures"] == 0
    assert len(await _pending(agent, task_id)) == 1

    # Resuming a task that is not paused changes nothing.
    again = await api.patch(path, params={"action": "resume"}, headers=bearer(TOKEN))
    assert again.json()["status"] == TaskStatus.ACTIVE.value
    assert len(await _pending(agent, task_id)) == 1

    cancelled = await api.patch(path, params={"action": "cancel"}, headers=bearer(TOKEN))
    assert cancelled.json()["status"] == TaskStatus.CANCELLED.value
    assert await _pending(agent, task_id) == []


async def test_a_deadline_task_resumed_after_its_deadline_completes(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Nothing is left to prepare for, so there is nothing to schedule (§14.1)."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    deadline = datetime.now(UTC) + timedelta(days=2)
    task_id = (
        await _create(
            api,
            _monitoring(
                thread_id,
                kind=TaskKind.DEADLINE_PREP.value,
                schedule_kind=ScheduleKind.DEADLINE.value,
                rrule=None,
                monitoring_target_url=None,
                deadline_at=deadline.isoformat(),
            ),
        )
    ).json()["id"]
    await api.patch(f"/v1/tasks/{task_id}", params={"action": "pause"}, headers=bearer(TOKEN))
    async with agent.database.session() as session:
        from eulen.agent.models import ScheduledTask

        task = await session.get(ScheduledTask, uuid.UUID(task_id))
        assert task is not None
        task.deadline_at = datetime.now(UTC) - timedelta(minutes=1)

    resumed = await api.patch(
        f"/v1/tasks/{task_id}", params={"action": "resume"}, headers=bearer(TOKEN)
    )

    assert resumed.json()["status"] == TaskStatus.COMPLETED.value


async def test_delete_cancels_the_task_and_withdraws_what_never_ran(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The task stays, as a cancelled task the student can still see. The occurrence that
    was only ever scheduled is withdrawn with its work row: it is not history, nothing ran,
    and a run left "running" forever would be a record of something that never happened."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = (await _create(api, _monitoring(thread_id))).json()["id"]

    deleted = await api.delete(f"/v1/tasks/{task_id}", headers=bearer(TOKEN))

    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    [task] = (await api.get("/v1/tasks", headers=bearer(TOKEN))).json()
    assert task["status"] == TaskStatus.CANCELLED.value
    runs = await api.get(f"/v1/tasks/{task_id}/runs", headers=bearer(TOKEN))
    assert runs.json() == []
    assert await _pending(agent, uuid.UUID(task_id)) == []


async def test_another_students_task_is_not_found_everywhere(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = (await _create(api, _monitoring(thread_id))).json()["id"]
    other_id = await signed_in(api, identity, OTHER)
    await subscribe(other_id, Tier.MAX)

    patch = await api.patch(
        f"/v1/tasks/{task_id}", params={"action": "pause"}, headers=bearer(OTHER)
    )
    delete = await api.delete(f"/v1/tasks/{task_id}", headers=bearer(OTHER))
    runs = await api.get(f"/v1/tasks/{task_id}/runs", headers=bearer(OTHER))
    listed = await api.get("/v1/tasks", headers=bearer(OTHER))

    assert patch.status_code == status.HTTP_404_NOT_FOUND
    assert delete.status_code == status.HTTP_404_NOT_FOUND
    assert runs.status_code == status.HTTP_404_NOT_FOUND
    assert listed.json() == []


async def test_an_unknown_action_is_refused_by_the_schema(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = (await _create(api, _monitoring(thread_id))).json()["id"]

    response = await api.patch(
        f"/v1/tasks/{task_id}", params={"action": "delete"}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# ---------------------------------------------------------- the preparation lead (§14.1) ---


def _one_shot(thread_id: uuid.UUID, deadline: datetime, **overrides: Any) -> dict[str, Any]:
    return _monitoring(
        thread_id,
        kind=TaskKind.DEADLINE_PREP.value,
        schedule_kind=ScheduleKind.DEADLINE.value,
        rrule=None,
        monitoring_target_url=None,
        deadline_at=deadline.isoformat(),
        **overrides,
    )


async def test_a_one_shot_deadline_starts_preparing_a_week_before_by_default(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§14.1 (founder, 2026-10-13): a one-shot deadline prepares *before* the deadline, not at
    it. A student who chooses nothing gets a week's preparation, in three runs (§32.134); the
    other work a deadline is set for still runs once, a day before."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    deadline = datetime.now(UTC) + timedelta(days=10)

    created = await _create(api, _one_shot(thread_id, deadline))

    assert created.status_code == status.HTTP_200_OK, created.text
    task = created.json()
    assert task["prepare_before_minutes"] == 7 * 24 * 60
    assert datetime.fromisoformat(task["next_run_at"]) == deadline - timedelta(days=7)
    assert _upcoming(task) == [deadline - timedelta(days=days) for days in (7, 3, 1)]

    research = await _create(
        api, {**_one_shot(thread_id, deadline), "kind": TaskKind.PARALLEL_RESEARCH.value}
    )
    assert research.json()["prepare_before_minutes"] == 24 * 60
    assert _upcoming(research.json()) == [deadline - timedelta(days=1)]


def _upcoming(task: dict[str, Any]) -> list[datetime]:
    return [datetime.fromisoformat(instant) for instant in task["upcoming_runs"]]


async def _mark_started(agent: AgentRuntime, task_id: str) -> None:
    """The task's pending occurrence has begun, as `run_scheduled_task` marks one first."""
    async with agent.database.session() as session:
        run = await session.scalar(
            select(TaskRun).where(
                TaskRun.task_id == uuid.UUID(task_id), TaskRun.started_at.is_(None)
            )
        )
        assert run is not None
        run.started_at = datetime.now(UTC)
        run.finished_at = datetime.now(UTC)
        run.status = TaskRunStatus.SUCCEEDED


async def test_a_late_start_runs_now_and_then_at_the_rungs_still_ahead(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    before = datetime.now(UTC)
    deadline = before + timedelta(days=5)

    task = (await _create(api, _one_shot(thread_id, deadline))).json()

    now, *later = _upcoming(task)
    assert before <= now <= datetime.now(UTC)
    assert later == [deadline - timedelta(days=3), deadline - timedelta(days=1)]
    [work] = await _pending(agent, uuid.UUID(task["id"]))
    assert work.next_run_at == now


async def test_a_resumed_preparation_repeats_no_run_that_began(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Paused after its late start ran, it goes on from the next rung; paused before anything ran,
    it starts at once again."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    deadline = datetime.now(UTC) + timedelta(days=5)
    task_id = (await _create(api, _one_shot(thread_id, deadline))).json()["id"]
    path = f"/v1/tasks/{task_id}"

    paused = await api.patch(path, params={"action": "pause"}, headers=bearer(TOKEN))
    assert paused.json()["upcoming_runs"] == []
    unstarted = await api.patch(path, params={"action": "resume"}, headers=bearer(TOKEN))
    assert _upcoming(unstarted.json())[0] <= datetime.now(UTC)

    await _mark_started(agent, task_id)
    await api.patch(path, params={"action": "pause"}, headers=bearer(TOKEN))
    resumed = await api.patch(path, params={"action": "resume"}, headers=bearer(TOKEN))

    assert _upcoming(resumed.json()) == [
        deadline - timedelta(days=3),
        deadline - timedelta(days=1),
    ]


async def test_an_edit_recounts_the_preparations_from_the_new_deadline(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    deadline = datetime.now(UTC) + timedelta(days=5)
    task_id = (await _create(api, _one_shot(thread_id, deadline))).json()["id"]
    await _mark_started(agent, task_id)

    # Later: the rungs of the new date, and no second start.
    later = deadline + timedelta(days=1)
    moved = await _move_deadline(api, task_id, later)
    assert _upcoming(moved) == [later - timedelta(days=3), later - timedelta(days=1)]
    # Tomorrow, with every rung behind it: a new date to prepare for, so it is prepared for now.
    [now] = _upcoming(await _move_deadline(api, task_id, datetime.now(UTC) + timedelta(hours=20)))
    assert now <= datetime.now(UTC)


async def _move_deadline(
    api: httpx2.AsyncClient, task_id: str, to: datetime, **changes: Any
) -> dict[str, Any]:
    edited = await api.put(
        f"/v1/tasks/{task_id}",
        json={
            "instruction": "my physics final",
            "schedule_kind": ScheduleKind.DEADLINE.value,
            "timezone": AMMAN,
            "deadline_at": to.isoformat(),
            **changes,
        },
        headers=bearer(TOKEN),
    )
    assert edited.status_code == status.HTTP_200_OK, edited.text
    body: dict[str, Any] = edited.json()
    return body


async def test_a_deadline_moved_while_its_task_was_paused_is_prepared_for_on_resume(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The edit of a paused task books nothing, so the new date is the resume's to prepare for."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    deadline = datetime.now(UTC) + timedelta(days=5)
    task_id = (await _create(api, _one_shot(thread_id, deadline))).json()["id"]
    await _mark_started(agent, task_id)
    path = f"/v1/tasks/{task_id}"
    await api.patch(path, params={"action": "pause"}, headers=bearer(TOKEN))
    await _move_deadline(api, task_id, datetime.now(UTC) + timedelta(hours=20))

    resumed = await api.patch(path, params={"action": "resume"}, headers=bearer(TOKEN))

    [now] = _upcoming(resumed.json())
    assert now <= datetime.now(UTC)


async def test_an_edit_that_moves_no_date_starts_no_preparation_on_resume(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A new lead and a new zone for the same exam. Resumed with every preparation behind it,
    the task has done its work: another would be paid for again, for a date prepared for."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    deadline = datetime.now(UTC) + timedelta(days=5)
    task_id = (await _create(api, _one_shot(thread_id, deadline))).json()["id"]
    await _mark_started(agent, task_id)
    await api.patch(f"/v1/tasks/{task_id}", params={"action": "pause"}, headers=bearer(TOKEN))
    await _move_deadline(
        api, task_id, deadline, prepare_before="three_days", timezone="Europe/Berlin"
    )

    async with agent.database.session() as session:
        task = await session.get(ScheduledTask, uuid.UUID(task_id))
        assert task is not None
        await tasks.resume(session, task, now=deadline - timedelta(hours=12))
        assert task.status is TaskStatus.COMPLETED


async def test_each_lead_preset_moves_the_preparation_by_its_own_amount(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Every preset maps to its lead in minutes, and `at_deadline` is the explicit zero — the
    one value that prepares on the day."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    deadline = datetime.now(UTC) + timedelta(days=10)
    presets = {
        "at_deadline": 0,
        "one_hour": 60,
        "one_day": 1440,
        "three_days": 3 * 24 * 60,
        "one_week": 7 * 24 * 60,
    }

    for preset, minutes in presets.items():
        created = await _create(api, _one_shot(thread_id, deadline, prepare_before=preset))
        assert created.status_code == status.HTTP_200_OK, created.text
        task = created.json()
        assert task["prepare_before_minutes"] == minutes
        rungs = [minutes, *(rung for rung in (3 * 24 * 60, 24 * 60) if rung < minutes)]
        assert _upcoming(task) == [deadline - timedelta(minutes=rung) for rung in rungs]
        assert datetime.fromisoformat(task["next_run_at"]) == deadline - timedelta(minutes=minutes)


async def test_a_deadline_closer_than_its_lead_is_refused_by_name(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Work that runs once has no future instant to run at when its deadline is sooner than its
    lead, so it is refused naming what to move rather than a bare "no future occurrence".
    Preparation starts late instead (the test of a late start, above)."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    deadline = datetime.now(UTC) + timedelta(hours=2)

    refused = await _create(
        api,
        {
            **_one_shot(thread_id, deadline, prepare_before="one_day"),
            "kind": TaskKind.PARALLEL_RESEARCH.value,
        },
    )

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert "preparation lead" in refused.json()["error"]["details"]["reason"]
    assert refused.json()["error"]["details"]["code"] == "lead_exceeds_deadline"


# ------------------------------------- frontend-driven enhancements (2026-12-09) ---


async def test_a_task_beyond_the_accounts_limit_is_refused_with_its_code(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    provider: Provider,
    queue: RecordingQueue,
    agent: AgentRuntime,
) -> None:
    """The limit counts active and paused tasks, and its refusal names itself
    (`task_limit_reached`); `GET /v1/capabilities/tasks` reports the same count beforehand."""
    install(
        api_app,
        provider,
        queue=queue,
        settings=agent.settings.model_copy(update={"agent_tasks_max_per_user": 1}),
    )
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    first = await _create(api, _monitoring(thread_id))
    await api.patch(
        f"/v1/tasks/{first.json()['id']}", params={"action": "pause"}, headers=bearer(TOKEN)
    )

    refused = await _create(api, _monitoring(thread_id))
    capabilities = await api.get("/v1/capabilities/tasks", headers=bearer(TOKEN))

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert refused.json()["error"]["details"]["code"] == "task_limit_reached"
    assert capabilities.json()["max_standing"] == 1
    assert capabilities.json()["standing"] == 1


async def test_the_task_capabilities_answer_every_account_and_name_a_checks_cost(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not tier-gated: a Plus student sees the limit and the cost a Max student would — whether
    the plan includes tasks is `GET /v1/capabilities`' entitlement. The cost is the figure a
    monitoring task's own `check_credits` carries, `0` where there is no hosted fetch."""
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)

    without_fetch = await api.get("/v1/capabilities/tasks", headers=bearer(TOKEN))
    monkeypatch.setattr(FirecrawlClient, "is_configured", property(lambda self: True))
    with_fetch = await api.get("/v1/capabilities/tasks", headers=bearer(TOKEN))
    await subscribe(user_id, Tier.MAX)
    thread_id = await open_thread(api, TOKEN)
    task = await _create(api, _monitoring(thread_id))

    assert without_fetch.status_code == status.HTTP_200_OK
    assert without_fetch.json() == {
        "max_standing": agent.settings.agent_tasks_max_per_user,
        "standing": 0,
        "monitoring_check_credits": "0",
    }
    expected = agent.credits.vendor_credits(Vendor.FIRECRAWL, 1, datetime.now(UTC))
    assert Decimal(with_fetch.json()["monitoring_check_credits"]) == expected > 0
    assert Decimal(task.json()["check_credits"]) == expected
    after = await api.get("/v1/capabilities/tasks", headers=bearer(TOKEN))
    assert after.json()["standing"] == 1
    assert (await api.get("/v1/capabilities/tasks")).status_code == status.HTTP_401_UNAUTHORIZED


async def test_a_task_carries_its_thread_target_and_timeline(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)

    created = (await _create(api, _monitoring(thread_id))).json()
    read = await api.get(f"/v1/tasks/{created['id']}", headers=bearer(TOKEN))

    assert read.status_code == status.HTTP_200_OK
    assert read.json() == created
    assert created["thread_id"] == str(thread_id)
    assert created["monitoring_target_url"] == "https://example.edu/syllabus"
    assert created["last_run_at"] is None
    async with agent.database.session() as session:
        row = await session.get(ScheduledTask, uuid.UUID(created["id"]))
        assert row is not None
        assert datetime.fromisoformat(created["created_at"]) == row.created_at


async def test_a_task_given_no_thread_opens_a_private_one_named_after_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Every result has a place to be read: a task created without a thread opens one, in the
    same transaction, titled with the task's label — bounded as any title is, and recorded as
    Eulen's so the automatic titler never renames it."""
    user_id = await _escape(api, identity, subscribe)
    long_instruction = "Track the reading list for comparative politics " * 4
    body = _monitoring(uuid.uuid4(), instruction=long_instruction)
    del body["thread_id"]

    created = await _create(api, body)

    assert created.status_code == status.HTTP_200_OK, created.text
    thread_id = uuid.UUID(created.json()["thread_id"])
    async with agent.database.session() as session:
        thread = await session.get(Thread, thread_id)
        assert thread is not None
        assert thread.user_id == user_id
        assert thread.shared_thread_id is None
        assert thread.title_generated is True
        assert thread.title is not None
        assert len(thread.title) == 80
        assert thread.title.endswith("…")
        assert thread.title.startswith("Track the reading list for comparative politics")
    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    assert read.status_code == status.HTTP_200_OK


async def test_a_refused_task_opens_no_thread(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    user_id = await _escape(api, identity, subscribe)
    body = _monitoring(uuid.uuid4(), monitoring_target_url=None)
    del body["thread_id"]

    refused = await _create(api, body)

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    async with agent.database.session() as session:
        threads = await session.scalar(
            select(func.count()).select_from(Thread).where(Thread.user_id == user_id)
        )
    assert threads == 0


async def test_a_resent_create_with_the_same_idempotency_key_makes_one_task(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§26.3: a resend finds the task the first request made — and the thread it opened —
    rather than making a second; a different key is a different request."""
    user_id = await _escape(api, identity, subscribe)
    body = _monitoring(uuid.uuid4())
    del body["thread_id"]
    keyed = {**bearer(TOKEN), "Idempotency-Key": "create-once"}

    first = await api.post("/v1/tasks", json=body, headers=keyed)
    again = await api.post("/v1/tasks", json=body, headers=keyed)
    other = await api.post(
        "/v1/tasks", json=body, headers={**bearer(TOKEN), "Idempotency-Key": "another"}
    )

    assert first.status_code == again.status_code == other.status_code == status.HTTP_200_OK
    assert again.json() == first.json()
    assert other.json()["id"] != first.json()["id"]
    listed = await api.get("/v1/tasks", headers=bearer(TOKEN))
    assert len(listed.json()) == 2
    async with agent.database.session() as session:
        threads = await session.scalar(
            select(func.count()).select_from(Thread).where(Thread.user_id == user_id)
        )
        pending = await session.scalar(
            select(func.count())
            .select_from(TaskRun)
            .where(TaskRun.task_id == uuid.UUID(first.json()["id"]))
        )
    assert threads == 2
    assert pending == 1


async def test_a_blank_idempotency_key_names_no_request(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    body = _monitoring(await open_thread(api, TOKEN))
    blank = {**bearer(TOKEN), "Idempotency-Key": ""}

    first = await api.post("/v1/tasks", json=body, headers=blank)
    second = await api.post("/v1/tasks", json=body, headers=blank)

    assert first.status_code == second.status_code == status.HTTP_200_OK
    assert first.json()["id"] != second.json()["id"]


# ------------------------------------------------------------------------- run now ---


@pytest.mark.parametrize("kind", [TaskKind.DEADLINE_PREP, TaskKind.PARALLEL_RESEARCH])
async def test_a_one_shot_task_asked_to_run_now_is_due_at_once(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    kind: TaskKind,
) -> None:
    """Its one occurrence is due the moment it is created, so the dispatcher's next poll claims
    it; there is no deadline to require and no rule to follow."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    before = datetime.now(UTC)

    created = await _create(
        api,
        _monitoring(
            thread_id,
            kind=kind.value,
            schedule_kind=ScheduleKind.DEADLINE.value,
            rrule=None,
            monitoring_target_url=None,
            run_now=True,
        ),
    )

    assert created.status_code == status.HTTP_200_OK, created.text
    task = created.json()
    due = datetime.fromisoformat(task["next_run_at"])
    assert before <= due <= datetime.now(UTC)
    assert task["deadline_at"] is None
    [work] = await _pending(agent, uuid.UUID(task["id"]))
    assert work.next_run_at == due
    async with agent.database.session() as session:
        claimable = await session.scalar(
            select(func.count())
            .select_from(DueWork)
            .where(DueWork.id == work.id, DueWork.next_run_at <= datetime.now(UTC))
        )
    assert claimable == 1


async def test_a_run_now_task_paused_before_it_ran_is_due_at_once_when_resumed(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The pause withdrew its one occurrence before it started. With neither a rule nor a
    deadline it has no successor to compute, so a resume books that occurrence at once rather
    than completing a task whose work was never done."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = uuid.UUID(
        (
            await _create(
                api,
                _monitoring(
                    thread_id,
                    kind=TaskKind.PARALLEL_RESEARCH.value,
                    schedule_kind=ScheduleKind.DEADLINE.value,
                    rrule=None,
                    monitoring_target_url=None,
                    run_now=True,
                ),
            )
        ).json()["id"]
    )
    path = f"/v1/tasks/{task_id}"
    await api.patch(path, params={"action": "pause"}, headers=bearer(TOKEN))
    assert await _pending(agent, task_id) == []
    before = datetime.now(UTC)

    resumed = await api.patch(path, params={"action": "resume"}, headers=bearer(TOKEN))

    assert resumed.status_code == status.HTTP_200_OK, resumed.text
    assert resumed.json()["status"] == TaskStatus.ACTIVE.value
    due = datetime.fromisoformat(resumed.json()["next_run_at"])
    assert before <= due <= datetime.now(UTC)
    [work] = await _pending(agent, task_id)
    assert work.next_run_at == due


@pytest.mark.parametrize(
    "overrides",
    [
        # A page to watch is not work to do once.
        {},
        # A schedule of its own already says when it runs.
        {
            "kind": TaskKind.DEADLINE_PREP.value,
            "schedule_kind": ScheduleKind.DEADLINE.value,
            "rrule": None,
            "monitoring_target_url": None,
            "deadline_at": (datetime.now(UTC) + timedelta(days=3)).isoformat(),
        },
        {
            "kind": TaskKind.DEADLINE_PREP.value,
            "monitoring_target_url": None,
        },
        {
            "kind": TaskKind.PARALLEL_RESEARCH.value,
            "schedule_kind": ScheduleKind.DEADLINE.value,
            "monitoring_target_url": None,
        },
    ],
)
async def test_run_now_is_refused_for_anything_but_an_unscheduled_one_shot(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    overrides: dict[str, Any],
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)

    refused = await _create(api, _monitoring(thread_id, run_now=True, **overrides))

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert refused.json()["error"]["details"]["code"] == "run_now_not_allowed"
    assert (await api.get("/v1/tasks", headers=bearer(TOKEN))).json() == []


# ---------------------------------------------------------------------------- edit ---


def _edit(**overrides: Any) -> dict[str, Any]:
    body = _monitoring(uuid.uuid4(), **overrides)
    for fixed in ("thread_id", "kind"):
        body.pop(fixed)
    return body


async def _fingerprint(runtime: AgentRuntime, task_id: uuid.UUID, value: str | None) -> None:
    async with runtime.database.session() as session:
        row = await session.get(ScheduledTask, task_id)
        assert row is not None
        row.monitoring_fingerprint = value
        row.consecutive_failures = 2


async def _row(runtime: AgentRuntime, task_id: uuid.UUID) -> ScheduledTask:
    async with runtime.database.session() as session:
        row = await session.get(ScheduledTask, task_id)
        assert row is not None
        session.expunge(row)
        return row


async def test_editing_an_active_task_replaces_its_next_occurrence(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The unstarted occurrence is withdrawn, the next is computed from now on the new
    schedule and booked — one pending occurrence before and after, never none and never two."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = uuid.UUID((await _create(api, _monitoring(thread_id))).json()["id"])
    await _fingerprint(agent, task_id, "seen-before")
    [before] = await _pending(agent, task_id)

    edited = await api.put(
        f"/v1/tasks/{task_id}",
        json=_edit(
            instruction="Tell me when the reading list changes",
            rrule="FREQ=WEEKLY;BYDAY=MO;BYHOUR=7;BYMINUTE=30",
            skills=["apa"],
        ),
        headers=bearer(TOKEN),
    )

    assert edited.status_code == status.HTTP_200_OK, edited.text
    task = edited.json()
    assert task["instruction"] == "Tell me when the reading list changes"
    assert task["rrule"] == "FREQ=WEEKLY;BYDAY=MO;BYHOUR=7;BYMINUTE=30"
    assert task["skills"] == ["apa"]
    assert task["thread_id"] == str(thread_id)
    due = datetime.fromisoformat(task["next_run_at"])
    local = due.astimezone(ZoneInfo(AMMAN))
    assert (local.weekday(), local.hour, local.minute) == (0, 7, 30)
    [after] = await _pending(agent, task_id)
    assert after.id != before.id
    assert after.next_run_at == due
    async with agent.database.session() as session:
        assert await session.get(TaskRun, before.id) is None
    # The page watched is the same page: what was seen of it, and its failures, still stand.
    row = await _row(agent, task_id)
    assert row.monitoring_fingerprint == "seen-before"
    assert row.consecutive_failures == 2
    assert row.rescheduled_at is not None


async def test_a_changed_target_forgets_what_the_old_page_said(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A new URL is a new target: its first check is a baseline, not a "change" measured
    against another page, and the old page's failures no longer count toward the self-pause."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    created = (await _create(api, _monitoring(thread_id))).json()
    task_id, created_next_run = uuid.UUID(created["id"]), created["next_run_at"]
    await _fingerprint(agent, task_id, "seen-before")

    edited = await api.put(
        f"/v1/tasks/{task_id}",
        json=_edit(monitoring_target_url="https://example.edu/syllabus-2027"),
        headers=bearer(TOKEN),
    )

    assert edited.status_code == status.HTTP_200_OK, edited.text
    assert edited.json()["monitoring_target_url"] == "https://example.edu/syllabus-2027"
    row = await _row(agent, task_id)
    assert row.monitoring_fingerprint is None
    assert row.consecutive_failures == 0
    # The rule and zone are as they were, so the series keeps its anchor: nothing it leaves to
    # `DTSTART` moves, and a `COUNT` would not restart.
    assert row.rescheduled_at is None
    assert edited.json()["next_run_at"] == created_next_run


async def test_editing_a_paused_task_stores_the_schedule_and_resume_follows_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = uuid.UUID((await _create(api, _monitoring(thread_id))).json()["id"])
    path = f"/v1/tasks/{task_id}"
    await api.patch(path, params={"action": "pause"}, headers=bearer(TOKEN))

    edited = await api.put(
        path, json=_edit(rrule="FREQ=DAILY;BYHOUR=18;BYMINUTE=15"), headers=bearer(TOKEN)
    )

    assert edited.status_code == status.HTTP_200_OK, edited.text
    assert edited.json()["status"] == TaskStatus.PAUSED.value
    assert await _pending(agent, task_id) == []

    resumed = await api.patch(path, params={"action": "resume"}, headers=bearer(TOKEN))
    [work] = await _pending(agent, task_id)
    local = work.next_run_at.astimezone(ZoneInfo(AMMAN))
    assert (local.hour, local.minute) == (18, 15)
    assert datetime.fromisoformat(resumed.json()["next_run_at"]) == work.next_run_at


async def test_an_edit_is_validated_as_a_create_is(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The same rules, the same codes — and a refused edit changes nothing, the pending
    occurrence included. A paused task must still have a future occurrence."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = uuid.UUID((await _create(api, _monitoring(thread_id))).json()["id"])
    path = f"/v1/tasks/{task_id}"
    [before] = await _pending(agent, task_id)

    dense = await api.put(path, json=_edit(rrule="FREQ=MINUTELY;INTERVAL=1"), headers=bearer(TOKEN))
    zone = await api.put(path, json=_edit(timezone="Mars/Olympus_Mons"), headers=bearer(TOKEN))
    target = await api.put(path, json=_edit(monitoring_target_url=None), headers=bearer(TOKEN))
    await api.patch(path, params={"action": "pause"}, headers=bearer(TOKEN))
    past = await api.put(
        path,
        json=_edit(
            schedule_kind=ScheduleKind.DEADLINE.value,
            rrule=None,
            deadline_at=(datetime.now(UTC) - timedelta(days=1)).isoformat(),
        ),
        headers=bearer(TOKEN),
    )

    codes = [r.json()["error"]["details"]["code"] for r in (dense, zone, target, past)]
    assert codes == [
        "recurrence_too_dense",
        "timezone_invalid",
        "monitoring_url_required",
        "no_future_occurrence",
    ]
    row = await _row(agent, task_id)
    assert row.rrule == "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"
    assert row.timezone == AMMAN
    async with agent.database.session() as session:
        # Withdrawn by the pause, not by any of the refused edits before it.
        assert await session.get(TaskRun, before.id) is None


async def test_only_an_active_or_paused_task_can_be_edited(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = (await _create(api, _monitoring(thread_id))).json()["id"]
    await api.delete(f"/v1/tasks/{task_id}", headers=bearer(TOKEN))

    refused = await api.put(f"/v1/tasks/{task_id}", json=_edit(), headers=bearer(TOKEN))

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert refused.json()["error"]["details"]["code"] == "task_not_editable"
    assert refused.json()["error"]["code"] == "invalid_scope"


async def test_an_edit_cannot_change_a_tasks_kind_or_thread(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = (await _create(api, _monitoring(thread_id))).json()["id"]

    with_kind = await api.put(
        f"/v1/tasks/{task_id}",
        json={**_edit(), "kind": TaskKind.DEADLINE_PREP.value},
        headers=bearer(TOKEN),
    )
    with_thread = await api.put(
        f"/v1/tasks/{task_id}",
        json={**_edit(), "thread_id": str(uuid.uuid4())},
        headers=bearer(TOKEN),
    )

    assert with_kind.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert with_thread.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_editing_is_max_only_and_the_owners_alone(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    user_id = await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = (await _create(api, _monitoring(thread_id))).json()["id"]
    other_id = await signed_in(api, identity, OTHER)
    await subscribe(other_id, Tier.MAX)

    theirs = await api.put(f"/v1/tasks/{task_id}", json=_edit(), headers=bearer(OTHER))
    read = await api.get(f"/v1/tasks/{task_id}", headers=bearer(OTHER))
    await subscribe(user_id, Tier.PLUS)
    dormant = await api.put(f"/v1/tasks/{task_id}", json=_edit(), headers=bearer(TOKEN))

    assert theirs.status_code == status.HTTP_404_NOT_FOUND
    assert read.status_code == status.HTTP_404_NOT_FOUND
    assert dormant.status_code == status.HTTP_403_FORBIDDEN


# ------------------------------------------------------------- one change at a time ---


async def test_a_resume_racing_an_edit_waits_for_it_and_follows_the_edited_rule(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Read without the lock, a resume computed its occurrence from the rule the edit was
    replacing and booked it once the edit had committed. Under the lock it waits, then reads
    the edited rule."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = uuid.UUID((await _create(api, _monitoring(thread_id))).json()["id"])
    path = f"/v1/tasks/{task_id}"
    await api.patch(path, params={"action": "pause"}, headers=bearer(TOKEN))

    async with agent.database.session() as editing:
        row = await editing.get(ScheduledTask, task_id, with_for_update=True)
        assert row is not None
        resuming = asyncio.create_task(
            api.patch(path, params={"action": "resume"}, headers=bearer(TOKEN))
        )
        await until_waiting_on_a_lock(agent.database)
        row.rrule = "FREQ=DAILY;BYHOUR=18;BYMINUTE=15"
        row.rescheduled_at = datetime.now(UTC)
    resumed = await resuming

    assert resumed.status_code == status.HTTP_200_OK, resumed.text
    assert resumed.json()["status"] == TaskStatus.ACTIVE.value
    [work] = await _pending(agent, task_id)
    local = work.next_run_at.astimezone(ZoneInfo(AMMAN))
    assert (local.hour, local.minute) == (18, 15)
    assert datetime.fromisoformat(resumed.json()["next_run_at"]) == work.next_run_at


async def test_a_pause_racing_a_cancel_leaves_the_task_cancelled(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Read without the lock, the pause saw the task still active and wrote `paused` over the
    cancel once it committed — a cancelled task a resume could bring back."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = uuid.UUID((await _create(api, _monitoring(thread_id))).json()["id"])
    path = f"/v1/tasks/{task_id}"

    async with agent.database.session() as cancelling:
        row = await cancelling.get(ScheduledTask, task_id, with_for_update=True)
        assert row is not None
        pausing = asyncio.create_task(
            api.patch(path, params={"action": "pause"}, headers=bearer(TOKEN))
        )
        await until_waiting_on_a_lock(agent.database)
        await tasks.cancel(cancelling, row)
    paused = await pausing

    assert paused.status_code == status.HTTP_200_OK, paused.text
    assert paused.json()["status"] == TaskStatus.CANCELLED.value
    assert (await _row(agent, task_id)).status is TaskStatus.CANCELLED
    assert await _pending(agent, task_id) == []


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("PUT", None),
        ("PATCH", {"action": "pause"}),
        ("PATCH", {"action": "resume"}),
        ("PATCH", {"action": "cancel"}),
        ("DELETE", None),
    ],
)
async def test_every_route_that_changes_a_task_reads_it_under_its_row_lock(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    method: str,
    params: dict[str, str] | None,
) -> None:
    """An edit, a pause, a resume and a cancel of one task are one after the other only if
    every one of them takes the same lock; one that reads the row plainly interleaves."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = (await _create(api, _monitoring(thread_id))).json()["id"]
    if params == {"action": "resume"}:
        await api.patch(f"/v1/tasks/{task_id}", params={"action": "pause"}, headers=bearer(TOKEN))
    reads: list[str] = []

    def record(_connection: Connection, _cursor: object, statement: str, *_: object) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "FROM scheduled_tasks" in statement:
            reads.append(statement)

    engine = agent.database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        response = await api.request(
            method,
            f"/v1/tasks/{task_id}",
            params=params,
            json=_edit() if method == "PUT" else None,
            headers=bearer(TOKEN),
        )
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert response.status_code < 300, response.text
    assert reads, "the route never read the task"
    assert reads[0].rstrip().upper().endswith("FOR UPDATE")


async def test_only_an_active_task_pauses(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A cancelled task's schedule is over: pausing it changes nothing, so no resume can bring
    it back."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = uuid.UUID((await _create(api, _monitoring(thread_id))).json()["id"])
    path = f"/v1/tasks/{task_id}"
    await api.delete(path, headers=bearer(TOKEN))

    paused = await api.patch(path, params={"action": "pause"}, headers=bearer(TOKEN))
    resumed = await api.patch(path, params={"action": "resume"}, headers=bearer(TOKEN))

    assert paused.json()["status"] == TaskStatus.CANCELLED.value
    assert resumed.json()["status"] == TaskStatus.CANCELLED.value
    assert await _pending(agent, task_id) == []


# ----------------------------------------------------------------- paging and filters ---


async def test_the_task_list_pages_newest_first_and_filters_by_status(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    ids = [(await _create(api, _monitoring(thread_id))).json()["id"] for _ in range(3)]
    await api.patch(f"/v1/tasks/{ids[0]}", params={"action": "pause"}, headers=bearer(TOKEN))
    await api.delete(f"/v1/tasks/{ids[1]}", headers=bearer(TOKEN))

    first = await api.get("/v1/tasks", params={"limit": 2}, headers=bearer(TOKEN))
    cursor = first.headers[NEXT_CURSOR_HEADER]
    second = await api.get(
        "/v1/tasks", params={"limit": 2, "cursor": cursor}, headers=bearer(TOKEN)
    )
    standing = await api.get(
        "/v1/tasks", params=[("status", "active"), ("status", "paused")], headers=bearer(TOKEN)
    )
    cancelled = await api.get("/v1/tasks", params={"status": "cancelled"}, headers=bearer(TOKEN))
    malformed = await api.get("/v1/tasks", params={"cursor": "nope"}, headers=bearer(TOKEN))
    unknown = await api.get("/v1/tasks", params={"status": "dormant"}, headers=bearer(TOKEN))

    assert [task["id"] for task in first.json()] == [ids[2], ids[1]]
    assert f"cursor={cursor}" in first.headers["Link"]
    assert [task["id"] for task in second.json()] == [ids[0]]
    assert NEXT_CURSOR_HEADER not in second.headers
    assert [task["id"] for task in standing.json()] == [ids[2], ids[0]]
    assert [task["id"] for task in cancelled.json()] == [ids[1]]
    assert malformed.status_code == unknown.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_run_history_pages_newest_first_and_carries_typed_results(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Paged by `(scheduled_instant, id)`; the occurrence booked and not yet started is left
    out, while one under way is listed; each run carries its typed facts."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    task_id = uuid.UUID((await _create(api, _monitoring(thread_id))).json()["id"])
    now = datetime.now(UTC)
    message_id = uuid.uuid4()
    async with agent.database.session() as session:
        session.add_all(
            [
                TaskRun(
                    task_id=task_id,
                    scheduled_instant=now - timedelta(days=3),
                    started_at=now - timedelta(days=3),
                    finished_at=now - timedelta(days=3),
                    status=TaskRunStatus.SUCCEEDED,
                    surfaced=True,
                    result_ref=str(message_id),
                    result_message_id=message_id,
                    credits_settled=Decimal(2),
                ),
                TaskRun(
                    task_id=task_id,
                    scheduled_instant=now - timedelta(days=2),
                    started_at=now - timedelta(days=2),
                    finished_at=now - timedelta(days=2),
                    status=TaskRunStatus.SUCCEEDED,
                    failure_reason="The page could not be fetched.",
                    failure_code=TaskRunFailure.TARGET_LOST,
                    credits_settled=Decimal(0),
                ),
                TaskRun(
                    task_id=task_id,
                    scheduled_instant=now - timedelta(minutes=1),
                    started_at=now,
                    status=TaskRunStatus.RUNNING,
                ),
            ]
        )

    first = await api.get(f"/v1/tasks/{task_id}/runs", params={"limit": 2}, headers=bearer(TOKEN))
    second = await api.get(
        f"/v1/tasks/{task_id}/runs",
        params={"limit": 2, "cursor": first.headers[NEXT_CURSOR_HEADER]},
        headers=bearer(TOKEN),
    )

    running, lost = first.json()
    [delivered] = second.json()
    assert running["status"] == TaskRunStatus.RUNNING.value
    assert running["started_at"] is not None
    assert lost["failure_code"] == "target_lost"
    assert lost["failure_reason"] == "The page could not be fetched."
    assert delivered["result_message_id"] == str(message_id)
    assert delivered["research_run_id"] is None
    assert delivered["result_excerpt"] is None
    assert delivered["failure_code"] is None
    assert NEXT_CURSOR_HEADER not in second.headers


def _prep(**overrides: Any) -> dict[str, Any]:
    """A deadline-prep task run at once, opening a thread of its own."""
    body: dict[str, Any] = {
        "kind": TaskKind.DEADLINE_PREP.value,
        "instruction": "My wave mechanics final",
        "schedule_kind": ScheduleKind.DEADLINE.value,
        "timezone": AMMAN,
        "run_now": True,
    }
    body.update(overrides)
    return body


async def test_exam_preparation_for_a_course_files_the_task_and_its_thread_under_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    course = await catalogue_course(agent.database)

    created = await _create(api, _prep(course_id=str(course)))

    assert created.status_code == status.HTTP_200_OK, created.text
    task = created.json()
    assert task["course_id"] == str(course)
    async with agent.database.session() as session:
        thread = await session.get(Thread, uuid.UUID(task["thread_id"]))
        assert thread is not None
        assert thread.course_id == course
    listed = await api.get("/v1/tasks", params={"course_id": str(course)}, headers=bearer(TOKEN))
    assert [entry["id"] for entry in listed.json()] == [task["id"]]
    unfiled = await _create(api, _prep())
    assert unfiled.json()["course_id"] is None
    listed = await api.get("/v1/tasks", params={"course_id": str(course)}, headers=bearer(TOKEN))
    assert [entry["id"] for entry in listed.json()] == [task["id"]]


async def test_only_exam_preparation_names_a_course_and_only_one_the_catalogue_holds(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _escape(api, identity, subscribe)
    course = await catalogue_course(agent.database)
    thread_id = await open_thread(api, TOKEN)

    watching = await _create(api, _monitoring(thread_id, course_id=str(course)))
    unknown = await _create(api, _prep(course_id=str(uuid.uuid4())))

    assert watching.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert watching.json()["error"]["details"]["code"] == "course_not_allowed"
    assert unknown.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    listed = await api.get("/v1/tasks", headers=bearer(TOKEN))
    assert listed.json() == []
