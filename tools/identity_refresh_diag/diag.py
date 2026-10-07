"""Run `python -m tools.identity_refresh_diag.diag --out out` against a Docker daemon.

See `tools/identity_refresh_diag/__init__.py` for what each measurement is and why it is taken.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import httpx2

from tools.identity_bakeoff import pki
from tools.identity_bakeoff.candidates.base import PASSWORD, Environment, Tokens
from tools.identity_bakeoff.candidates.supabase import _HOOK_SQL, SupabaseAuth
from tools.identity_bakeoff.dockerx import (
    CgroupReading,
    adocker,
    cgroup_delta,
    create_network,
    remove_network,
)
from tools.identity_bakeoff.flows import Browser, Mailpit, MockControl
from tools.identity_bakeoff.mock_providers import ALL_HOSTS

logger = logging.getLogger("refresh_diag")

DATABASE_NETWORK: Final = "diag-refresh"
DATABASE_USER: Final = "postgres"
DATABASE_NAME: Final = "postgres"
SIGN_IN_CONCURRENCY: Final = 8
USERS: Final = 40
WARMUPS_PER_CHAIN: Final = 2
SAMPLE_SECONDS: Final = 2.0
SAMPLER_APP: Final = "diag_sampler"

# The hook the bake-off configures, with the body replaced by one that reads nothing. It separates
# the hook's own query from the claim validation GoTrue runs around any hook call: both remain. The
# language and the volatility are unchanged, so the body is the only difference.
NOOP_HOOK_SQL: Final = """
create or replace function public.custom_access_token_hook(event jsonb)
returns jsonb language plpgsql stable as $$
begin
  return event;
