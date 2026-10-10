"""`tools/capacity_sim/evidence.py`: the simulated provider's timing, from committed evidence."""

from __future__ import annotations

import json
import math
import random
from pathlib import Path
from statistics import fmean

import pytest

from tools.capacity_sim import evidence
from tools.capacity_sim.evidence import (
    VALIDATION_TOLERANCE,
    Empirical,
    EvidenceError,
    TimingModel,
    fit_line,
    load,
    measured_turns,
    quantile,
)


@pytest.fixture(scope="module")
def model() -> TimingModel:
    return load()


def test_quantile_is_type_seven() -> None:
    values = [1.0, 2.0, 3.0, 4.0]
    # numpy.quantile([1, 2, 3, 4], q) with the default linear method.
    assert quantile(values, 0.0) == 1.0
    assert quantile(values, 0.5) == 2.5
    assert quantile(values, 0.95) == pytest.approx(3.85)
    assert quantile(values, 1.0) == 4.0


@pytest.mark.parametrize("probability", [-0.1, 1.1])
def test_quantile_refuses_a_probability_outside_the_unit_interval(probability: float) -> None:
    with pytest.raises(ValueError, match="outside"):
        quantile([1.0], probability)


def test_quantile_refuses_no_values() -> None:
    with pytest.raises(ValueError, match="No values"):
        quantile([], 0.5)


def test_empirical_refuses_empty_and_non_finite() -> None:
    with pytest.raises(EvidenceError, match="at least one"):
        Empirical(())
    with pytest.raises(EvidenceError, match="non-finite"):
        Empirical((1.0, math.inf))


def test_empirical_draws_only_observed_values() -> None:
    distribution = Empirical((1.0, 2.0, 3.0))
    rng = random.Random(0)
    assert {distribution.draw(rng) for _ in range(200)} == {1.0, 2.0, 3.0}
    assert len(distribution) == 3


def test_fit_line_recovers_a_known_line() -> None:
    intercept, slope = fit_line([(0.0, 1.0), (1.0, 3.0), (2.0, 5.0)])
    assert intercept == pytest.approx(1.0)
    assert slope == pytest.approx(2.0)


def test_fit_line_refuses_a_constant_x_and_too_few_points() -> None:
    with pytest.raises(EvidenceError, match="same x"):
        fit_line([(1.0, 1.0), (1.0, 2.0)])
    with pytest.raises(EvidenceError, match="two points"):
        fit_line([(1.0, 1.0)])


def test_the_model_pins_every_file_it_read(model: TimingModel) -> None:
    pinned = {entry["path"] for entry in model.provenance}
    assert pinned == {
        "eval/economics/holds/calls.jsonl",
        "eval/thinking/runs/primary.jsonl",
        "eval/thinking/runs/holdout.jsonl",
        "eval/launch/load_test_256k/observations.jsonl",
    }
    assert all(len(entry["sha256"]) == 64 and entry["lines"] > 0 for entry in model.provenance)


def test_prefill_line_passes_through_the_cold_arms_medians(model: TimingModel) -> None:
    """The 24K and 262K cold arms of the 256K run, at their medians (README: 2.16 s, 12.10 s)."""
    rows = [
        json.loads(line)
        for line in evidence.LOAD_TEST_256K.read_text("utf-8").splitlines()
        if line.strip()
    ]
    for cell in ("control", "primary"):
        arm = [row for row in rows if row["cell"] == cell and row["ok"]]
        uncached = quantile(
            [row["provider_prompt_tokens"] - row["cached_input_tokens"] for row in arm], 0.5
        )
        first = quantile([row["first_token_seconds"] for row in arm], 0.5)
        fitted = model.ttft_intercept_seconds + model.ttft_seconds_per_uncached_token * uncached
        assert fitted == pytest.approx(first, rel=1e-9)


def test_the_partly_cached_arm_is_not_in_the_line(tmp_path: Path) -> None:
    """Adding a fast, heavily cached arm must not move the fitted line."""
    rows = [
        json.loads(line)
        for line in evidence.LOAD_TEST_256K.read_text("utf-8").splitlines()
        if line.strip()
    ]
    cached = {
        **rows[0],
        "cell": "warm",
        "cached_input_tokens": rows[0]["provider_prompt_tokens"] // 2,
        "first_token_seconds": 0.01,
    }
    altered = tmp_path / "observations.jsonl"
    altered.write_text("\n".join(json.dumps(row) for row in [*rows, cached]), "utf-8")
    original = load()
    changed = load(load_test=altered)
    assert changed.ttft_intercept_seconds == original.ttft_intercept_seconds
    assert changed.ttft_seconds_per_uncached_token == original.ttft_seconds_per_uncached_token


def test_output_length_is_cut_at_max_tokens(model: TimingModel) -> None:
    rng = random.Random(3)
    lengths = [model.output_length("chat", "max", 100, rng) for _ in range(200)]
    assert all(produced <= 100 for produced, _ in lengths)
    assert any(truncated for _, truncated in lengths)


@pytest.mark.parametrize(
    ("purpose", "wire", "key"),
    [
        ("router", "low", "router"),
        ("memory_lifecycle", "low", "memory_lifecycle"),
        ("title", "low", "title"),
        ("chat", "medium", "chat:low_reasoning_message"),
        ("chat", "high", "chat:medium_reasoning_message"),
        ("council_take", "max", "chat:high_reasoning_message"),
        ("chat", "low", "router"),
        ("unlabelled", "high", "router"),
    ],
)
def test_each_call_draws_from_its_measured_shape(
    model: TimingModel, purpose: str, wire: str, key: str
) -> None:
    assert model.output_key(purpose, wire) == key


def test_reasoning_never_exceeds_the_output(model: TimingModel) -> None:
    rng = random.Random(5)
    for _ in range(500):
        produced = rng.randint(1, 5000)
        assert 0 <= model.reasoning_tokens("high", produced, rng) <= produced


@pytest.mark.parametrize("wire", ["medium", "high", "max"])
def test_simulated_turns_reproduce_the_measured_ones(model: TimingModel, wire: str) -> None:
    """Router + answer, given the measured turns' own answer lengths and prompts, against the
    measured ungrounded turn's median and mean: within tolerance, and never short of it by more
    than a tenth — the model must not flatter slot occupancy."""
    turns = [row for row in measured_turns() if row["wire_effort"] == wire and not row["grounded"]]
    measured = [float(row["latency_seconds"]) for row in turns]
    rng = random.Random(17)
    simulated: list[float] = []
    for _ in range(20_000):
        turn = turns[rng.randrange(len(turns))]
        prompt = int(turn["generation_input_tokens"])
        router, _ = model.output_length("router", "low", 16_000, rng)
        seconds = model.time_to_first_token(prompt, rng) + router / model.decode_rate(rng)
        answer = turns[rng.randrange(len(turns))]["generation_output_tokens"]
        seconds += model.time_to_first_token(prompt, rng) + answer / model.decode_rate(rng)
        simulated.append(seconds)
    for statistic in (lambda values: quantile(values, 0.5), fmean):
        ratio = statistic(simulated) / statistic(measured)
        assert 1 - VALIDATION_TOLERANCE / 2 <= ratio <= 1 + VALIDATION_TOLERANCE


def test_a_missing_evidence_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(EvidenceError, match="missing"):
        load(calls=tmp_path / "absent.jsonl")


def test_a_corrupt_evidence_line_is_an_error(tmp_path: Path) -> None:
    broken = tmp_path / "calls.jsonl"
    broken.write_text("{not json}\n", "utf-8")
    with pytest.raises(EvidenceError, match="not JSON"):
        load(calls=broken)
