"""One run's evidence turned into its measurements and its invariant checks.

```
uv run --frozen python -m tools.capacity_sim.analysis <run dir>
```

Writes `analysis.json` beside the evidence. Every figure is computed from the run's own raw files
and nothing else, so it is re-derivable by running this again.

**What is measured, per phase, over the phase's steady-state window** (its start plus its
warm-up, to its end; `workload.Phase`):

- **throughput** — turns that finished `done`, per minute, with a batch-means interval;
- **latency** — end to end and to the first token, p50/p95/p99 with session-clustered bootstrap
  intervals, for turns *sent* in the window;
- **errors** — every turn that did not finish `done`, by outcome, with a Wilson interval, and the
  zero-event upper bound when there were none;
- **queueing** — admission waiters and leases, the interactive broker backlog, dispatched turns
  no worker had claimed, and the share of turns that announced `queued`;
- **saturation** — the provider's in-flight count against its limit, and the share of the window
  spent at the limit;
- **provider refusals and retries** — every 429 (over the limit, or "busy"), 5xx and outage
  answer, and provider calls per completed turn;
- **slot occupancy** — per turn, the seconds its calls held a provider slot (router, answer,
  memory judge, title), from the provider's own record joined on each turn's marker;
- **admission gap by tier** — per turn, from the router call's end to the answer call's arrival:
  retrieval, assembly and the wait for a slot, which is where §20.2's priority acts;
- **resource pressure** — every process's CPU and memory, Redis's commands and CPU, Postgres's
  connections and lock waits, and the host's CPU.

**Across phases**: recovery after load falls or a fault clears; and for a long phase, memory and
latency trends.

**Invariants**, pre-registered from the decided architecture — each either holds or is reported
with its evidence (`invariants`).
"""

from __future__ import annotations

import argparse
import gzip
import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean
from typing import Any, Final

from tools.capacity_sim.driver import PLATFORM_REQUEST_LIMIT_SECONDS
from tools.capacity_sim.evidence import quantile
from tools.capacity_sim.provider import CHAT_MODEL, Behaviour
from tools.capacity_sim.stats import (
    batch_means,
    cluster_bootstrap,
    mser5,
    ols_slope,
    percentile_of,
    wilson,
    zero_event_upper_bound,
)

DEFAULT_LIMIT: Final = Behaviour().concurrency_limit
"""The chat model's limit a run's summary implies when it records none: the provider's default."""

BATCHES: Final = 10
PERCENTILES: Final = (0.50, 0.95, 0.99)
RECOVERY_QUIET_SECONDS: Final = 30
"""How long the admission queue and the unclaimed turns must both stay empty to count as
recovered — long enough that one lull between arrivals is not mistaken for a clear queue."""
SLOT_PURPOSES: Final = frozenset(
    {"router", "chat", "memory_lifecycle", "title", "compaction",
     "council_take", "council_review", "council_synthesis"}
)  # fmt: skip
ENTITLEMENT_CODES: Final = frozenset(
    {
        "window_exhausted",
        "exceeds_window",
        "too_many_actions",
        "not_entitled",
        "email_unverified",
        "rate_limited",
    }
)
"""Refusals that are a student's entitlement or §6.4's per-principal limit answering, not the
system failing for lack of capacity (`eulen/accounts/errors.py`'s `ErrorCode`). They are counted
apart from errors and invalidate a capacity reading if they occur at all (`V3`) — the seeding is
sized so they should not."""


def read_lines(path: Path) -> list[dict[str, Any]]:
    """A JSON-lines file, or its `.gz` — the form the workflow commits evidence in."""
    compressed = path.with_name(path.name + ".gz")
    if path.is_file():
        text = path.read_text("utf-8")
    elif compressed.is_file():
        text = gzip.decompress(compressed.read_bytes()).decode("utf-8")
    else:
        return []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


@dataclass(frozen=True, slots=True)
class Window:
    name: str
    kind: str
    level: float
    start: float
    measure_from: float
    end: float
    provider: Mapping[str, Any]

    @property
    def seconds(self) -> float:
        return self.end - self.measure_from

    def holds(self, instant: float | None) -> bool:
        return instant is not None and self.measure_from <= instant < self.end