end;
$$;
grant execute on function public.custom_access_token_hook to supabase_auth_admin;
"""

# Every statement, so the database's share of a phase is measured rather than assumed. The volume is
# bounded by the phase's operation count.
INSTRUMENTATION: Final = (
    "alter system set log_min_duration_statement = 0",
    "alter system set log_line_prefix = '%m [%p] %a %u %d'",
    "alter system set track_io_timing = on",
    "alter system set log_lock_waits = on",
    "select pg_reload_conf()",
)

SETTINGS_SQL: Final = (
    "select name || '=' || setting from pg_settings where name in ("
    "'synchronous_commit', 'log_min_duration_statement', 'track_io_timing', 'shared_buffers', "
    "'max_connections', 'wal_sync_method', 'fsync', 'full_page_writes', 'log_lock_waits', "
    "'commit_delay', 'shared_preload_libraries', 'max_wal_size')"
)
IO_SQL: Final = (
    # Every column is coalesced: a group whose IO happened before `track_io_timing` was turned on
    # has NULL times, and `sum(NULL)` prints as an empty field rather than as zero.
    "select backend_type, object, context, coalesce(sum(fsyncs), 0), "
    "coalesce(sum(fsync_time), 0)::bigint, coalesce(sum(reads), 0), "
    "coalesce(sum(read_time), 0)::bigint, coalesce(sum(writes), 0), "
    "coalesce(sum(write_time), 0)::bigint from pg_stat_io "
    "group by 1, 2, 3 order by 1, 2, 3"
)
DATABASE_SQL: Final = (
    "select xact_commit, xact_rollback, blks_read, blks_hit, temp_bytes, deadlocks "
    "from pg_stat_database where datname = 'postgres'"
)
ACTIVITY_SQL: Final = (
    "select coalesce(state, '-'), coalesce(wait_event_type, '-'), coalesce(wait_event, '-'), "
    "coalesce(application_name, '-'), count(*) from pg_stat_activity "
    "where datname = 'postgres' group by 1, 2, 3, 4 order by 5 desc"
)

DURATION_RE: Final = re.compile(
    r"^.*?\[\d+\] (?P<app>[^ ]*) (?P<user>[^ ]+) (?P<db>[^ ]+) LOG:\s+"
    r"duration: (?P<ms>[\d.]+) ms\s+(?P<rest>.*)$"
)
STATEMENT_RE: Final = re.compile(
    r"^(?:(?P<phase>parse|bind|execute) <[^>]*>|statement):\s*(?P<sql>.*)$"
)
LOCK_RE: Final = re.compile(r"(still waiting for [A-Za-z ]+|acquired [A-Za-z ]+after [\d.]+ ms)")


@dataclass(frozen=True, slots=True)
class Phase:
    """One measurement window: one configuration, one concurrency, one operation count."""

    label: str
    operations: int
    concurrency: int
    env: dict[str, str] = field(default_factory=dict)
    hook: str = "current"
    sql_before: tuple[str, ...] = ()
    sql_after: tuple[str, ...] = ()


PHASES: Final[tuple[Phase, ...]] = (
    # The sweep. If one connection already takes about 1.1 s, the cost is paid per operation; if one
    # connection takes tens of milliseconds and sixteen take about 1.1 s, one resource is shared.
    Phase("sweep_c1", 40, 1),
    Phase("sweep_c4", 80, 4),
    Phase("sweep_c16", 320, 16),
    Phase("sweep_c32", 320, 32),
    # The reference again, before anything has changed a server setting, so the pair brackets drift.
    Phase("sweep_c16_repeat", 320, 16),
    # Attribute the cost, one variable at a time.
    Phase("hook_off_c16", 320, 16, env={"GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_ENABLED": "false"}),
    Phase("hook_noop_c16", 320, 16, hook="noop"),
    # Last: it is the only phase that changes a Postgres setting, and nothing after it reads one.
    Phase(
        "commit_off_c16",
        320,
        16,
        sql_before=("alter system set synchronous_commit = off", "select pg_reload_conf()"),
        sql_after=("alter system set synchronous_commit = on", "select pg_reload_conf()"),
    ),
)


class DiagAuth(SupabaseAuth):
    """The bake-off's own driver with a per-phase environment overlay.

    Nothing else differs: the images, the container limits and every other variable in
    `_environment()` come from the driver the bake-off scored, so an operation costs the same here
    as it cost there.
    """

    def __init__(self, env: Environment) -> None:
        super().__init__(env)
        self.extra: dict[str, str] = {}

    def _environment(self) -> dict[str, str]:
        environment = super()._environment()
        environment.update(self.extra)
        return environment


# --------------------------------------------------------------------------------------- postgres


async def query(cand: SupabaseAuth, sql: str) -> str:
    """One statement, unaligned, through the candidate's Postgres.

    `PGAPPNAME` marks these connections so their own statements can be excluded from a phase's
    statement log, which is what keeps the instrument from measuring itself.
    """
    return await adocker(
        "exec",
        "-e",
        f"PGAPPNAME={SAMPLER_APP}",
        cand.database_container.name,
        "psql",
        "-U",
        DATABASE_USER,
        "-d",
        DATABASE_NAME,
        "-t",
        "-A",
        "-F",
        "|",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        sql,
    )


def rows(text: str) -> list[list[str]]:
    return [line.split("|") for line in text.strip().splitlines() if line.strip()]


async def io_counters(cand: SupabaseAuth) -> dict[str, list[int]]:
    counters: dict[str, list[int]] = {}
    for row in rows(await query(cand, IO_SQL)):
        counters[" | ".join(row[:3])] = [int(value) for value in row[3:]]
    return counters


async def database_counters(cand: SupabaseAuth) -> dict[str, int]:
    parsed = rows(await query(cand, DATABASE_SQL))
    if not parsed:
        return {}
    names = ("xact_commit", "xact_rollback", "blks_read", "blks_hit", "temp_bytes", "deadlocks")
    return dict(zip(names, (int(value) for value in parsed[0]), strict=True))


async def settings(cand: SupabaseAuth) -> dict[str, str]:
    found: dict[str, str] = {}
    for row in rows(await query(cand, SETTINGS_SQL)):
        name, separator, value = row[0].partition("=")
        if separator:
            found[name] = value
    return found


class Sampler:
    """Postgres's own view of its backends, sampled while a phase runs.

    Several samples of a twenty-second window describe a steady state; one would not. The cost is a
    query every two seconds against a database limited to one CPU, which is under one per cent.
    """

    def __init__(self, cand: SupabaseAuth) -> None:
        self._cand = cand
        self.samples: list[list[list[str]]] = []
        self._task: asyncio.Task[None] | None = None

    async def _loop(self) -> None:
        while True:
            try:
                self.samples.append(rows(await query(self._cand, ACTIVITY_SQL)))
            except Exception:
                logger.debug("an activity sample failed", exc_info=True)
            await asyncio.sleep(SAMPLE_SECONDS)

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def summary(self) -> dict[str, int]:
        """How often each `(state, wait type, wait event, application)` was seen."""
        counts: dict[str, int] = {}
        for sample in self.samples:
            for row in sample:
                key = " | ".join(row[:4])
                counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: -item[1]))


# ------------------------------------------------------------------------------------------ logs


def normalize(sql: str) -> str:
    return re.sub(r"\d+", "N", " ".join(sql.split()))[:110]


def parse_statements(text: str, *, exclude_app: str) -> dict[str, Any]:
    """Every statement Postgres timed in `text`, grouped by its normalized text."""
    statements: dict[str, dict[str, float]] = {}
    waits: dict[str, int] = {}
    for line in text.splitlines():
        match = DURATION_RE.match(line)
        if match is None:
            wait = LOCK_RE.search(line)
            if wait is not None:
                waits[wait.group(1)] = waits.get(wait.group(1), 0) + 1
            continue
        if match.group("app") == exclude_app:
            continue
        parsed = STATEMENT_RE.match(match.group("rest"))
        if parsed is None:
            kind, sql = "other", match.group("rest")
        else:
            kind, sql = parsed.group("phase") or "other", parsed.group("sql")
        key = f"{kind} {normalize(sql)}"
        entry = statements.setdefault(key, {"calls": 0.0, "total_ms": 0.0, "max_ms": 0.0})
        milliseconds = float(match.group("ms"))
        entry["calls"] += 1
        entry["total_ms"] += milliseconds
        entry["max_ms"] = max(entry["max_ms"], milliseconds)
    return {"statements": statements, "lock_waits": waits}


def parse_handler_durations(text: str) -> dict[str, Any]:
    """GoTrue's own `duration`, in ms, for the `/token` requests it logged in `text`."""
    durations: list[float] = []
    statuses: dict[str, int] = {}
    grants: dict[str, int] = {}
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        try:
            entry: Any = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("msg") != "request completed":
            continue
        if entry.get("path") != "/token":
            continue
        duration = entry.get("duration")
        if isinstance(duration, int | float):
            durations.append(float(duration) / 1e6)
        status = str(entry.get("status"))
        statuses[status] = statuses.get(status, 0) + 1
        grant = str(entry.get("grant_type", "-"))
        grants[grant] = grants.get(grant, 0) + 1
    return {
        "requests": len(durations),
        "statuses": statuses,
        "grants": grants,
        "handler_ms": percentiles(durations),
    }


