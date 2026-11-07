"""Run one scenario against the real production processes and write its evidence.

```
uv run --frozen python -m tools.capacity_sim.run <scenario> --out <dir>
```

Needs `DATABASE_URL` and `REDIS_URL` pointing at an empty Postgres (with pgvector) and a Redis
the run may use, and nothing else: no provider credential exists anywhere in the run. The order:

1. **Refuse to run where billing is possible.** Outbound connections to the public internet must
   fail before anything starts (`egress_blocked`); a run that could reach a real provider is not
   started. `--allow-egress` exists only for a developer machine with no credentials configured.
2. Migrate the database to head, exactly as a deployment does.
3. Start the provider process (`provider.py`) and seed the students (`seed.py`).
4. Start the launch topology from `OPERATIONS.md` — `api` ×2, `worker-interactive` ×5,
   `worker-post-turn`, `worker-long-running`, `worker-scheduled`, `scheduler` — with the
   commands the `Procfile` gives them, configured as `eval/economics/calibration.env` configures
   production, pointed at loopback.
5. **Preflight**: one turn must complete end to end, through every worker it touches, before any
   measurement begins; otherwise the run stops with that failure as its result.
6. Play the scenario (`driver.py`) with the sampler (`sampler.py`) running, then let in-flight
   work drain.
7. Stop every process, and read from the database what only it knows: every generation's final
   state, every credit hold still open, every turn the sweeper closed.

Everything lands in `--out`: `manifest.json`, `turns.jsonl`, `councils.jsonl`, `phases.jsonl`,
`timeseries.jsonl`, `provider-requests.jsonl`, `provider-summary.json`, `database.json` and one
log per process under `logs/`. `report.py` turns it into findings.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import platform
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any, Final

import httpx
import psutil
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from config import Environment, inherited_environment, load_settings
from eulen.data.engine import normalise_database_url
from eulen.knowledge.external.pacing import KNOWN_VENDORS
from tools.capacity_sim import seed as seeding
from tools.capacity_sim.driver import Driver, marked, run_clock
from tools.capacity_sim.evidence import EVIDENCE_FILES
from tools.capacity_sim.identity import AUDIENCE, ISSUER, SigningKey
from tools.capacity_sim.provider import API_KEY, CHAT_MODEL
from tools.capacity_sim.sampler import Sampler
from tools.capacity_sim.workload import Scenario, scenario_named
from tools.paths import REPOSITORY_ROOT, fingerprint

logger = logging.getLogger("tools.capacity_sim")

PROVIDER_PORT: Final = 18080
API_PORTS: Final = (18101, 18102)
STARTUP_SECONDS: Final = 180.0
PREFLIGHT_SECONDS: Final = 600.0
EGRESS_PROBES: Final = (("1.1.1.1", 443), ("api.deepseek.com", 443), ("openrouter.ai", 443))

TOPOLOGY: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("worker-interactive-1", ("-m", "eulen.worker", "interactive")),
    ("worker-interactive-2", ("-m", "eulen.worker", "interactive")),
    ("worker-interactive-3", ("-m", "eulen.worker", "interactive")),
    ("worker-interactive-4", ("-m", "eulen.worker", "interactive")),
    ("worker-interactive-5", ("-m", "eulen.worker", "interactive")),
    ("worker-post-turn", ("-m", "eulen.worker", "post_turn")),
    ("worker-long-running", ("-m", "eulen.worker", "long_running")),
    ("worker-scheduled", ("-m", "eulen.worker", "scheduled")),
    ("scheduler", ("-m", "eulen.scheduler")),
)
"""`OPERATIONS.md`'s recommended launch replicas, with the `Procfile`'s commands. The two `api`
replicas are started separately because each needs its own port.

Five interactive workers at `INTERACTIVE_WORKER_MAX_JOBS` 100 each (§32.105). On a runner with
fewer physical cores than processes they contend for CPU, and the run measures that host rather
than Railway's one-replica-a-container topology; `manifest.json` records the cores."""


class RunError(RuntimeError):
    """The run could not be started or could not be trusted."""


@dataclass(slots=True)
class Started:
    role: str
    process: subprocess.Popen[bytes]
    log: IO[bytes]


