"""Once a second, everything a capacity reading depends on, as one JSON line.

- `admission.leases`, `admission.waiting`: the admission layer's own Redis sorted sets
  (`eulen/inference/admission.py`) — §20.2's semaphore in use and §25.3's queue depth, the same
  counts `in_flight()` and `waiting()` read.
- `broker.<queue>`: ARQ's queue sorted set per `JobQueue` — work dispatched to a worker class
  and not yet finished (ARQ keeps a job in that set while it runs, so this is queued plus
  running, not a backlog; `generations.queued` is the backlog of turns no worker has claimed).
- `generations.<status>`: `generations` created during the run — turns claimed and streaming
  against turns dispatched and unclaimed.
- `redis.*`: `INFO` — commands per second, CPU seconds, memory, clients; Redis carries every
  queue, stream and lease.
- `postgres.*`: `pg_stat_activity` — connections by state, and sessions waiting on a lock,
  against the 97 usable.
- `processes.<role>.*`: `psutil` — CPU percent and resident memory of every process, the
  harness's own included.
- `provider.*`: `GET /_sim/metrics` — requests in flight per model, and every refusal.
- `driver.*`: the load generator — sessions and turns it has open.

The sampler's own reads are a few commands a second; they are named here because they are load
the system would not otherwise carry.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

import httpx
import psutil
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from eulen.blocks import JobQueue
from eulen.chat.models import GenerationStatus
from eulen.data.engine import normalise_database_url
from eulen.data.redis import KeyRole, namespaced_key
from eulen.inference.admission import DEFAULT_NAMESPACE

logger = logging.getLogger(__name__)

INTERVAL_SECONDS: Final = 1.0
ADMISSION_LEASES: Final = namespaced_key(KeyRole.ADMISSION, DEFAULT_NAMESPACE, "leases")
ADMISSION_WAITING: Final = namespaced_key(KeyRole.ADMISSION, DEFAULT_NAMESPACE, "waiting")

GENERATIONS: Final = """
SELECT status::text AS status, count(*) AS n
FROM generations WHERE created_at >= :since GROUP BY status
"""
ACTIVITY: Final = """
SELECT coalesce(state, 'unknown') AS state,
       count(*) AS n,
       count(*) FILTER (WHERE wait_event_type = 'Lock') AS locked
FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()
GROUP BY state
"""


class Sampler:
    """Polls every source once per `INTERVAL_SECONDS` until stopped."""

    def __init__(
        self,
        *,
        path: Path,
        redis_url: str,
        database_url: str,
        provider_url: str,
        processes: Mapping[str, int],
        clock: Callable[[], float],
        run_started_at: Any,
        driver_state: Callable[[], Mapping[str, Any]],
    ) -> None:
        self.path = path
        self.redis_url = redis_url
        self.database_url = database_url
        self.provider_url = provider_url
        self.clock = clock
        self.run_started_at = run_started_at
        self.driver_state = driver_state
        self.processes: dict[str, psutil.Process] = {}
        for role, pid in processes.items():
            with contextlib.suppress(psutil.Error):
                process = psutil.Process(pid)
                process.cpu_percent(None)
                self.processes[role] = process
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        redis = Redis.from_url(self.redis_url, decode_responses=True)
        url, connect_args = normalise_database_url(self.database_url)
        database = create_async_engine(url, connect_args=connect_args, pool_size=1, max_overflow=0)
        http = httpx.AsyncClient(timeout=5.0)
        previous: dict[str, float] = {}
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                while not self._stop.is_set():
                    started = time.monotonic()
                    sample = await self._sample(redis, database, http, previous)
                    handle.write(json.dumps(sample, separators=(",", ":")) + "\n")
                    handle.flush()
                    elapsed = time.monotonic() - started
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            self._stop.wait(), timeout=max(INTERVAL_SECONDS - elapsed, 0.0)
                        )
        finally:
            await http.aclose()
            await database.dispose()
            await redis.aclose()

    async def _sample(
        self,
        redis: Redis,
        database: AsyncEngine,
        http: httpx.AsyncClient,
        previous: dict[str, float],
    ) -> dict[str, Any]:
        sample: dict[str, Any] = {"t": round(self.clock(), 3), "wall": time.time()}
        errors: list[str] = []
        try:
            pipe = redis.pipeline(transaction=False)
            pipe.zcard(ADMISSION_LEASES)
            pipe.zcard(ADMISSION_WAITING)
            for queue in JobQueue:
                pipe.zcard(queue.value)
            counts = await pipe.execute()
            sample["admission"] = {"leases": counts[0], "waiting": counts[1]}
            sample["broker"] = {
                queue.name.lower(): count for queue, count in zip(JobQueue, counts[2:], strict=True)
            }
            info = await redis.info()
            cpu = float(info["used_cpu_sys"]) + float(info["used_cpu_user"])
            commands = float(info["total_commands_processed"])
            now = time.monotonic()
            sample["redis"] = {
                "ops_per_sec": info.get("instantaneous_ops_per_sec"),
                "used_memory": info.get("used_memory"),
                "connected_clients": info.get("connected_clients"),
                "blocked_clients": info.get("blocked_clients"),
                "commands": commands,
                "cpu_seconds": cpu,
            }
            if "redis_at" in previous:
                span = now - previous["redis_at"]
                sample["redis"]["cpu_percent"] = round(
                    100 * (cpu - previous["redis_cpu"]) / span, 2
                )
                sample["redis"]["commands_per_sec"] = round(
                    (commands - previous["redis_commands"]) / span, 1
                )
            previous.update(redis_at=now, redis_cpu=cpu, redis_commands=commands)
        except Exception as error:  # a sample with a gap is recorded, never fatal to the run
            errors.append(f"redis:{type(error).__name__}")
        try:
            async with database.connect() as connection:
                rows = (
                    await connection.execute(text(GENERATIONS), {"since": self.run_started_at})
                ).all()
                activity = (await connection.execute(text(ACTIVITY))).all()
            sample["generations"] = {status.value: 0 for status in GenerationStatus} | {
                str(row.status): int(row.n) for row in rows
            }
            sample["postgres"] = {
                "by_state": {str(row.state): int(row.n) for row in activity},
                "total": sum(int(row.n) for row in activity),
                "lock_waiting": sum(int(row.locked) for row in activity),
            }
        except Exception as error:
            errors.append(f"postgres:{type(error).__name__}")
        try:
            response = await http.get(f"{self.provider_url}/_sim/metrics")
            metrics = response.json()
            sample["provider"] = {
                "in_flight": metrics["in_flight"],
                "outcomes": metrics["outcomes"],
                "tokens_streamed": metrics["tokens_streamed"],
            }
        except Exception as error:
            errors.append(f"provider:{type(error).__name__}")
        processes: dict[str, Any] = {}
        for role, process in self.processes.items():
            try:
                with process.oneshot():
                    processes[role] = {
                        "cpu": process.cpu_percent(None),
                        "rss": process.memory_info().rss,
                        "threads": process.num_threads(),
                        "fds": process.num_fds() if hasattr(process, "num_fds") else None,
                    }
            except (psutil.Error, OSError):
                processes[role] = {"gone": True}
        sample["processes"] = processes
        sample["host"] = {
            "cpu": psutil.cpu_percent(None),
            "memory_used": psutil.virtual_memory().used,
            "load1": psutil.getloadavg()[0],
        }
        sample["driver"] = dict(self.driver_state())
        if errors:
            sample["errors"] = errors
        return sample


__all__ = ["ADMISSION_LEASES", "ADMISSION_WAITING", "INTERVAL_SECONDS", "Sampler"]
