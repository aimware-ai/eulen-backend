"""Measure GoTrue's refresh grant and attribute every millisecond of it.

See `tools/identity_refresh_diag/__init__.py` for the method. This second version exists because the
first one isolated the resource ("one Postgres vCPU at about 79 ms of CPU per refresh, and a
throughput that does not move from concurrency 1 to 32") while leaving the work unnamed. Five
additions name it:

* `pg_stat_statements`, with `shared_preload_libraries` set on the container this module starts, so
  every statement is counted with its own execution time, block accesses and row counts. The view is
  reset at the start of each window so its contents *are* the window.
* `pg_stat_wal`, which is where commit durability is actually reported: WAL bytes, writes and syncs.
  The earlier version read `pg_stat_io`, whose rows never carry a WAL object, and so reported zero
  fsyncs for a run that committed 20 times per refresh.
* `pg_stat_user_tables` and `pg_stat_user_indexes`, so a sequential scan is visible as a sequential
  scan rather than inferred from a buffer count.
* `pg_stat_database.active_time`, the database's own measure of time spent executing statements.
* An idle control phase, which separates work the refresh asks for from work the server does anyway.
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
from tools.identity_bakeoff.candidates.supabase import _HOOK_SQL, _ROLES_SQL, SupabaseAuth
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
PROBE_APP: Final = "diag_probe"
MARKER: Final = "/* diag_refresh_diag */"
"""Every statement this module issues carries `MARKER`, which is how the statement log excludes the
instrument's own traffic by content, rather than by a log prefix the server may or may not have."""

DATABASE_COMMAND: Final = (
    "postgres",
    "-c",
    "shared_preload_libraries=pg_stat_statements",
    "-c",
    "pg_stat_statements.track=all",
    "-c",
    "pg_stat_statements.track_planning=on",
    "-c",
    "track_io_timing=on",
)
"""`pg_stat_statements` is a postmaster-level library, so the diagnostic starts Postgres itself to
preload it; everything else about the container — image, limits, network alias, roles and hook SQL —
is the bake-off driver's own. `track_planning` is on because planning is not execution, and the
refresh path's cost is not in execution."""

NOOP_HOOK_SQL: Final = """
create or replace function public.custom_access_token_hook(event jsonb)
returns jsonb language plpgsql stable as $$
begin
  return event;
end;
$$;
grant execute on function public.custom_access_token_hook to supabase_auth_admin;
"""

INSTRUMENTATION: Final = (
    "create extension if not exists pg_stat_statements",
    "create table if not exists public.diag_probe (n int)",
    "alter system set log_min_duration_statement = 0",
    "alter system set log_line_prefix = '%m [%p] %a %u %d'",
    "alter system set track_io_timing = on",
    "alter system set log_lock_waits = on",
    "select pg_reload_conf()",
)