def percentiles(values: list[float]) -> dict[str, float]:
    if not values:
        return {}
    ordered = sorted(values)
    return {
        "mean": round(statistics.fmean(ordered), 2),
        "p50": round(quantile(ordered, 0.50), 2),
        "p95": round(quantile(ordered, 0.95), 2),
        "p99": round(quantile(ordered, 0.99), 2),
        "max": round(ordered[-1], 2),
    }


def quantile(ordered: list[float], q: float) -> float:
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


# ----------------------------------------------------------------------------------------- phases


def cpu_reading(cpu_usec: int) -> CgroupReading:
    """A `CgroupReading` carrying only its CPU counter, which is all `cgroup_delta` reads here."""
    return CgroupReading(
        t=time.time(), cpu_usec=cpu_usec, memory_current=0, memory_peak=0, memory_anon=0
    )


async def snapshot(cand: SupabaseAuth) -> dict[str, Any]:
    identity = await cand.identity_container.cgroup()
    database = await cand.database_container.cgroup()
    return {
        "idp_cpu_usec": identity.cpu_usec if identity else 0,
        "db_cpu_usec": database.cpu_usec if database else 0,
        "io": await io_counters(cand),
        "database": await database_counters(cand),
    }


async def sign_in_all(
    cand: SupabaseAuth, users: list[tuple[str, str]]
) -> tuple[list[float], list[Tokens]]:
    """Sign every user in at the suite's own concurrency; return the latencies and the sessions."""
    semaphore = asyncio.Semaphore(SIGN_IN_CONCURRENCY)
    sessions: list[Tokens | None] = [None] * len(users)
    latencies: list[float] = []

    async def one(index: int) -> None:
        async with semaphore:
            started = time.monotonic()
            sessions[index] = await cand.sign_in(*users[index])
            latencies.append((time.monotonic() - started) * 1000)

    await asyncio.gather(*(one(index) for index in range(len(users))))
    if any(session is None for session in sessions):
        raise RuntimeError("a sign-in produced no session")
    return latencies, [session for session in sessions if session is not None]


