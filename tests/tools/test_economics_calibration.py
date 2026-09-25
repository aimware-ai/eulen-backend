"""§18's credit-model calibration, re-derived from the committed evidence byte for byte.

`derive` reads two kinds of input: the measured traffic (`eval/economics/`, and the thinking
sweep's settled turns) and the configuration it is compared against — provider rates, the
weights, the coefficient, the credit cost and §18.1's capacities. The record states every one
of the second kind, so the test pins them from the record itself rather than from whatever
profile this machine happens to load, and holds the clock at the record's date. Everything
else must come out of the evidence exactly as committed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from config.base import AppSettings
from tools import economics_calibration as calibration

COMMITTED = calibration.DIRECTORY / "calibration.json"


def _as_derived(settings: AppSettings, record: dict[str, Any]) -> AppSettings:
    """The configuration the committed derivation was made against, as the record states it."""
    rates = record["provenance"]["rates_per_million"]
    credit = record["credit_cost_usd_now"]
    return settings.model_copy(
        update={
            "inference_input_price_per_million": float(rates["input"]),
            "inference_cached_input_price_per_million": float(rates["cached_input"]),
            "inference_output_price_per_million": float(rates["output"]),
            "credit_weight_low": record["weights_now"]["low"],
            "credit_weight_medium": record["weights_now"]["medium"],
            "credit_weight_high": record["weights_now"]["high"],
            "credit_weight_auxiliary": record["w_aux_now"],
            "credit_cost_usd": credit,
            **{
                f"credits_{window}": row["credits_now"]
                for window, row in record["capacities"].items()
            },
        }
    )


def test_the_committed_calibration_is_reproduced(
    settings: AppSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Byte for byte, with a different model configured than the one the evidence ran on.

    The provenance names the model the measurement recorded, never the deriving process's
    own configuration — so configuring another one must change nothing in the output.
    """
    committed = COMMITTED.read_text(encoding="utf-8")
    record = json.loads(committed)
    configured = _as_derived(settings, record).model_copy(
        update={"inference_model": "some-later-model"}
    )
    monkeypatch.setattr(calibration, "load_settings", lambda environment: configured)
    dated = datetime.fromisoformat(record["derived_on"]).replace(tzinfo=UTC)
    monkeypatch.setattr(calibration, "now", lambda: dated)
    out = tmp_path / "calibration.json"

    assert calibration.main(["derive", "--out", str(out)]) == 0

    assert out.read_text(encoding="utf-8") == committed
    measured = json.loads((calibration.DIRECTORY / "measure.json").read_text(encoding="utf-8"))
    assert record["provenance"]["model"] == measured["model"]


