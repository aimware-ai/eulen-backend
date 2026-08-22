"""The `worker` process's configuration, and why its `Procfile` entry stays commented.

The claim this module has to hold up is an unusual one: that the worker *cannot start
yet*, and that this is a fact about ARQ rather than a story about unfinished work. If it
were merely unfinished, leaving the `Procfile` entry commented would be a judgement call;
because ARQ raises on an empty registry, an uncommented entry would be a crash loop in a
service Railway bills for. So the constraint is asserted rather than described.

The rest is the part that is already in use: the scheduler enqueues onto these queues
with these connection settings on every dispatch.
"""

from __future__ import annotations

import pytest
from arq.worker import Worker

from config import Environment, load_settings
from eulen.data.redis import NAMESPACE, KeyRole, RedisNotConfiguredError
from eulen.worker import (
    JOB_TIMEOUT_SECONDS,
    KEEP_RESULT_SECONDS,
    MAX_TRIES,
    JobQueue,
    WorkerSettings,
    redis_settings,
)


def test_the_four_classes_of_section_24_1_are_four() -> None:
    """§24.1 names four classes of work that cannot run on a request, and they differ in
    kind rather than in degree — seconds, minutes, recurring, hours."""
    assert {queue.name for queue in JobQueue} == {
        "POST_TURN",
        "LONG_RUNNING",
        "SCHEDULED",
        "BATCH",
    }


@pytest.mark.parametrize("queue", list(JobQueue), ids=lambda queue: queue.name)
def test_every_queue_sits_under_the_job_queue_prefix(queue: JobQueue) -> None:
    """§4.4's first role. The development Redis is shared with Track A, so an
    unnamespaced queue name is two products' work in one list."""
    assert queue.value.startswith(f"{NAMESPACE}:{KeyRole.JOB_QUEUE.value}:")


def test_queue_names_are_distinct() -> None:
    """Two classes sharing a queue is the starvation §24.2 separates them to prevent —
    a batch of ingestion jobs ahead of a post-turn memory write."""
    assert len({queue.value for queue in JobQueue}) == len(JobQueue)


def test_the_job_registry_is_empty_at_this_phase() -> None:
    """No phase has added a job yet, and this states that rather than implying it."""
    assert WorkerSettings.functions == ()


def test_arq_refuses_a_worker_with_no_functions() -> None:
    """The reason the `Procfile` keeps `worker` commented, asserted rather than believed.

    If ARQ ever stopped raising here, the entry could be uncommented and this test would
    say so by failing — which is the right way round. A comment in a `Procfile` claiming
    something about a library is a comment that rots; this does not.
    """
    with pytest.raises(RuntimeError, match="at least one function"):
        Worker(functions=[], queue_name=JobQueue.POST_TURN.value)


def test_the_procfile_does_not_activate_the_worker() -> None:
    """The other half of the same fact. An entry pointing at something that cannot start
    is a crash loop, and on Railway it is a crash loop in a service that bills for it."""
    from tests.conftest import REPOSITORY_ROOT

    procfile = (REPOSITORY_ROOT / "Procfile").read_text(encoding="utf-8")
    live = [line for line in procfile.splitlines() if line.strip() and not line.startswith("#")]

    assert not any(line.startswith("worker:") for line in live)
    assert any(line.startswith("scheduler:") for line in live), (
        "the scheduler has real code and does start, so it is live"
    )


def test_connection_settings_come_from_the_one_redis_url() -> None:
    """ARQ builds its own pool because it needs raw bytes for its pickled payloads while
    Eulen's own client decodes to text (§4.4). One URL, two pools, and no second
    variable to keep in step."""
    settings = load_settings(Environment.TEST).model_copy(
        update={"redis_url": "redis://localhost:6379/3"}
    )

    connection = redis_settings(settings)

    assert connection.host == "localhost"
    assert connection.port == 6379
    assert connection.database == 3


def test_connection_settings_refuse_an_unconfigured_redis() -> None:
    with pytest.raises(RedisNotConfiguredError):
        redis_settings(load_settings(Environment.TEST))


def test_job_discipline_is_bounded_in_every_direction() -> None:
    """§24.3 assumes at-least-once execution, which is only safe if each bound is finite.

    Unbounded retries turn a genuine bug into an unbounded retry loop; an unbounded
    timeout means a stuck job is never declared stuck, and §14.1's honest failure state
    is only reachable if something eventually declares it.
    """
    assert 0 < MAX_TRIES < 10
    assert JOB_TIMEOUT_SECONDS > 0
    assert KEEP_RESULT_SECONDS > 0