def backend_environment(database_url: str, redis_url: str) -> dict[str, str]:
    """The backend's configuration: production's serving settings, every endpoint on loopback."""
    provider = f"http://127.0.0.1:{PROVIDER_PORT}"
    environment = inherited_environment(
        without_prefixes=(
            "INFERENCE_",
            "MODEL_GATEWAY_",
            "WEB_SEARCH_",
            "STRIPE_",
            "SENTRY_",
            "TINYBIRD_",
        )
    )
    environment.update(
        {
            "EULEN_ENV": Environment.LOCAL.value,
            "LOG_LEVEL": "INFO",
            "DATABASE_URL": database_url,
            "REDIS_URL": redis_url,
            "INFERENCE_BASE_URL": f"{provider}/deepseek",
            "INFERENCE_PROVIDER": "deepseek",
            "INFERENCE_SERVICE_TIER": "standard",
            "INFERENCE_MODEL": CHAT_MODEL,
            "INFERENCE_API_KEY": API_KEY,
            "MODEL_GATEWAY_BASE_URL": f"{provider}/api/v1",
            "MODEL_GATEWAY_PROVIDER": "openrouter",
            "MODEL_GATEWAY_API_KEY": API_KEY,
            "EMBEDDING_MODEL": "qwen/qwen3-embedding-4b",
            "DISABLED_RETRIEVAL_PROVIDERS": json.dumps(sorted(KNOWN_VENDORS)),
            "IDENTITY_ISSUER": ISSUER,
            "IDENTITY_JWKS_URL": f"{provider}/.well-known/jwks.json",
            "IDENTITY_AUDIENCE": AUDIENCE,
            "PYTHONUNBUFFERED": "1",
        }
    )
    return environment


def raise_open_file_limit() -> dict[str, int] | None:
    """Raise this process's open-file limit to its hard limit; every child inherits it.

    The load generator holds one socket per open answer stream, and an open-loop phase holds
    more than a thousand at once â€” past the 1,024 soft limit a runner starts with, which ended
    run 38081153198's saturation scenario on the generator's own `EMFILE`. The backend processes
    inherit the same raised limit, so a production replica's own limit is a separate question
    the report records rather than one this run answers.
    """
    if sys.platform == "win32":
        return None
    else:
        # POSIX-only; the platform branch is what keeps this module importable on Windows.
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
        return {"soft_before": soft, "hard": hard}


def egress_blocked() -> dict[str, str]:
    """Try each public endpoint; return what happened. Every one must fail."""
    results: dict[str, str] = {}
    for host, port in EGRESS_PROBES:
        try:
            with socket.create_connection((host, port), timeout=5.0):
                results[f"{host}:{port}"] = "connected"
        except OSError as error:
            results[f"{host}:{port}"] = f"refused:{type(error).__name__}"
    return results


def runner_facts(run_id: str | None) -> dict[str, Any]:
    memory = psutil.virtual_memory()
    return {
        "host": platform.node(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cpus_logical": psutil.cpu_count(logical=True),
        "cpus_physical": psutil.cpu_count(logical=False),
        "memory_total": memory.total,
        "git_revision": subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPOSITORY_ROOT, capture_output=True, text=True
        ).stdout.strip(),
        "github_run_id": run_id,
    }


