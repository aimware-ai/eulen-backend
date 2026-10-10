"""`tools/capacity_sim/workload.py` and the load generator's pure helpers."""

from __future__ import annotations

import random

import httpx
import pytest

from eulen.inference.tokens import count_text
from tools.capacity_sim.driver import StudentPool, large_document, marked, sse_events
from tools.capacity_sim.provider import turn_marker
from tools.capacity_sim.seed import Student, fingerprint, tiers_for
from tools.capacity_sim.workload import (
    SCENARIOS,
    Mix,
    Phase,
    PhaseKind,
    Scenario,
    SessionShape,
    scenario_named,
)


def test_every_scenario_is_well_formed() -> None:
    assert {
        "smoke",
        "stepped",
        "sustained",
        "spike",
        "soak",
        "saturation",
        "mixed",
        "faults",
    } <= set(SCENARIOS)
    for scenario in SCENARIOS.values():
        assert scenario.required_users() > 0
        assert scenario.seconds == sum(phase.seconds for phase in scenario.phases)
        assert scenario.as_json()["name"] == scenario.name


def test_required_users_over_provisions_closed_and_open_phases() -> None:
    closed = Scenario(name="c", purpose="", phases=(Phase("p", PhaseKind.CLOSED, 1200.0, 100.0),))
    # 100 × (1 + 1200/120) + 50
    assert closed.required_users() == 1150
    opened = Scenario(name="o", purpose="", phases=(Phase("p", PhaseKind.OPEN, 100.0, 1.0),))
    assert opened.required_users() == 100 + 3 * 10 + 50
    fixed = Scenario(name="f", purpose="", phases=closed.phases, users=7)
    assert fixed.required_users() == 7


def test_invalid_shapes_are_refused() -> None:
    with pytest.raises(ValueError):
        Phase("p", PhaseKind.CLOSED, 0.0, 1.0)
    with pytest.raises(ValueError):
        Phase("p", PhaseKind.CLOSED, 10.0, -1.0)
    with pytest.raises(ValueError):
        Phase("p", PhaseKind.CLOSED, 10.0, 1.0, warmup_seconds=10.0)
    with pytest.raises(ValueError):
        Mix(council_share=1.5)
    with pytest.raises(ValueError):
        Mix(large_context_tokens=(10, 5))
    with pytest.raises(ValueError):
        SessionShape(mean_turns=0.5)
    with pytest.raises(ValueError):
        Scenario(name="x", purpose="", phases=())
    with pytest.raises(ValueError):
        Scenario(
            name="x",
            purpose="",
            phases=(Phase("p", PhaseKind.OPEN, 1.0, 1.0),),
            tier_shares={"idle": 0.5, "mach": 0.4},
        )
    with pytest.raises(KeyError, match="known"):
        scenario_named("nope")


def test_a_large_document_is_sized_in_backend_tokens() -> None:
    for tokens in (10_000, 120_000):
        text = large_document(tokens)
        assert count_text(text) == pytest.approx(tokens, rel=0.02)


def test_the_marker_survives_the_round_trip() -> None:
    message = marked("question", "0123456789abcdef")
    assert turn_marker([{"role": "user", "content": message}]) == "0123456789abcdef"


async def test_sse_events_reads_the_backends_framing() -> None:
    body = (
        b": keep-alive\n\n"
        b'event: accepted\ndata: {"id": 1}\n\n'
        b"event: queued\ndata: {}\n\n"
        b'event: delta\nid: 5-0\ndata: {"text": "a"}\n\n'
        b'event: done\ndata: {"message_id": "m"}'
    )
    response = httpx.Response(200, content=body)
    events = [event async for event in sse_events(response)]
    assert [name for name, _ in events] == ["accepted", "queued", "delta", "done"]
    assert events[2][1] == '{"text": "a"}'


def students(*tiers: str) -> list[Student]:
    return [
        Student(user_id=str(i), subject=str(i), email="", tier=tier) for i, tier in enumerate(tiers)
    ]


def test_the_pool_is_least_recently_used_and_falls_back() -> None:
    pool = StudentPool.of(students("idle", "idle", "mach"))
    first = pool.take("idle")
    second = pool.take("idle")
    assert (first.user_id, second.user_id) == ("0", "1")
    pool.give_back(first)
    assert pool.take("idle").user_id == "0"
    assert pool.take("idle").tier == "mach"
    assert pool.fallbacks == 1
    with pytest.raises(RuntimeError, match="seed more"):
        pool.take("escape")


def test_tiers_follow_their_shares_exactly() -> None:
    tiers = tiers_for(100, {"idle": 1 / 3, "mach": 1 / 3, "escape": 1 / 3}, random.Random(0))
    counts = {tier.value: tiers.count(tier) for tier in set(tiers)}
    assert sorted(counts.values()) == [33, 33, 34]


def test_fingerprints_are_distinct() -> None:
    seen = {fingerprint(index) for index in range(5000)}
    assert len(seen) == 5000
