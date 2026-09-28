"""The hold calibration, re-derived from the committed evidence byte for byte (§18.5).

`derive` turns `eval/economics/`'s measured turns into the record the product's holds read
(`eulen/accounts/pricing/calibration/...`). The record holds tokens, never dollars, so it must come
out of the evidence identically whatever this machine configures — and the shipped file must
be exactly what the evidence yields, which `derive --check` states and this suite enforces.
`measure` is exercised through the shipping turn path with a recorded provider.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from config.base import AppSettings
from eulen.accounts.pricing.catalog import ModelKey
from eulen.accounts.pricing.holds import calibration_path, parse_calibration
from tools import economics_calibration as calibration

SHIPPED = calibration_path(
    ModelKey(
        provider="deepinfra",
        model="deepseek-ai/DeepSeek-V4-Flash-0731",
        service_tier="standard",
    )
)


def _copy_evidence(target: Path, *, transform: Any = None) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for name in ("turns.jsonl", "calls.jsonl", "measure.json"):
        text = (calibration.DIRECTORY / name).read_text(encoding="utf-8")
        if transform is not None and name.endswith(".jsonl"):
            text = transform(name, text)
        (target / name).write_text(text, encoding="utf-8")


def test_the_shipped_record_is_what_the_evidence_yields(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Byte for byte, with a different model configured than the one the evidence ran on:
    the record names the model the measurement recorded, never the deriving process's."""
    configured = settings.model_copy(update={"inference_model": "some-later-model"})
    monkeypatch.setattr(calibration, "load_settings", lambda environment: configured)

    assert calibration.main(["derive", "--check"]) == calibration.EXIT_OK

    report = json.loads(capsys.readouterr().out)
    assert report["matches_shipped_record"] is True
    assert report["record"] == SHIPPED.relative_to(calibration.REPOSITORY_ROOT).as_posix()
    shipped = parse_calibration(json.loads(SHIPPED.read_text(encoding="utf-8")))
    assert report["turns_measured"] == sum(len(turns) for turns in shipped.turns.values())


def test_the_report_states_every_dials_hold_at_todays_prices(settings: AppSettings) -> None:
    code, report, record = calibration.derive(calibration.DIRECTORY)

    assert code == calibration.EXIT_OK
    assert record is not None
    assert set(report["dials"]) == {"low", "medium", "high"}
    for figures in report["dials"].values():
        hold = float(figures["hold_credits"])
        assert hold == int(hold) > 0
        # A hold covers the 95th percentile, not the costliest turn: the few above it are
        # charged the difference at settlement (§18.6), and the report counts them.
        assert float(figures["typical_credits"]) <= hold <= float(figures["max_credits"]) + 1
        assert figures["turns_over_hold"] <= 0.05 * figures["turns"] + 1
    assert float(report["retention_credits"]) >= 1


def test_the_record_sums_every_call_of_a_turn_and_keeps_post_turn_work_apart(
    tmp_path: Path,
) -> None:
    turns = [
        {"reservation_id": "r1", "dial": "low"},
        {"reservation_id": "r2", "dial": "medium"},
        {"reservation_id": "r3", "dial": "high"},
    ]
    calls = [
        ("r1", "chat", (100, 0, 50)),
        ("r1", "router", (10, 5, 1)),
        ("r1", "title", (7, 0, 3)),
        ("r2", "chat", (200, 64, 80)),
        ("r2", "memory_lifecycle", (20, 0, 4)),
        ("r3", "chat", (300, 0, 90)),
        (None, "chat", (999, 0, 999)),  # platform work: no turn, not counted
    ]
    (tmp_path / "turns.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in turns), encoding="utf-8"
    )
    (tmp_path / "calls.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "reservation_id": reservation,
                    "purpose": purpose,
                    "input_tokens": triple[0],
                    "cached_input_tokens": triple[1],
                    "output_tokens": triple[2],
                    "occurred_at": f"2026-09-2{index}T10:00:00+00:00",
                }
            )
            + "\n"
            for index, (reservation, purpose, triple) in enumerate(calls)
        ),
        encoding="utf-8",
    )
    key = ModelKey(provider="p", model="m", service_tier="t")

    record = calibration.calibration_record(tmp_path, key)

    assert record["turns"] == {
        "low": [[117, 5, 54]],
        "medium": [[220, 64, 84]],
        "high": [[300, 0, 90]],
    }
    assert record["post_turn"] == [[7, 0, 3], [20, 0, 4], [0, 0, 0]]
    assert record["measured_on"] == "2026-09-26"
    assert parse_calibration(record).key == key


def test_blank_lines_in_the_evidence_change_nothing(tmp_path: Path) -> None:
    """Measurement files are appended line by line, and a blank line — an interrupted
    append, an editor's trailing newline — is not a row."""
    _copy_evidence(tmp_path, transform=lambda _name, text: text.replace("\n", "\n\n"))
    _, _, clean = calibration.derive(calibration.DIRECTORY)
    _, _, padded = calibration.derive(tmp_path)

    assert clean is not None and padded is not None
    clean_record, padded_record = json.loads(clean), json.loads(padded)
    clean_record.pop("evidence")
    padded_record.pop("evidence")
    assert padded_record == clean_record


def test_check_fails_where_the_shipped_record_no_longer_matches_its_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def fewer_turns(name: str, text: str) -> str:
        lines = text.splitlines(keepends=True)
        return "".join(lines[:-3]) if name == "turns.jsonl" else text

    _copy_evidence(tmp_path, transform=fewer_turns)
    before = SHIPPED.read_bytes()

    code = calibration.main(["derive", "--directory", str(tmp_path), "--check"])

    assert code == calibration.EXIT_INCOMPLETE
    assert json.loads(capsys.readouterr().out)["matches_shipped_record"] is False
    assert SHIPPED.read_bytes() == before  # --check writes nothing


def test_a_directory_without_a_measurement_record_names_no_model(tmp_path: Path) -> None:
    for name in ("turns.jsonl", "calls.jsonl"):
        (tmp_path / name).write_bytes((calibration.DIRECTORY / name).read_bytes())

    code, payload, record = calibration.derive(tmp_path)

    assert code == calibration.EXIT_UNRUNNABLE
    assert "names no model" in payload["error"]
    assert record is None


def test_a_dial_with_no_measured_turns_is_unrunnable_and_writes_nothing(tmp_path: Path) -> None:
    (tmp_path / "turns.jsonl").write_text("", encoding="utf-8")
    (tmp_path / "calls.jsonl").write_text("", encoding="utf-8")
    (tmp_path / "measure.json").write_text(
        (calibration.DIRECTORY / "measure.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    before = SHIPPED.read_bytes()

    code, payload, record = calibration.derive(tmp_path)

    assert code == calibration.EXIT_UNRUNNABLE
    assert "no measured turns" in payload["error"]
    assert record is None
    assert calibration.main(["derive", "--directory", str(tmp_path)]) == 2
    assert SHIPPED.read_bytes() == before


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
    # The measurement names what it ran on, which is what `derive` keys its record by.
    assert (payload["provider"], payload["service_tier"], payload["model"]) == (
        settings.inference_provider,
        settings.inference_service_tier,
        settings.inference_model,
    )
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