def start(
    role: str, arguments: Sequence[str], environment: Mapping[str, str], logs: Path
) -> Started:
    log = (logs / f"{role}.log").open("wb")
    process = subprocess.Popen(
        [sys.executable, *arguments],
        cwd=REPOSITORY_ROOT,
        env=dict(environment),
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return Started(role=role, process=process, log=log)


def stop(started: Sequence[Started], grace: float = 30.0) -> dict[str, int | None]:
    for each in started:
        if each.process.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                each.process.send_signal(signal.SIGTERM)
    deadline = time.monotonic() + grace
    for each in started:
        remaining = max(deadline - time.monotonic(), 0.1)
        try:
            each.process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            each.process.kill()
            each.process.wait()
        each.log.close()
    return {each.role: each.process.returncode for each in started}


async def wait_until(url: str, seconds: float, *, accept: tuple[int, ...] = (200,)) -> None:
    deadline = time.monotonic() + seconds
    async with httpx.AsyncClient(timeout=5.0) as client:
        while time.monotonic() < deadline:
            with contextlib.suppress(httpx.HTTPError):
                response = await client.get(url)
                if response.status_code in accept:
                    return
            await asyncio.sleep(1.0)
    raise RunError(f"{url} did not become ready within {seconds:.0f}s.")


def migrate(environment: Mapping[str, str]) -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPOSITORY_ROOT,
        env=dict(environment),
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise RunError(f"Migrations failed:\n{completed.stdout}\n{completed.stderr}")


async def preflight(
    key: SigningKey, students: Sequence[seeding.Student], api: str
) -> dict[str, Any]:
    """One turn, end to end, before anything is measured."""
    student = students[0]
    headers = {"Authorization": f"Bearer {key.token(student.subject, student.email)}"}
    async with httpx.AsyncClient(base_url=api, timeout=PREFLIGHT_SECONDS) as client:
        created = await client.post("/v1/threads", headers=headers)
        if created.status_code != 201:
            raise RunError(
                f"Preflight could not open a thread: {created.status_code} {created.text}"
            )
        thread = created.json()["id"]
        events: list[str] = []
        started = time.monotonic()
        async with client.stream(
            "POST",
            f"/v1/threads/{thread}/messages",
            headers=headers,
            json={"content": marked("Explain mitosis briefly.", "0" * 16)},
        ) as response:
            if response.status_code != 200:
                body = (await response.aread()).decode("utf-8", "replace")
                raise RunError(f"Preflight turn refused: {response.status_code} {body[:500]}")
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    events.append(line.partition(":")[2].strip())
                    if events[-1] in ("done", "error", "stopped", "withdrawn"):
                        break
    if not events or events[-1] != "done":
        raise RunError(f"Preflight turn did not complete: events {events[-10:]}")
    return {"seconds": round(time.monotonic() - started, 2), "events": len(events)}


DATABASE_FACTS: Final = {
    "generations": "SELECT status::text AS k, count(*) AS n FROM generations GROUP BY status",
    "failed_generation_codes": (
        "SELECT coalesce(error_code, 'none') AS k, count(*) AS n FROM generations "
        "WHERE status = 'failed' GROUP BY error_code"
    ),
    "turn_requests": "SELECT status::text AS k, count(*) AS n FROM turn_requests GROUP BY status",
    "credit_ledger": "SELECT status::text AS k, count(*) AS n FROM credit_ledger GROUP BY status",
    "council_sessions": (
        "SELECT status::text AS k, count(*) AS n FROM council_sessions GROUP BY status"
    ),
}


async def database_facts(database_url: str) -> dict[str, Any]:
    url, connect_args = normalise_database_url(database_url)
    engine = create_async_engine(url, connect_args=connect_args)
    facts: dict[str, Any] = {}
    try:
        async with engine.connect() as connection:
            for name, query in DATABASE_FACTS.items():
                try:
                    rows = (await connection.execute(text(query))).all()
                    facts[name] = {str(row.k): int(row.n) for row in rows}
                except Exception as error:
                    facts[name] = {"error": f"{type(error).__name__}: {error}"[:300]}
                    await connection.rollback()
    finally:
        await engine.dispose()
    return facts


def sweeper_closures(logs: Path) -> int:
    """Turns the stalled-turn sweeper closed as failed (`conductor.sweep`'s warning)."""
    count = 0
    for log in logs.glob("*.log"):
        with log.open(encoding="utf-8", errors="replace") as handle:
            count += sum("A turn's worker went silent" in line for line in handle)
    return count


async def play(
    scenario: Scenario,
    students: Sequence[seeding.Student],
    key: SigningKey,
    out: Path,
    processes: Mapping[str, int],
    database_url: str,
    redis_url: str,
    seed_value: int,
    run_started_at: datetime,
) -> None:
    clock = run_clock()
    provider_url = f"http://127.0.0.1:{PROVIDER_PORT}"
    driver = Driver(
        scenario,
        students,
        key,
        [f"http://127.0.0.1:{port}" for port in API_PORTS],
        provider_url,
        out,
        seed_value,
        clock,
    )
    sampler = Sampler(
        path=out / "timeseries.jsonl",
        redis_url=redis_url,
        database_url=database_url,
        provider_url=provider_url,
        processes={**processes, "driver": os.getpid()},
        clock=clock,
        run_started_at=run_started_at,
        driver_state=lambda: {
            "sessions": driver.active_sessions,
            "turns": driver.active_turns,
            "phase": driver.phase.name,
            "student_fallbacks": driver.pool.fallbacks,
        },
    )
    async with httpx.AsyncClient(timeout=5.0) as control:
        offset = (await control.get(f"{provider_url}/_sim/metrics")).json()["elapsed"]
    (out / "clock.json").write_text(json.dumps({"provider_elapsed_at_run_start": offset}), "utf-8")
    sampling = asyncio.create_task(sampler.run())
    try:
        await driver.run()
    finally:
        sampler.stop()
        await sampling


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("scenario")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=None, help="Overrides the scenario's.")
    parser.add_argument("--allow-egress", action="store_true")
    parser.add_argument(
        "--run-id",
        default=None,
        help="The CI run this belongs to, recorded in the manifest. The workflow passes "
        "$GITHUB_RUN_ID; a local run leaves it unset.",
    )
    arguments = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # One line per simulated request would be the load generator's largest CPU cost.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    scenario = scenario_named(arguments.scenario)
    if arguments.seed is None:
        arguments.seed = scenario.seed
    out: Path = arguments.out
    logs = out / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    settings = load_settings(Environment.LOCAL)
    database_url = settings.database_url
    redis_url = settings.redis_url
    if not database_url or not redis_url:
        raise RunError("DATABASE_URL and REDIS_URL must both be set.")

    manifest: dict[str, Any] = {
        "scenario": scenario.as_json(),
        "seed": arguments.seed,
        "started_at": datetime.now(UTC).isoformat(),
        "runner": runner_facts(arguments.run_id),
        "evidence": [fingerprint(path) for path in EVIDENCE_FILES],
        "topology": ["api-1", "api-2", *(role for role, _ in TOPOLOGY)],
    }
    manifest["open_files"] = raise_open_file_limit()
    egress = egress_blocked()
    manifest["egress"] = egress
    if any(result == "connected" for result in egress.values()) and not arguments.allow_egress:
        (out / "manifest.json").write_text(json.dumps(manifest, indent=2), "utf-8")
        raise RunError(f"Outbound internet is reachable ({egress}); refusing to run.")

    environment = backend_environment(database_url, redis_url)
    migrate(environment)
    key = SigningKey.generate()
    key.save(out / "signing-key.json")

    started: list[Started] = []
    try:
        started.append(
            start(
                "provider",
                (
                    "-m",
                    "tools.capacity_sim.provider",
                    "--port",
                    str(PROVIDER_PORT),
                    "--run-dir",
                    str(out),
                    "--seed",
                    str(arguments.seed),
                ),
                environment,
                logs,
            )
        )
        asyncio.run(wait_until(f"http://127.0.0.1:{PROVIDER_PORT}/_sim/metrics", STARTUP_SECONDS))

        settings = load_settings(Environment.LOCAL).model_copy(
            update={"database_url": database_url}
        )
        count = scenario.required_users()
        seeded_at = time.monotonic()
        students = asyncio.run(
            seeding.seed(settings, count, dict(scenario.tier_shares), arguments.seed)
        )
        seeding.save(students, out / "students.json")
        manifest["students"] = {"count": count, "seconds": round(time.monotonic() - seeded_at, 1)}
        run_started_at = datetime.now(UTC) - timedelta(seconds=5)

        for index, port in enumerate(API_PORTS, start=1):
            started.append(
                start(
                    f"api-{index}",
                    (
                        "-m",
                        "uvicorn",
                        "eulen.main:create_app",
                        "--factory",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(port),
                    ),
                    environment,
                    logs,
                )
            )
        for role, command in TOPOLOGY:
            started.append(start(role, command, environment, logs))
        for port in API_PORTS:
            asyncio.run(wait_until(f"http://127.0.0.1:{port}/health/ready", STARTUP_SECONDS))
        manifest["preflight"] = asyncio.run(
            preflight(key, students, f"http://127.0.0.1:{API_PORTS[0]}")
        )
        dead = [each.role for each in started if each.process.poll() is not None]
        if dead:
            raise RunError(f"Processes exited before the scenario began: {dead}")

        asyncio.run(
            play(
                scenario,
                students,
                key,
                out,
                {each.role: each.process.pid for each in started},
                database_url,
                redis_url,
                arguments.seed,
                run_started_at,
            )
        )
        manifest["exited_during_run"] = [
            each.role for each in started if each.process.poll() is not None
        ]
    except RunError as error:
        manifest["failure"] = str(error)
        raise
    finally:
        with contextlib.suppress(httpx.HTTPError):
            httpx.post(f"http://127.0.0.1:{PROVIDER_PORT}/_sim/flush", timeout=60.0)
        manifest["exit_codes"] = stop(started)
        manifest["database"] = asyncio.run(database_facts(database_url))
        manifest["sweeper_closures"] = sweeper_closures(logs)
        manifest["finished_at"] = datetime.now(UTC).isoformat()
        (out / "signing-key.json").unlink(missing_ok=True)
        (out / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str), "utf-8")
    return 0


__all__ = [
    "API_PORTS",
    "PROVIDER_PORT",
    "TOPOLOGY",
    "RunError",
    "backend_environment",
    "egress_blocked",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