SETTINGS_SQL: Final = (
    "select name || '=' || setting from pg_settings where name in ("
    "'synchronous_commit', 'log_min_duration_statement', 'log_line_prefix', 'track_io_timing', "
    "'shared_buffers', 'max_connections', 'wal_sync_method', 'fsync', 'full_page_writes', "
    "'log_lock_waits', 'commit_delay', 'shared_preload_libraries', 'max_wal_size', 'autovacuum')"
)
DATABASE_SQL: Final = (
    "select xact_commit, xact_rollback, blks_read, blks_hit, temp_bytes, deadlocks, "
    "blk_read_time::bigint, blk_write_time::bigint, active_time::bigint, session_time::bigint "
    "from pg_stat_database where datname = 'postgres'"
)
WAL_SQL: Final = (
    "select wal_records, wal_fpi, wal_bytes, wal_buffers_full, wal_write, wal_sync, "
    "wal_write_time::bigint, wal_sync_time::bigint from pg_stat_wal"
)
STATEMENTS_SQL: Final = (
    "select calls, total_exec_time::bigint, mean_exec_time::bigint, "
    "coalesce(total_plan_time, 0)::bigint, coalesce(mean_plan_time, 0)::bigint, "
    "rows, shared_blks_hit, shared_blks_read, "
    r"left(regexp_replace(query, '\s+', ' ', 'g'), 150) "
    "from pg_stat_statements where dbid = (select oid from pg_database where datname = 'postgres') "
    "order by total_exec_time + total_plan_time desc"
)
TABLES_SQL: Final = (
    "select relname, seq_scan, seq_tup_read, coalesce(idx_scan, 0), n_tup_ins, n_tup_upd, "
    "n_tup_del, n_tup_hot_upd from pg_stat_user_tables order by relname"
)
INDEXES_SQL: Final = (
    "select indexrelname, coalesce(idx_scan, 0) from pg_stat_user_indexes order by indexrelname"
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
ANY_DURATION_RE: Final = re.compile(r"duration: (?P<ms>[\d.]+) ms\s+(?P<rest>.*)$")
STATEMENT_RE: Final = re.compile(
    r"^(?:(?P<phase>parse|bind|execute)\b[^:]*:|statement:)\s*(?P<sql>.*)$"
)
"""Postgres writes `parse <unnamed>: …`, `bind <unnamed>: …`, `execute <unnamed>: …`,
`execute fetch from <unnamed>: …` or `statement: …` before the statement itself, so the phase is
whatever word comes first and the statement is whatever follows the first colon."""
LOCK_RE: Final = re.compile(r"((?:still waiting for|acquired) .*? after [\d.]+ ms)")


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
    idle_seconds: float = 0.0
    probe: str = ""
    """When set, the window runs this statement `operations` times from one psql connection in
    autocommit mode. That prices the environment's own per-statement and per-commit cost with no
    identity provider involved, which is what separates "GoTrue asks for too little" from "every
    statement here is expensive"."""

    postgres_cpus: float | None = None
    """The CPU share to set on the Postgres container for this phase, when that is the variable
    under test: throughput that tracks this number is a saturated CPU, and one that ignores it
    is something else."""


PHASES: Final[tuple[Phase, ...]] = (
    # What does the server cost when nobody is asking? Anything a load phase costs above this is the
    # load's own work.
    Phase("idle_30s", 0, 1, idle_seconds=30.0),
    # What does this environment charge for one statement in its own transaction, and for a commit?
    Phase("probe_select_200", 200, 1, probe="select 1"),
    Phase("probe_insert_200", 200, 1, probe="insert into public.diag_probe (n) values (1)"),
    # The floor: one connection, no queueing, and the whole cost of one refresh visible at once.
    Phase("sweep_c1", 40, 1),
    # The causal test. If each refresh costs a fixed amount of Postgres CPU, throughput is that
    # share divided by that amount, and halving or doubling the share must halve or double the
    # throughput. A phase that ignores its own limit would knock the explanation down.
    Phase("postgres_half_c16", 320, 16, postgres_cpus=0.5),
    Phase("postgres_one_c16", 320, 16, postgres_cpus=1.0),
    Phase("postgres_two_c16", 320, 16, postgres_cpus=2.0),
    Phase("postgres_four_c16", 320, 16, postgres_cpus=4.0),
    Phase("postgres_one_c16_repeat", 320, 16, postgres_cpus=1.0),
)


class DiagAuth(SupabaseAuth):
    """The bake-off's driver, with the database preloaded for measurement and an env overlay.

    `start` is the driver's own sequence — same image, limits, aliases, roles and hook SQL — with
    one addition: the Postgres command that preloads `pg_stat_statements`. It cannot be enabled any
    other way, and the alternative (editing the driver the bake-off scored) would change the thing
    being measured.
    """

    def __init__(self, env: Environment) -> None:
        super().__init__(env)
        self.extra: dict[str, str] = {}

    def _environment(self) -> dict[str, str]:
        environment = super()._environment()
        environment.update(self.extra)
        return environment

    async def start(self) -> dict[str, Any]:
        boot: dict[str, Any] = {}
        await self._db.start(
            network=self.env.network,
            aliases=["db"],
            env={"POSTGRES_PASSWORD": "postgres", "POSTGRES_DB": "postgres"},
            cpus=1.0,
            memory="1g",
            command=list(DATABASE_COMMAND),
        )
        self.containers.append(self._db)
        for _ in range(60):
            if "accepting" in await adocker(
                "exec", self._db.name, "pg_isready", "-U", "postgres", check=False
            ):
                break
            await asyncio.sleep(1.0)
        await self._psql(_ROLES_SQL)
        await self._psql(_HOOK_SQL)
        boot["seconds_to_ready"] = round(await self._run_identity(), 2)
        return boot


# --------------------------------------------------------------------------------------- postgres


async def query(cand: SupabaseAuth, sql: str) -> str:
    """One statement, unaligned, through the candidate's Postgres.

    The statement carries `MARKER`, so a phase's statement log can drop the instrument's own traffic
    by matching its text rather than by trusting a log prefix that the server may or may not have.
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
        f"{MARKER} {sql}",
    )


async def probe(cand: SupabaseAuth, statement: str, count: int) -> None:
    """Run `statement` `count` times from one connection in autocommit mode.

    `psql -c` sends one command per simple-query message and, without
    `--single-transaction`, each is its own transaction — exactly the shape the identity
    provider's statements take.
    """
    repeated: list[str] = []
    for _ in range(count):
        repeated += ["-c", f"{MARKER} {statement}"]
    await adocker(
        "exec",
        "-e",
        f"PGAPPNAME={PROBE_APP}",
        cand.database_container.name,
        "psql",
        "-U",
        DATABASE_USER,
        "-d",
        DATABASE_NAME,
        "-q",
        "-t",
        "-A",
        *repeated,
        timeout=300.0,
    )


def rows(text: str) -> list[list[str]]:
    return [line.split("|") for line in text.strip().splitlines() if line.strip()]


def numbers(row: list[str], start: int) -> list[int]:
    return [int(value) for value in row[start:]]


async def settings(cand: SupabaseAuth) -> dict[str, str]:
    found: dict[str, str] = {}
    for row in rows(await query(cand, SETTINGS_SQL)):
        name, separator, value = row[0].partition("=")
        if separator:
            found[name] = value
    return found


async def database_counters(cand: SupabaseAuth) -> dict[str, int]:
    parsed = rows(await query(cand, DATABASE_SQL))
    if not parsed:
        return {}
    names = (
        "xact_commit",
        "xact_rollback",
        "blks_read",
        "blks_hit",
        "temp_bytes",
        "deadlocks",
        "blk_read_time_ms",
        "blk_write_time_ms",
        "active_time_ms",
        "session_time_ms",
    )
    return dict(zip(names, numbers(parsed[0], 0), strict=True))


async def wal_counters(cand: SupabaseAuth) -> dict[str, int]:
    parsed = rows(await query(cand, WAL_SQL))
    if not parsed:
        return {}
    names = (
        "wal_records",
        "wal_fpi",
        "wal_bytes",
        "wal_buffers_full",
        "wal_write",
        "wal_sync",
        "wal_write_time_ms",
        "wal_sync_time_ms",
    )
    return dict(zip(names, numbers(parsed[0], 0), strict=True))


async def table_counters(cand: SupabaseAuth) -> dict[str, list[int]]:
    counters: dict[str, list[int]] = {}
    for row in rows(await query(cand, TABLES_SQL)):
        counters[row[0]] = numbers(row, 1)
    return counters


async def index_counters(cand: SupabaseAuth) -> dict[str, list[int]]:
    return {row[0]: numbers(row, 1) for row in rows(await query(cand, INDEXES_SQL))}


async def statements(cand: SupabaseAuth) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for row in rows(await query(cand, STATEMENTS_SQL)):
        found.append(
            {
                "calls": int(row[0]),
                "total_ms": int(row[1]),
                "mean_ms": int(row[2]),
                "total_plan_ms": int(row[3]),
                "mean_plan_ms": int(row[4]),
                "rows": int(row[5]),
                "blks_hit": int(row[6]),
                "blks_read": int(row[7]),
                "query": row[8],
            }
        )
    return found


class Sampler:
    """Postgres's own view of its backends, sampled while a phase runs."""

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
        counts: dict[str, int] = {}
        for sample in self.samples:
            for row in sample:
                key = " | ".join(row[:4])
                counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: -item[1]))