async def run_phase(cand: DiagAuth, phase: Phase, index: int) -> dict[str, Any]:
    logger.info("phase %s", phase.label)
    if phase.hook == "noop":
        await cand._psql(NOOP_HOOK_SQL)
    elif phase.hook == "current":
        await cand._psql(_HOOK_SQL)
    cand.extra = dict(phase.env)
    boot_seconds = await cand._run_identity()
    for statement in phase.sql_before:
        await query(cand, statement)
    effective = await settings(cand)

    tag = f"{index}{phase.label}"
    users = [(f"diag{tag}{n}@students.test", PASSWORD) for n in range(USERS)]
    semaphore = asyncio.Semaphore(SIGN_IN_CONCURRENCY)

    async def create(email: str, password: str) -> None:
        async with semaphore:
            await cand.create_user(email, password)

    await asyncio.gather(*(create(email, password) for email, password in users))
    sign_in_latencies, sessions = await sign_in_all(cand, users)

    chains = min(phase.concurrency, USERS)
    per_chain = max(1, phase.operations // chains)
    tokens = dict(zip(range(chains), sessions, strict=False))

    async def warm(chain: int) -> None:
        for _ in range(WARMUPS_PER_CHAIN):
            tokens[chain] = await cand.refresh(tokens[chain])

    await asyncio.gather(*(warm(chain) for chain in range(chains)))

    identity_log_lines = (await cand.identity_container.logs()).splitlines()
    database_log_lines = (await cand.database_container.logs()).splitlines()
    before = await snapshot(cand)
    sampler = Sampler(cand)
    sampler.start()

    latencies: list[float] = []
    failures: list[str] = []

    async def chain_run(chain: int) -> None:
        token = tokens[chain]
        local: list[float] = []
        for _ in range(per_chain):
            started = time.monotonic()
            try:
                token = await cand.refresh(token)
            except Exception as error:
                failures.append(f"{type(error).__name__}: {error}"[:160])
                break
            local.append((time.monotonic() - started) * 1000)
        latencies.extend(local)

    started = time.monotonic()
    await asyncio.gather(*(chain_run(chain) for chain in range(chains)))
    wall_seconds = time.monotonic() - started
    await sampler.stop()
    after = await snapshot(cand)
    handler = parse_handler_durations(
        "\n".join((await cand.identity_container.logs()).splitlines()[len(identity_log_lines) :])
    )
    statements = parse_statements(
        "\n".join((await cand.database_container.logs()).splitlines()[len(database_log_lines) :]),
        exclude_app=SAMPLER_APP,
    )
    for statement in phase.sql_after:
        await query(cand, statement)

    requests = len(latencies)
    identity_cpu = cgroup_delta(
        cpu_reading(before["idp_cpu_usec"]), cpu_reading(after["idp_cpu_usec"])
    )
    database_cpu = cgroup_delta(
        cpu_reading(before["db_cpu_usec"]), cpu_reading(after["db_cpu_usec"])
    )
    total_statement_ms = sum(entry["total_ms"] for entry in statements["statements"].values())
    execute_ms = sum(
        entry["total_ms"]
        for key, entry in statements["statements"].items()
        if key.startswith("execute ")
    )
    io_delta = {
        key: [after["io"][key][column] - before["io"][key][column] for column in range(6)]
        for key in after["io"].keys() & before["io"].keys()
    }
    divisor = max(requests, 1)
    result: dict[str, Any] = {
        "label": phase.label,
        "concurrency": chains,
        "operations_per_chain": per_chain,
        "requests": requests,
        "expected_requests": chains * per_chain,
        "failures": failures,
        "boot_seconds": round(boot_seconds, 2),
        "env_overrides": dict(phase.env),
        "hook": phase.hook,
        "postgres_settings": effective,
        "wall_seconds": round(wall_seconds, 3),
        "per_second": round(requests / max(wall_seconds, 0.001), 2),
        "client_ms": percentiles(latencies),
        "handler": handler,
        "sign_in_ms": percentiles(sign_in_latencies),
        "identity_cpu_seconds": identity_cpu.get("cpu_seconds"),
        "database_cpu_seconds": database_cpu.get("cpu_seconds"),
        "identity_cpu_ms_per_op": round(identity_cpu.get("cpu_seconds", 0.0) * 1000 / divisor, 2),
        "database_cpu_ms_per_op": round(database_cpu.get("cpu_seconds", 0.0) * 1000 / divisor, 2),
        "database_ms_per_op": round(total_statement_ms / divisor, 2),
        "database_execute_ms_per_op": round(execute_ms / divisor, 2),
        "fsyncs_per_op": round(sum(value[0] for value in io_delta.values()) / divisor, 3),
        "fsync_ms_per_op": round(sum(value[1] for value in io_delta.values()) / divisor, 3),
        "database_counters": {
            key: after["database"][key] - before["database"][key]
            for key in after["database"].keys() & before["database"].keys()
        },
        "io": io_delta,
        "statements": statements["statements"],
        "lock_waits": statements["lock_waits"],
        "activity": sampler.summary(),
        "activity_samples": len(sampler.samples),
    }
    logger.info(
        "%s: %s ops in %.1fs = %s/s | client p50 %s | handler p50 %s | gotrue %s ms/op cpu | "
        "postgres %s ms/op cpu | %s ms/op db | %s fsyncs/op",
        phase.label,
        requests,
        wall_seconds,
        result["per_second"],
        result["client_ms"].get("p50"),
        handler["handler_ms"].get("p50"),
        result["identity_cpu_ms_per_op"],
        result["database_cpu_ms_per_op"],
        result["database_ms_per_op"],
        result["fsyncs_per_op"],
    )
    return result


# ----------------------------------------------------------------------------------------- report

PHASE_COLUMNS: Final = (
    "| Phase | C | Ops | Per s | Client p50 | Handler p50 | Queue ms | Gotrue CPU ms/op | "
    "Postgres CPU ms/op | DB ms/op | Fsyncs/op | Fsync ms/op |"
)


def render(phases: list[dict[str, Any]], postgres_settings: dict[str, str]) -> str:
    lines = [
        "# Why GoTrue's refresh grant is slow",
        "",
        "## Phases",
        "",
        PHASE_COLUMNS,
        "|" + "---|" * 12,
    ]
    for phase in phases:
        client = phase["client_ms"].get("p50")
        handler = phase["handler"]["handler_ms"].get("p50")
        queue = None if client is None or handler is None else round(client - handler, 1)
        lines.append(
            f"| {phase['label']} | {phase['concurrency']} | {phase['requests']} | "
            f"{phase['per_second']} | {client} | {handler} | {queue} | "
            f"{phase['identity_cpu_ms_per_op']} | {phase['database_cpu_ms_per_op']} | "
            f"{phase['database_ms_per_op']} | {phase['fsyncs_per_op']} | "
            f"{phase['fsync_ms_per_op']} |"
        )
    lines += ["", "## Postgres settings", ""]
    lines += [f"- `{key}` = `{value}`" for key, value in sorted(postgres_settings.items())]
    for phase in phases:
        lines += [
            "",
            f"## {phase['label']}",
            "",
            f"- {phase['requests']} requests in {phase['wall_seconds']} s at concurrency "
            f"{phase['concurrency']}; {phase['per_second']}/s; failures {phase['failures']}",
            f"- client ms: {phase['client_ms']}",
            f"- effective: synchronous_commit="
            f"{phase['postgres_settings'].get('synchronous_commit')}, hook={phase['hook']}, "
            f"environment overrides {phase['env_overrides']}",
            f"- GoTrue handler ms: {phase['handler']['handler_ms']} over "
            f"{phase['handler']['requests']} logged requests, "
            f"statuses {phase['handler']['statuses']}",
            f"- sign-in ms (40 at concurrency 8): {phase['sign_in_ms']}",
            f"- commits: {phase['database_counters'].get('xact_commit')}, "
            f"deadlocks: {phase['database_counters'].get('deadlocks')}, "
            f"lock waits: {phase['lock_waits']}",
            f"- activity samples: {phase['activity_samples']}; backends most seen first: "
            + ", ".join(f"{key} x{value}" for key, value in list(phase["activity"].items())[:6]),
            "",
            "| Statement | Calls/op | Total ms/op | Max ms |",
            "|---|---|---|---|",
        ]
        top = sorted(phase["statements"].items(), key=lambda item: -item[1]["total_ms"])[:18]
        for key, entry in top:
            divisor = phase["requests"] or 1
            lines.append(
                f"| `{key}` | {entry['calls'] / divisor:.2f} | "
                f"{entry['total_ms'] / divisor:.2f} | {entry['max_ms']:.2f} |"
            )
    lines.append("")
    return "\n".join(lines)


async def run(out: Path) -> int:
    out.mkdir(parents=True, exist_ok=True)
    certs = out / "certs"
    pki.write_authority_and_server(certs, list(ALL_HOSTS))
    pki.write_apple_team_key(certs)
    http = httpx2.AsyncClient(timeout=120.0)
    environment = Environment(
        work=out,
        certs=certs,
        network=DATABASE_NETWORK,
        mock_tls_port=8443,
        browser=Browser(certs / pki.CA_FILE, 8443),
        mail=Mailpit("http://127.0.0.1:8025"),
        mock=MockControl("http://127.0.0.1:8081"),
        http=http,
    )
    await create_network(DATABASE_NETWORK)
    cand = DiagAuth(environment)
    phases: list[dict[str, Any]] = []
    postgres_settings: dict[str, str] = {}
    try:
        logger.info("boot: %s", await cand.start())
        for statement in INSTRUMENTATION:
            await query(cand, statement)
        postgres_settings = await settings(cand)
        logger.info("effective settings: %s", postgres_settings)
        for index, phase in enumerate(PHASES):
            phases.append(await run_phase(cand, phase, index))
            (out / "diag.json").write_text(
                json.dumps({"settings": postgres_settings, "phases": phases}, indent=1),
                encoding="utf-8",
            )
    finally:
        await cand.identity_container.stop()
        await cand.stop()
        await remove_network(DATABASE_NETWORK)
        await environment.browser.aclose()
        await environment.mail.aclose()
        await environment.mock.aclose()
        await http.aclose()
    (out / "diag.md").write_text(render(phases, postgres_settings), encoding="utf-8")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    raise SystemExit(asyncio.run(run(args.out.resolve())))


if __name__ == "__main__":
    main()
