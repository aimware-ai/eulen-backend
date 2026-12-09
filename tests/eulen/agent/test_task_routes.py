"""Standing agent tasks over the wire (§14.1, §14.2).

**The schedule and the run share one id** (`eulen/agent/tasks.py`): creating a task opens
a `task_runs` row and the `due_work` row the dispatcher claims, under the same id, so the job
ARQ runs can find its task after the dispatcher has already deleted the work row. Pausing and
cancelling withdraw the pending work; resuming schedules a fresh occurrence from now.
"""

from __future__ import annotations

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
from fastapi import status
from sqlalchemy import select

from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.agent import tasks
from eulen.agent.models import (
    ScheduledTask,
    ScheduleKind,
    TaskKind,
    TaskRun,
    TaskRunStatus,
    TaskStatus,
)
from eulen.agent.runtime import AgentRuntime
from eulen.agent.tasks import RUN_SCHEDULED_TASK
from eulen.data.scheduling import DueWork
from eulen.knowledge.external.firecrawl import FirecrawlClient
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import open_thread, signed_in, signed_in_fresh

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

    runs = await api.get(f"/v1/tasks/{task['id']}/runs", headers=bearer(TOKEN))
    assert runs.status_code == status.HTTP_200_OK
    [run] = runs.json()
    assert run["status"] == TaskRunStatus.RUNNING.value
    assert datetime.fromisoformat(run["scheduled_instant"]) == next_run

    [work] = await _pending(agent, uuid.UUID(task["id"]))
    assert str(work.id) == run["id"]
    assert work.kind == RUN_SCHEDULED_TASK
    assert work.next_run_at == next_run

    # A run that has not happened has charged nothing yet, and says so as absent, not as zero.
    assert run["credits_settled"] is None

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
    ("overrides", "reason"),
    [
        ({"monitoring_target_url": None}, "target URL"),
        ({"rrule": None}, "recurrence rule"),
        (
            {
                "kind": TaskKind.DEADLINE_PREP.value,
                "schedule_kind": ScheduleKind.DEADLINE.value,
                "rrule": None,
                "deadline_at": None,
            },
            "deadline",
        ),
        (
            {
                "kind": TaskKind.DEADLINE_PREP.value,
                "schedule_kind": ScheduleKind.DEADLINE.value,
                "rrule": None,
                "deadline_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
            },
            "no future occurrence",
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
) -> None:
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)

    response = await _create(api, _monitoring(thread_id, **overrides))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert reason in response.json()["error"]["details"]["reason"]


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"timezone": "Mars/Olympus_Mons"}, "IANA"),
        ({"rrule": "EVERY SO OFTEN"}, "could not be parsed"),
        ({"rrule": "FREQ=MINUTELY;INTERVAL=1"}, "floor"),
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
) -> None:
    """§14.2's rules — an explicit, real timezone; a parseable rule; the five-minute floor —
    raised their own errors, which the route never caught: each was a `500`."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)

    response = await _create(api, _monitoring(thread_id, **overrides))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert reason in response.json()["error"]["details"]["reason"]


@pytest.mark.parametrize(
    ("rrule", "reason"),
    [
        ("FREQ=MINUTELY;INTERVAL=5;BYMONTH=2;BYMONTHDAY=30", "no occurrence in the next 8 years"),
        ("FREQ=WEEKLY;BYDAY=MO;BYSETPOS=2", "no occurrence in the next 8 years"),
        # A daily lattice never leaves the hour it starts in, the hour the task is made in:
        # `{away}` is filled with the hour twelve from now in Amman, so no time of day the
        # suite runs at can make the rule reachable (at 03:00 Amman a fixed `BYHOUR=3` was).
        ("FREQ=MINUTELY;INTERVAL=1440;BYHOUR={away}", "produces no occurrence"),
        ("FREQ=DAILY;BYHOUR=9;BYMINUTE=" + ",".join(["0"] * 300), "at most 512 characters"),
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
    assert elapsed < 2.0, f"refused after {elapsed:.2f}s"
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
    conflict = await _create(api, _monitoring(thread_id, skills=["apa", "mla"]))

    assert unknown.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert unknown.json()["error"]["code"] == "unknown_skill"
    assert unknown.json()["error"]["details"] == {"skills": ["vancouver"]}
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


async def test_a_one_shot_deadline_prepares_a_day_before_by_default(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§14.1 (founder, 2026-10-13): a one-shot deadline prepares *before* the deadline, not at
    it. The default is a day, so a student who chooses nothing gets a preparation they can
    still act on."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    deadline = datetime.now(UTC) + timedelta(days=10)

    created = await _create(api, _one_shot(thread_id, deadline))

    assert created.status_code == status.HTTP_200_OK, created.text
    task = created.json()
    assert task["prepare_before_minutes"] == 1440
    assert datetime.fromisoformat(task["next_run_at"]) == deadline - timedelta(days=1)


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
        assert datetime.fromisoformat(task["next_run_at"]) == deadline - timedelta(minutes=minutes)


async def test_a_deadline_closer_than_its_lead_is_refused_by_name(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A deadline still ahead but sooner than the lead has no future instant to prepare at, so
    it is refused naming what to move rather than a bare "no future occurrence"."""
    await _escape(api, identity, subscribe)
    thread_id = await open_thread(api, TOKEN)
    deadline = datetime.now(UTC) + timedelta(hours=2)

    refused = await _create(api, _one_shot(thread_id, deadline, prepare_before="one_day"))

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert "preparation lead" in refused.json()["error"]["details"]["reason"]