# ------------------------------------------------------------------------------------------ logs


def normalize(sql: str) -> str:
    return re.sub(r"\d+", "N", " ".join(sql.split()))[:110]


def parse_statements(text: str, *, exclude: str) -> dict[str, Any]:
    """Every statement Postgres timed in `text`, grouped by its normalized text.

    Two counts are reported as well as the grouping: how many lines matched this module's
    pattern for a prefixed line, and how many matched the bare `duration:` form. A zero in
    the first with a large second says the server's `log_line_prefix` is not the one that
    was configured.
    """
    statements: dict[str, dict[str, float]] = {}
    waits: dict[str, int] = {}
    matched = 0
    loose = 0
    for line in text.splitlines():
        match = DURATION_RE.match(line)
        if match is None:
            if ANY_DURATION_RE.search(line) is not None:
                loose += 1
            wait = LOCK_RE.search(line)
            if wait is not None:
                waits[wait.group(1)] = waits.get(wait.group(1), 0) + 1
            continue
        matched += 1
        if exclude in line:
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
    return {
        "statements": statements,
        "lock_waits": waits,
        "lines": len(text.splitlines()),
        "matched": matched,
        "loose_matches": loose,
    }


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
    # Set the share before any of the phase's traffic, and read it back, so the phase records the
    # limit it actually ran under rather than the one it asked for.
    postgres_cpus = None
    if phase.postgres_cpus is not None:
        await adocker("update", "--cpus", str(phase.postgres_cpus), cand.database_container.name)
        nano = await adocker(
            "inspect",
            "--format",
            "{{.HostConfig.NanoCpus}}",
            cand.database_container.name,
        )
        postgres_cpus = round(int(nano.strip()) / 1e9, 2)
    effective = await settings(cand)

    latencies: list[float] = []
    failures: list[str] = []
    sign_in_latencies: list[float] = []
    requests = 0
    chains = 0
    per_chain = 0
    if phase.idle_seconds or phase.probe:
        operations = phase.operations
    else:
        tag = f"{index}{phase.label}"
        users = [(f"diag{tag}{n}@students.test", PASSWORD) for n in range(USERS)]
        semaphore = asyncio.Semaphore(SIGN_IN_CONCURRENCY)

        async def create(email: str, password: str) -> None:
            async with semaphore:
                await cand.create_user(email, password)

        await asyncio.gather(*(create(email, password) for email, password in users))
        sign_in_latencies, sessions = await sign_in_all(cand, users)
        operations = min(phase.operations, phase.concurrency * USERS)
        chains = min(phase.concurrency, USERS)
        per_chain = max(1, operations // chains)
        tokens = dict(zip(range(chains), sessions, strict=False))

        async def warm(chain: int) -> None:
            for _ in range(WARMUPS_PER_CHAIN):
                tokens[chain] = await cand.refresh(tokens[chain])

        await asyncio.gather(*(warm(chain) for chain in range(chains)))

    identity_log_lines = (await cand.identity_container.logs()).splitlines()
    database_log_lines = (await cand.database_container.logs()).splitlines()
    await query(cand, "select pg_stat_statements_reset()")
    identity_cpu_before = await cand.identity_container.cgroup()
    database_cpu_before = await cand.database_container.cgroup()
    before: dict[str, Any] = {
        "database": await database_counters(cand),
        "wal": await wal_counters(cand),
        "tables": await table_counters(cand),
        "indexes": await index_counters(cand),
    }
    sampler = Sampler(cand)
    sampler.start()

    if phase.idle_seconds:
        started = time.monotonic()
        await asyncio.sleep(phase.idle_seconds)
        wall_seconds = time.monotonic() - started
        requests = 0
    elif phase.probe:
        started = time.monotonic()
        await probe(cand, phase.probe, phase.operations)
        wall_seconds = time.monotonic() - started
        requests = phase.operations
    else:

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
        requests = len(latencies)

    await sampler.stop()
    identity_cpu_after = await cand.identity_container.cgroup()
    database_cpu_after = await cand.database_container.cgroup()
    after: dict[str, Any] = {
        "database": await database_counters(cand),
        "wal": await wal_counters(cand),
        "tables": await table_counters(cand),
        "indexes": await index_counters(cand),
    }
    statement_log = parse_statements(
        "\n".join((await cand.database_container.logs()).splitlines()[len(database_log_lines) :]),
        exclude=MARKER,
    )
    handler = parse_handler_durations(
        "\n".join((await cand.identity_container.logs()).splitlines()[len(identity_log_lines) :])
    )
    for statement in phase.sql_after:
        await query(cand, statement)

    statements_found = await statements(cand)
    identity_cpu = cgroup_delta(identity_cpu_before, identity_cpu_after)
    database_cpu = cgroup_delta(database_cpu_before, database_cpu_after)
    divisor = max(requests, 1)
    result: dict[str, Any] = {
        "label": phase.label,
        "concurrency": phase.concurrency,
        "operations_per_chain": 0 if (phase.idle_seconds or phase.probe) else per_chain,
        "idle_seconds": phase.idle_seconds,
        "probe": phase.probe,
        "requests": requests,
        "failures": failures,
        "boot_seconds": round(boot_seconds, 2),
        "env_overrides": dict(phase.env),
        "hook": phase.hook,
        "postgres_cpus": postgres_cpus,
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
        "database_cpu_percent": round(
            database_cpu.get("cpu_seconds", 0.0) / max(wall_seconds, 0.001) * 100, 1
        ),
        "identity_cpu_percent": round(
            identity_cpu.get("cpu_seconds", 0.0) / max(wall_seconds, 0.001) * 100, 1
        ),
        "database": {
            key: after["database"][key] - before["database"][key]
            for key in after["database"].keys() & before["database"].keys()
        },
        "wal": {
            key: after["wal"][key] - before["wal"][key]
            for key in after["wal"].keys() & before["wal"].keys()
        },
        "tables": {
            name: [
                a - b for a, b in zip(after["tables"][name], before["tables"][name], strict=True)
            ]
            for name in after["tables"].keys() & before["tables"].keys()
        },
        "indexes": {
            name: [
                a - b for a, b in zip(after["indexes"][name], before["indexes"][name], strict=True)
            ]
            for name in after["indexes"].keys() & before["indexes"].keys()
        },
        "statements": statements_found,
        "statement_log": statement_log,
        "activity": sampler.summary(),
        "activity_samples": len(sampler.samples),
    }
    logger.info(
        "%s: %s ops in %.1fs | client p50 %s | postgres %s%% cpu, %s ms/op | gotrue %s%% cpu, "
        "%s ms/op | commits %s | active_time %s ms | stmts %s",
        phase.label,
        requests,
        wall_seconds,
        result["client_ms"].get("p50"),
        result["database_cpu_percent"],
        result["database_cpu_ms_per_op"],
        result["identity_cpu_percent"],
        result["identity_cpu_ms_per_op"],
        result["database"].get("xact_commit"),
        result["database"].get("active_time_ms"),
        len(statements_found),
    )
    return result


# ----------------------------------------------------------------------------------------- report


def render(phases: list[dict[str, Any]], postgres_settings: dict[str, str]) -> str:
    lines = [
        "# Why GoTrue's refresh grant is slow",
        "",
        "## Phases",
        "",
        "| Phase | C | Ops | Per s | Client p50 | Handler p50 | Gotrue CPU % | Postgres CPU % "
        "| Postgres CPU ms/op | Commits/op | Active ms/op | Pg CPUs |",
        "|" + "---|" * 12,
    ]
    for phase in phases:
        divisor = phase["requests"] or 1
        lines.append(
            f"| {phase['label']} | {phase['concurrency']} | {phase['requests']} | "
            f"{phase['per_second']} | {phase['client_ms'].get('p50')} | "
            f"{phase['handler']['handler_ms'].get('p50')} | {phase['identity_cpu_percent']} | "
            f"{phase['database_cpu_percent']} | {phase['database_cpu_ms_per_op']} | "
            f"{phase['database'].get('xact_commit', 0) / divisor:.2f} | "
            f"{phase['database'].get('active_time_ms', 0) / divisor:.2f} | "
            f"{phase['postgres_cpus'] if phase['postgres_cpus'] is not None else '-'} |"
        )
    share = [phase for phase in phases if phase["postgres_cpus"]]
    if share:
        lines += [
            "",
            "## Throughput against the Postgres CPU share",
            "",
            "| Phase | Pg CPUs | Per s | Postgres CPU ms/op | Gotrue CPU % | Client p50 |",
            "|---|---|---|---|---|---|",
        ]
        for phase in share:
            lines.append(
                f"| {phase['label']} | {phase['postgres_cpus']} | {phase['per_second']} | "
                f"{phase['database_cpu_ms_per_op']} | {phase['identity_cpu_percent']} | "
                f"{phase['client_ms'].get('p50')} |"
            )
        lines += [
            "",
            "A fixed cost per refresh means throughput is the share divided by that cost, so these",
            "rows should be proportional to the share. A share the throughput ignores would",
            "falsify the whole explanation.",
        ]
    lines += ["", "## Postgres settings", ""]
    lines += [f"- `{key}` = `{value}`" for key, value in sorted(postgres_settings.items())]
    for phase in phases:
        divisor = phase["requests"] or 1
        idle = phase["idle_seconds"]
        lines += [
            "",
            f"## {phase['label']}",
            "",
            f"- {phase['requests']} requests in {phase['wall_seconds']} s"
            + (f"; idle control of {idle} s" if idle else f"; {phase['per_second']}/s"),
            f"- failures: {phase['failures']}",
            f"- client ms: {phase['client_ms']}; handler ms: {phase['handler']['handler_ms']} "
            f"({phase['handler']['requests']} logged /token requests)",
            f"- sign-in ms: {phase['sign_in_ms']}",
            f"- Postgres: {phase['database']}",
            f"- WAL: {phase['wal']}",
            f"- tables (seq_scan, seq_tup_read, idx_scan, ins, upd, del, hot_upd): "
            f"{json.dumps(phase['tables'])}",
            f"- activity: {json.dumps(list(phase['activity'].items())[:6])}",
            f"- statement log: {phase['statement_log']['lines']} lines, "
            f"{phase['statement_log']['matched']} matched this module's pattern, "
            f"{phase['statement_log']['loose_matches']} matched a looser one",
            f"- lock waits: {json.dumps(phase['statement_log']['lock_waits'])}",
        ]
        if phase["statements"]:
            exec_ms = sum(entry["total_ms"] for entry in phase["statements"])
            plan_ms = sum(entry["total_plan_ms"] for entry in phase["statements"])
            lines += [
                "",
                f"- statements: {exec_ms / divisor:.1f} ms execute + {plan_ms / divisor:.1f} ms "
                f"plan per operation, plus the transactions and snapshots around them",
                "",
                "| Statement | Calls/op | Exec ms/op | Plan ms/op | Mean plan ms | Mean exec ms | "
                "Rows/op |",
                "|---|---|---|---|---|---|---|",
            ]
            for statement in phase["statements"][:22]:
                lines.append(
                    f"| `{statement['query'][:95]}` | {statement['calls'] / divisor:.2f} | "
                    f"{statement['total_ms'] / divisor:.2f} | "
                    f"{statement['total_plan_ms'] / divisor:.2f} | {statement['mean_plan_ms']} | "
                    f"{statement['mean_ms']} | {statement['rows'] / divisor:.1f} |"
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