def windows(phases: Sequence[Mapping[str, Any]]) -> list[Window]:
    found: list[Window] = []
    for entry in phases:
        if entry["phase"] in ("drain", "end"):
            continue
        start = float(entry["start"])
        found.append(
            Window(
                name=str(entry["phase"]),
                kind=str(entry["kind"]),
                level=float(entry["level"]),
                start=start,
                measure_from=start + float(entry["warmup_seconds"]),
                end=start + float(entry["seconds"]),
                provider=entry.get("provider") or {},
            )
        )
    return found


def _outcome(turn: Mapping[str, Any]) -> str:
    terminal = str(turn.get("terminal"))
    if terminal == "done":
        return "done"
    code = turn.get("error_code")
    if terminal in ("error", "http_error") and code:
        return f"{terminal}:{code}"
    if terminal == "http_error":
        return f"http_error:{turn.get('status')}"
    return terminal


def _summary(values: Sequence[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {
        "mean": round(fmean(values), 3),
        "p50": round(quantile(values, 0.5), 3),
        "p95": round(quantile(values, 0.95), 3),
        "max": round(max(values), 3),
    }


def latency(turns: Sequence[Mapping[str, Any]], field: str) -> dict[str, Any] | None:
    by_session: dict[object, list[float]] = defaultdict(list)
    for turn in turns:
        value = turn.get(field)
        if value is not None:
            by_session[turn["session"]].append(float(value) - float(turn["sent"]))
    if not by_session:
        return None
    result: dict[str, Any] = {"n": sum(len(values) for values in by_session.values())}
    for probability in PERCENTILES:
        interval = cluster_bootstrap(by_session, percentile_of(probability), seed=7)
        result[f"p{round(probability * 100)}"] = interval.as_dict()
    pooled = [value for values in by_session.values() for value in values]
    result["mean"] = round(fmean(pooled), 3)
    return result


def throughput(turns: Sequence[Mapping[str, Any]], window: Window) -> dict[str, Any]:
    width = window.seconds / BATCHES
    counts = [0.0] * BATCHES
    for turn in turns:
        end = turn.get("end")
        if turn.get("terminal") == "done" and end is not None and window.holds(float(end)):
            index = min(int((float(end) - window.measure_from) / width), BATCHES - 1)
            counts[index] += 1
    per_minute = [count * 60.0 / width for count in counts]
    return {"turns_per_minute": batch_means(per_minute).as_dict(), "completed": int(sum(counts))}


def errors(turns: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    outcomes = Counter(_outcome(turn) for turn in turns)
    total = sum(outcomes.values())
    entitlement = sum(
        count for outcome, count in outcomes.items() if outcome.split(":")[-1] in ENTITLEMENT_CODES
    )
    failed = total - outcomes.get("done", 0) - entitlement
    trials = total - entitlement
    result: dict[str, Any] = {
        "turns": total,
        "outcomes": dict(outcomes),
        "entitlement_refusals": entitlement,
        "failures": failed,
    }
    if trials > 0:
        result["failure_rate"] = wilson(failed, trials).as_dict(5)
        if failed == 0:
            result["failure_rate_upper_95"] = round(zero_event_upper_bound(trials), 5)
    return result


def _series(samples: Sequence[Mapping[str, Any]], *path: str) -> list[float]:
    values: list[float] = []
    for sample in samples:
        node: Any = sample
        for key in path:
            if not isinstance(node, Mapping) or key not in node:
                node = None
                break
            node = node[key]
        if isinstance(node, int | float) and not isinstance(node, bool):
            values.append(float(node))
    return values


def idle_leases(samples: Sequence[Mapping[str, Any]]) -> list[float]:
    """Per sample, admission leases held minus requests the provider has in flight.

    A lease is §20.2's unit of provider capacity. When this is well above zero the backend is
    holding capacity it is not using — admitted work that is not yet, or no longer, talking to
    the provider — so the provider's limit is not what bounds throughput.
    """
    gaps: list[float] = []
    for sample in samples:
        leases = (sample.get("admission") or {}).get("leases")
        in_flight = ((sample.get("provider") or {}).get("in_flight") or {}).get(CHAT_MODEL)
        if isinstance(leases, int | float) and isinstance(in_flight, int | float):
            gaps.append(float(leases) - float(in_flight))
    return gaps


def queueing(
    samples: Sequence[Mapping[str, Any]], turns: Sequence[Mapping[str, Any]], limit: int
) -> dict[str, Any]:
    leases = _series(samples, "admission", "leases")
    in_flight = _series(samples, "provider", "in_flight", CHAT_MODEL)
    announced = sum(1 for turn in turns if turn.get("queued_events", 0) > 0)
    return {
        "admission_waiting": _summary(_series(samples, "admission", "waiting")),
        "admission_leases": _summary(leases),
        "interactive_backlog": _summary(_series(samples, "broker", "interactive")),
        "post_turn_backlog": _summary(_series(samples, "broker", "post_turn")),
        "long_running_backlog": _summary(_series(samples, "broker", "long_running")),
        "long_running_agent_backlog": _summary(_series(samples, "broker", "long_running_agent")),
        "unclaimed_generations": _summary(_series(samples, "generations", "queued")),
        "streaming_generations": _summary(_series(samples, "generations", "streaming")),
        "provider_in_flight": _summary(in_flight),
        "leased_but_idle_at_provider": _summary(idle_leases(samples)),
        "share_of_time_at_limit": (
            round(sum(1 for value in in_flight if value >= limit) / len(in_flight), 4)
            if in_flight
            else None
        ),
        "turns_announcing_queued": announced,
        "share_announcing_queued": round(announced / len(turns), 4) if turns else None,
    }


def resources(samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    roles = sorted({role for sample in samples for role in sample.get("processes", {})})
    processes: dict[str, Any] = {}
    for role in roles:
        cpu = _series(samples, "processes", role, "cpu")
        rss = _series(samples, "processes", role, "rss")
        processes[role] = {
            "cpu_percent": _summary(cpu),
            "rss_mb": _summary([value / 2**20 for value in rss]),
        }
    return {
        "processes": processes,
        "redis_commands_per_sec": _summary(_series(samples, "redis", "commands_per_sec")),
        "redis_cpu_percent": _summary(_series(samples, "redis", "cpu_percent")),
        "redis_used_memory_mb": _summary(
            [value / 2**20 for value in _series(samples, "redis", "used_memory")]
        ),
        "redis_clients": _summary(_series(samples, "redis", "connected_clients")),
        "postgres_connections": _summary(_series(samples, "postgres", "total")),
        "postgres_lock_waiting": _summary(_series(samples, "postgres", "lock_waiting")),
        "host_cpu_percent": _summary(_series(samples, "host", "cpu")),
        "sample_gaps": sum(1 for sample in samples if sample.get("errors")),
    }


def provider_calls(
    requests: Sequence[Mapping[str, Any]], offset: float, window: Window
) -> list[Mapping[str, Any]]:
    """Provider records whose arrival, on the run's clock, falls in the window."""
    return [request for request in requests if window.holds(float(request["t"]) - offset)]


def provider_outcomes(
    calls: Sequence[Mapping[str, Any]], turns: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Every answer the provider gave, and how many answer calls each completed turn needed.

    Joined on the turn marker, so a count above one is a call the backend made again for the
    same turn — a retry after a refusal or a regeneration — not a window-boundary artefact.
    """
    chat = [call for call in calls if call.get("route") == "chat"]
    outcomes = Counter(str(call["outcome"]) for call in chat)
    per_nonce = Counter(str(call.get("nonce")) for call in chat if call.get("purpose") == "chat")
    completed = [str(turn["nonce"]) for turn in turns if turn.get("terminal") == "done"]
    attempts = Counter(per_nonce.get(nonce, 0) for nonce in completed)
    return {
        "chat_route_outcomes": dict(outcomes),
        "by_purpose": dict(Counter(str(call.get("purpose")) for call in chat)),
        "answer_calls_per_completed_turn": {str(k): v for k, v in sorted(attempts.items())},
        "refusal_retries": refusal_retries(chat),
        "embedding_outcomes": dict(
            Counter(str(call["outcome"]) for call in calls if call.get("route") == "embeddings")
        ),
    }


def refusal_retries(chat: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """What happened after each refused call: was the same turn's same purpose asked again?

    The backend's client retries a 429 or 5xx itself (`inference_max_retries`); the provider's
    record shows that as the same turn and purpose arriving again. A refused call that never
    reappears was not retried; one that reappears and is answered was retried successfully.
    """
    by_call: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for call in chat:
        if call.get("nonce"):
            by_call[(str(call["nonce"]), str(call.get("purpose")))].append(call)
    met, retried, answered = 0, 0, 0
    attempts: Counter[int] = Counter()
    for calls in by_call.values():
        ordered = sorted(calls, key=lambda call: float(call["t"]))
        first = next(
            (
                i
                for i, call in enumerate(ordered)
                if str(call["outcome"]).endswith(("429", "503")) or call["outcome"] == "error_5xx"
            ),
            None,
        )
        if first is None:
            continue
        met += 1
        later = ordered[first + 1 :]
        attempts[len(ordered) - first] += 1
        if later:
            retried += 1
        if any(call["outcome"] == "ok" for call in later):
            answered += 1
    return {
        "calls_refused": met,
        "retried": retried,
        "answered_after_retry": answered,
        "attempts_from_first_refusal": {str(k): v for k, v in sorted(attempts.items())},
    }


def occupancy(
    requests: Sequence[Mapping[str, Any]], turns: Sequence[Mapping[str, Any]]
) -> dict[str, Any] | None:
    """Seconds of provider slot each completed turn's calls held, from the provider's record.

    Joined over every provider record, not the phase's window: a turn sent late in a phase runs
    its answer and post-turn calls after the phase ends, and a windowed join would drop exactly
    the long turns and understate occupancy where load is highest.
    """
    held: dict[str, float] = defaultdict(float)
    by_purpose: dict[str, list[float]] = defaultdict(list)
    for request in requests:
        nonce = request.get("nonce")
        purpose = str(request.get("purpose"))
        if (
            nonce
            and request.get("route") == "chat"
            and request.get("outcome") == "ok"
            and purpose in SLOT_PURPOSES
        ):
            duration = float(request.get("duration", 0.0))
            held[str(nonce)] += duration
            by_purpose[purpose].append(duration)
    clusters: dict[object, list[float]] = defaultdict(list)
    for turn in turns:
        if turn.get("terminal") == "done" and turn.get("nonce") in held:
            clusters[turn["session"]].append(held[str(turn["nonce"])])
    if not clusters:
        return None
    return {
        "slot_seconds_per_turn": cluster_bootstrap(clusters, fmean, seed=11).as_dict(),
        "turns": sum(len(values) for values in clusters.values()),
        "call_seconds_by_purpose": {
            purpose: _summary(values) for purpose, values in sorted(by_purpose.items())
        },
    }


def admission_gaps(
    requests: Sequence[Mapping[str, Any]], turns: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Router end to answer arrival, per tier: retrieval, assembly and the wait for a slot."""
    calls: dict[str, dict[str, Mapping[str, Any]]] = defaultdict(dict)
    for request in requests:
        nonce = request.get("nonce")
        purpose = request.get("purpose")
        if nonce and request.get("outcome") == "ok" and purpose in ("router", "chat"):
            calls[str(nonce)].setdefault(str(purpose), request)
    by_tier: dict[str, dict[object, list[float]]] = defaultdict(lambda: defaultdict(list))
    for turn in turns:
        pair = calls.get(str(turn.get("nonce")))
        if not pair or "router" not in pair or "chat" not in pair:
            continue
        router, answer = pair["router"], pair["chat"]
        gap = float(answer["t"]) - (float(router["t"]) + float(router.get("duration", 0.0)))
        by_tier[str(turn["tier"])][turn["session"]].append(gap)
    result: dict[str, Any] = {}
    for tier, clusters in sorted(by_tier.items()):
        result[tier] = {
            "n": sum(len(values) for values in clusters.values()),
            "p50": cluster_bootstrap(clusters, percentile_of(0.5), seed=13).as_dict(),
            "p95": cluster_bootstrap(clusters, percentile_of(0.95), seed=13).as_dict(),
        }
    return result


def recovery(window: Window, samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Seconds from the window's start until no request waited for a slot and no started turn
    waited for a worker, for `RECOVERY_QUIET_SECONDS` together."""
    quiet = 0
    for sample in samples:
        t = float(sample["t"])
        if t < window.start:
            continue
        if t >= window.end:
            break
        waiting = (sample.get("admission") or {}).get("waiting")
        backlog = (sample.get("generations") or {}).get("queued")
        if waiting == 0 and backlog == 0:
            quiet += 1
            if quiet >= RECOVERY_QUIET_SECONDS:
                return {"recovered_after_seconds": round(t - window.start - quiet + 1, 1)}
        else:
            quiet = 0
    return {"recovered_after_seconds": None, "note": "not recovered within the phase"}


def trends(
    window: Window, samples: Sequence[Mapping[str, Any]], turns: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Memory growth per process (MB/hour) and latency drift (s/hour) over the window."""
    inside = [sample for sample in samples if window.holds(float(sample["t"]))]
    roles = sorted({role for sample in inside for role in sample.get("processes", {})})
    memory: dict[str, Any] = {}
    for role in roles:
        points = [
            (float(sample["t"]) / 3600, float(sample["processes"][role]["rss"]) / 2**20)
            for sample in inside
            if "rss" in sample["processes"].get(role, {})
        ]
        if len(points) >= 3:
            memory[role] = ols_slope(points).as_dict()
    drift_points = [
        (float(turn["sent"]) / 3600, float(turn["end"]) - float(turn["sent"]))
        for turn in turns
        if turn.get("terminal") == "done" and window.holds(turn.get("sent"))
    ]
    return {
        "rss_mb_per_hour": memory,
        "latency_seconds_per_hour": (
            ols_slope(drift_points).as_dict() if len(drift_points) >= 3 else None
        ),
    }


def warmup_check(window: Window, samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    phase = [sample for sample in samples if window.start <= float(sample["t"]) < window.end]
    series = _series(phase, "admission", "leases")
    truncation = mser5(series)
    return {
        "configured_seconds": round(window.measure_from - window.start, 1),
        "mser5_seconds": truncation,
        "adequate": truncation <= window.measure_from - window.start,
    }


def phase_report(
    window: Window,
    turns: Sequence[Mapping[str, Any]],
    samples: Sequence[Mapping[str, Any]],
    requests: Sequence[Mapping[str, Any]],
    offset: float,
    limit: int,
) -> dict[str, Any]:
    sent = [turn for turn in turns if window.holds(turn.get("sent"))]
    done = [turn for turn in sent if turn.get("terminal") == "done"]
    in_window = [sample for sample in samples if window.holds(float(sample["t"]))]
    calls = provider_calls(requests, offset, window)
    rate = throughput(turns, window)
    return {
        "phase": window.name,
        "kind": window.kind,
        "level": window.level,
        "window_seconds": round(window.seconds, 1),
        "warmup": warmup_check(window, samples),
        "throughput": rate,
        "latency_end_to_end": latency(done, "end"),
        "latency_first_token": latency(done, "first_token"),
        "errors": errors(sent),
        "queueing": queueing(in_window, sent, limit),
        "provider": provider_outcomes(calls, sent),
        "occupancy": occupancy(requests, sent),
        "admission_gap_by_tier": admission_gaps(requests, sent),
        "resources": resources(in_window),
        "over_platform_request_limit": sum(
            1
            for turn in sent
            if turn.get("end") is not None
            and float(turn["end"]) - float(turn["sent"]) > PLATFORM_REQUEST_LIMIT_SECONDS
        ),
    }


def invariants(
    manifest: Mapping[str, Any],
    turns: Sequence[Mapping[str, Any]],
    summary: Mapping[str, Any],
    phases: Sequence[Window],
    samples: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """The decided architecture's commitments, each checked against the run."""
    limit = int((summary.get("final_behaviour") or {}).get("concurrency_limit", DEFAULT_LIMIT))
    peak = int((summary.get("peak_in_flight") or {}).get(CHAT_MODEL, 0))
    outcomes = summary.get("outcomes") or {}
    faulted = {window.name for window in phases if window.provider}
    clean = [turn for turn in turns if turn.get("phase") not in faulted]
    failures = [
        turn
        for turn in clean
        if turn.get("terminal") != "done" and str(turn.get("error_code")) not in ENTITLEMENT_CODES
    ]
    database = manifest.get("database") or {}
    reserved = (database.get("credit_ledger") or {}).get("reserved", 0)
    harness = {
        role: max(_series(samples, "processes", role, "cpu") or [0.0])
        for role in ("provider", "driver")
    }
    p95_cpu = {
        role: quantile(_series(samples, "processes", role, "cpu") or [0.0], 0.95)
        for role in ("provider", "driver")
    }
    return {
        "I1_never_exceeds_provider_limit": {
            "holds": peak <= limit and int(outcomes.get("over_limit_429", 0)) == 0,
            "peak_in_flight": peak,
            "limit": limit,
            "over_limit_429": int(outcomes.get("over_limit_429", 0)),
        },
        "I2_no_hard_failure_under_saturation": {
            "holds": not failures,
            "failures_outside_fault_phases": len(failures),
            "by_outcome": dict(Counter(_outcome(turn) for turn in failures)),
            "sweeper_closures": manifest.get("sweeper_closures"),
        },
        "I3_queued_is_bare_and_before_tokens": {
            "holds": all(
                turn.get("queued_payloads_empty", True) and not turn.get("queued_after_token")
                for turn in turns
            ),
            "turns_with_payload": sum(
                1 for turn in turns if not turn.get("queued_payloads_empty", True)
            ),
            "turns_queued_after_token": sum(1 for turn in turns if turn.get("queued_after_token")),
        },
        "I4_no_hold_left_open": {"holds": reserved == 0, "reserved_after_drain": reserved},
        "I5_within_platform_request_limit": {
            "holds": not any(
                turn.get("end") is not None
                and float(turn["end"]) - float(turn["sent"]) > PLATFORM_REQUEST_LIMIT_SECONDS
                for turn in turns
            ),
            "turns_over_limit": sum(
                1
                for turn in turns
                if turn.get("end") is not None
                and float(turn["end"]) - float(turn["sent"]) > PLATFORM_REQUEST_LIMIT_SECONDS
            ),
        },
        "V1_harness_not_the_bottleneck": {
            "holds": all(value < 85.0 for value in p95_cpu.values()),
            "p95_cpu_percent": {role: round(value, 1) for role, value in p95_cpu.items()},
            "max_cpu_percent": harness,
        },
        "V2_no_egress": {
            "holds": all(
                not str(result).startswith("connected")
                for result in (manifest.get("egress") or {}).values()
            ),
            "probes": manifest.get("egress"),
        },
        "V3_no_entitlement_refusals": {
            "holds": not any(str(turn.get("error_code")) in ENTITLEMENT_CODES for turn in turns),
            "count": sum(1 for turn in turns if str(turn.get("error_code")) in ENTITLEMENT_CODES),
        },
        "V4_no_process_died": {
            "holds": not manifest.get("exited_during_run"),
            "exited": manifest.get("exited_during_run"),
        },
    }


def analyse(run: Path) -> dict[str, Any]:
    manifest = json.loads((run / "manifest.json").read_text("utf-8"))
    phases = windows(read_lines(run / "phases.jsonl"))
    turns = read_lines(run / "turns.jsonl")
    samples = read_lines(run / "timeseries.jsonl")
    requests = read_lines(run / "provider-requests.jsonl")
    summary_path = run / "provider-summary.json"
    summary = json.loads(summary_path.read_text("utf-8")) if summary_path.is_file() else {}
    clock_path = run / "clock.json"
    offset = (
        float(json.loads(clock_path.read_text("utf-8"))["provider_elapsed_at_run_start"])
        if clock_path.is_file()
        else 0.0
    )
    limit = int((summary.get("final_behaviour") or {}).get("concurrency_limit", DEFAULT_LIMIT))
    reports = [phase_report(window, turns, samples, requests, offset, limit) for window in phases]
    for window, report in zip(phases, reports, strict=True):
        report["recovery"] = recovery(window, samples)
        if window.seconds >= 3600:
            report["trends"] = trends(window, samples, turns)
    councils = read_lines(run / "councils.jsonl")
    return {
        "scenario": manifest["scenario"]["name"],
        "runner": manifest.get("runner"),
        "preflight": manifest.get("preflight"),
        "failure": manifest.get("failure"),
        "students": manifest.get("students"),
        "phases": reports,
        "councils": {
            "started": len(councils),
            "outcomes": dict(Counter(str(entry.get("outcome")) for entry in councils)),
            "seconds": _summary(
                [
                    float(entry["end"]) - float(entry["sent"])
                    for entry in councils
                    if entry.get("outcome") == "completed"
                ]
            ),
        },
        "provider_totals": {
            "peak_in_flight": summary.get("peak_in_flight"),
            "outcomes": summary.get("outcomes"),
            "behaviour_changes": summary.get("behaviour_changes"),
        },
        "database": manifest.get("database"),
        "invariants": invariants(manifest, turns, summary, phases, samples),
    }


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("run", type=Path)
    arguments = parser.parse_args(None if argv is None else list(argv))
    result = analyse(arguments.run)
    (arguments.run / "analysis.json").write_text(json.dumps(result, indent=2), "utf-8")
    return 0


__all__ = ["analyse", "errors", "latency", "main", "recovery", "throughput", "windows"]

if __name__ == "__main__":
    raise SystemExit(main())