def test_a_directory_without_a_measurement_record_names_no_model(
    settings: AppSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("turns.jsonl", "calls.jsonl"):
        (tmp_path / name).write_bytes((calibration.DIRECTORY / name).read_bytes())
    record = json.loads(COMMITTED.read_text(encoding="utf-8"))
    configured = _as_derived(settings, record)
    monkeypatch.setattr(calibration, "load_settings", lambda environment: configured)
    # The interval arithmetic is the reproduction's subject; this case is about provenance.
    monkeypatch.setattr(calibration, "BOOTSTRAP_DRAWS", 200)

    code, payload = calibration.derive(tmp_path)

    assert code == 0
    assert payload["provenance"]["model"] is None


def test_a_dial_with_no_measured_turns_is_unrunnable(
    settings: AppSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "turns.jsonl").write_text("", encoding="utf-8")
    (tmp_path / "calls.jsonl").write_text("", encoding="utf-8")
    record = json.loads(COMMITTED.read_text(encoding="utf-8"))
    configured = _as_derived(settings, record)
    monkeypatch.setattr(calibration, "load_settings", lambda environment: configured)
    monkeypatch.setattr(calibration, "REPOSITORY_ROOT", tmp_path)

    code, payload = calibration.derive(tmp_path)

    assert code == 2
    assert "no measured turns" in payload["error"]
    # `--out` defaults to the committed record; an unrunnable derivation writes nothing.
    record_path = tmp_path / "record" / "calibration.json"
    arguments = ["derive", "--directory", str(tmp_path), "--out", str(record_path)]
    assert calibration.main(arguments) == 2
    assert not record_path.exists()


def test_no_command_is_unrunnable() -> None:
    with pytest.raises(SystemExit):
        calibration.main([])


def test_measure_collects_every_call_a_turn_causes(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The generation, the router, and the post-turn work that settles after the turn.

    Driven through the shipping turn path with a recorded provider; §25.2's stream reaches
    the tool's in-process collector exactly as it would reach Tinybird.
    """
    from tests.tools.product_path import Provider, harness_settings, recorded_route

    settings = harness_settings(api_settings)
    monkeypatch.setattr(calibration, "load_settings", lambda environment: settings)
    provider = Provider(needs_retrieval=False)
    recorded_route(monkeypatch, provider.respond)
    out = tmp_path / "measure.json"

    arguments = ["measure", "--scenario", "chem-diprotic-titration", "--dial", "low"]
    arguments += ["--language", "en", "--directory", str(tmp_path), "--out", str(out)]
    assert calibration.main(arguments) == 0

    turns = [json.loads(line) for line in (tmp_path / "turns.jsonl").read_text().splitlines()]
    calls = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert [turn["turn"] for turn in turns] == [1, 2, 3]
    assert {turn["dial"] for turn in turns} == {"low"}
    assert payload["turns_indexed"] == 3
    assert payload["calls_refused"] == 0
    reservations = {turn["reservation_id"] for turn in turns}
    purposes = {call["purpose"] for call in calls if call.get("reservation_id") in reservations}
    assert {"chat", "router"} <= purposes
    assert purposes & {"memory_lifecycle", "title"}, purposes


def test_measure_refuses_without_a_route_a_database_or_a_scenario(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.tools.product_path import harness_settings

    assert calibration.main(["measure", "--scenario", "no-such-scenario"]) == 2
    settings = harness_settings(api_settings)
    for broken in ({"inference_base_url": None}, {"database_url": None}):
        unusable = settings.model_copy(update=broken)
        monkeypatch.setattr(calibration, "load_settings", lambda environment, s=unusable: s)
        assert calibration.main(["measure", "--scenario", "chem-diprotic-titration"]) == 2


def test_blank_lines_in_the_evidence_change_nothing(
    settings: AppSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The measurement files and the sweep's runs are appended line by line, and a blank
    line — an interrupted append, an editor's trailing newline — is not a row."""
    record = json.loads(COMMITTED.read_text(encoding="utf-8"))
    monkeypatch.setattr(
        calibration, "load_settings", lambda environment: _as_derived(settings, record)
    )
    monkeypatch.setattr(calibration, "BOOTSTRAP_DRAWS", 200)
    dated = datetime.fromisoformat(record["derived_on"]).replace(tzinfo=UTC)
    monkeypatch.setattr(calibration, "now", lambda: dated)
    _code, clean = calibration.derive(calibration.DIRECTORY)

    runs = tmp_path / "eval" / "thinking" / "runs"
    runs.mkdir(parents=True)
    for split in ("primary", "holdout"):
        source = calibration.REPOSITORY_ROOT / "eval" / "thinking" / "runs" / f"{split}.jsonl"
        (runs / f"{split}.jsonl").write_text(
            "\n" + source.read_text(encoding="utf-8").replace("\n", "\n\n"), encoding="utf-8"
        )
    padded = tmp_path / "economics"
    padded.mkdir()
    for name in ("turns.jsonl", "calls.jsonl", "measure.json"):
        text = (calibration.DIRECTORY / name).read_text(encoding="utf-8")
        (padded / name).write_text(
            text.replace("\n", "\n\n") if name.endswith(".jsonl") else text, encoding="utf-8"
        )
    monkeypatch.setattr(calibration, "REPOSITORY_ROOT", tmp_path)

    code, padded_payload = calibration.derive(padded)

    assert code == 0
    assert padded_payload == clean


def test_a_unit_that_raises_or_fails_a_turn_is_listed_and_the_run_is_incomplete(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two units: one whose harness raises, one whose generation the provider refuses.
    Both are named, and a run with failures exits incomplete rather than clean."""
    from tests.tools.product_path import Provider, harness_settings, recorded_route

    settings = harness_settings(api_settings)
    monkeypatch.setattr(calibration, "load_settings", lambda environment: settings)
    provider = Provider(needs_retrieval=False, failing=frozenset({"chat"}))
    recorded_route(monkeypatch, provider.respond)
    real_run_unit = calibration._run_unit
    calls: list[int] = []

    async def first_raises(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the unit fell over")
        return await real_run_unit(*args, **kwargs)

    monkeypatch.setattr(calibration, "_run_unit", first_raises)
    out = tmp_path / "measure.json"

    arguments = ["measure", "--scenario", "chem-diprotic-titration", "--dial", "low"]
    arguments += ["--limit", "2", "--directory", str(tmp_path), "--out", str(out)]
    assert calibration.main(arguments) == calibration.EXIT_INCOMPLETE

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["units"] == 2
    assert payload["turns_indexed"] == 0
    [raised, refused] = payload["failures"]
    assert raised.endswith("RuntimeError('the unit fell over')")
    assert " turn 1: " in refused
