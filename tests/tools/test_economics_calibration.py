"""The hold calibration, re-derived from the committed evidence byte for byte (§18.5).

`derive` turns `eval/economics/holds/`'s measured turns into the record the product's holds read
(`eulen/accounts/pricing/calibration/...`). The record holds tokens, never dollars, so it must come
out of the evidence identically whatever this machine configures — and every shipped file must
be exactly what its own evidence yields, which `derive --check` states and this suite enforces.
The served model a record belongs to is whatever its evidence's `measure.json` says it ran on,
and never the configuration of the machine that derives. `measure` is exercised through the
shipping turn path with a recorded provider.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.pricing import holds
from eulen.accounts.pricing.catalog import ModelKey
from eulen.accounts.pricing.holds import calibration_path, committed_records, parse_calibration
from eulen.knowledge.external.language import LanguageResolver
from tools import economics_calibration as calibration
from tools import thinking_effort

SHIPPED = calibration_path(
    ModelKey(
        provider="deepinfra",
        model="deepseek-ai/DeepSeek-V4-Flash-0731",
        service_tier="standard",
    )
)


SERVED = calibration_path(
    ModelKey(provider="deepseek", model="deepseek-flash", service_tier="standard")
)
"""The record the product holds from. `SHIPPED`, and `eval/economics/holds/`, are kept as history
and are what the derivation's mechanics are exercised on."""


def _copy_evidence(target: Path, *, transform: Any = None) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for name in ("turns.jsonl", "calls.jsonl", "measure.json"):
        text = (calibration.DIRECTORY / name).read_text(encoding="utf-8")
        if transform is not None and name.endswith(".jsonl"):
            text = transform(name, text)
        (target / name).write_text(text, encoding="utf-8")


def test_every_shipped_record_is_what_its_evidence_yields(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Byte for byte, with another model, provider and tier configured than the ones the
    evidence ran on: the record names what the measurement recorded, never the deriving
    process's configuration, so the answer is the same on every machine."""
    configured = settings.model_copy(
        update={
            "inference_model": "some-later-model",
            "inference_provider": "some-other-provider",
            "inference_service_tier": "priority",
        }
    )
    monkeypatch.setattr(calibration, "load_settings", lambda environment: configured)

    assert calibration.main(["derive", "--check"]) == calibration.EXIT_OK

    report = json.loads(capsys.readouterr().out)
    shipped = {
        path.relative_to(calibration.REPOSITORY_ROOT).as_posix() for path in committed_records()
    }
    assert SHIPPED.relative_to(calibration.REPOSITORY_ROOT).as_posix() in shipped
    assert report == {"records": {name: {"status": "current"} for name in sorted(shipped)}}


def test_the_shipped_record_belongs_to_the_model_its_evidence_names(
    settings: AppSettings,
) -> None:
    code, report, record = calibration.derive(calibration.DIRECTORY)

    assert code == calibration.EXIT_OK
    assert record is not None
    assert report["record"] == SHIPPED.relative_to(calibration.REPOSITORY_ROOT).as_posix()
    shipped = parse_calibration(json.loads(SHIPPED.read_text(encoding="utf-8")))
    assert report["turns_measured"] == sum(len(turns) for turns in shipped.turns.values())
    assert (shipped.key.provider, shipped.key.service_tier) == ("deepinfra", "standard")


def test_a_record_of_a_model_no_longer_catalogued_derives_but_is_not_priced() -> None:
    """The shipped record was measured on the previous provider and is kept as history: it
    still derives byte for byte, and its report says it cannot be priced rather than inventing
    a price for a model nothing serves."""
    code, report, record = calibration.derive(calibration.DIRECTORY)

    assert code == calibration.EXIT_OK
    assert record is not None
    assert report["priced"] is False
    assert "deepseek-ai/DeepSeek-V4-Flash-0731" in report["reason"]
    assert "dials" not in report


def test_the_report_states_every_measured_levels_hold_at_todays_prices() -> None:
    """The same measured turns, filed under the catalogued served model, priced at today's
    catalog: every level the record holds gets a hold. Only the record's levels that the served
    model still offers are kept — a level with no output cap has no hard bound to state."""
    document = json.loads(SHIPPED.read_text(encoding="utf-8"))
    offered = set(load_settings(Environment.LOCAL).inference_reasoning_levels)
    document.update(
        provider="deepseek",
        model="deepseek-flash",
        turns={level: shapes for level, shapes in document["turns"].items() if level in offered},
    )
    assert document["turns"]

    report = calibration.hold_report(document, datetime.now(UTC))

    assert set(report["dials"]) == set(document["turns"])
    for figures in report["dials"].values():
        hold = float(figures["hold_credits"])
        assert hold == int(hold) > 0
        # A hold covers the 97th percentile, not the costliest turn: the few above it are
        # charged the difference at settlement (§18.6), and the report counts them.
        assert float(figures["typical_credits"]) <= hold <= float(figures["max_credits"]) + 1
        assert figures["turns_over_hold"] <= 0.05 * figures["turns"] + 1
    assert all(float(figures["retention_credits"]) >= 1 for figures in report["dials"].values())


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

    inputs = {"configuration": {"model": "m"}, "modules": []}
    record = calibration.calibration_record(tmp_path, key, inputs)

    assert record["turns"] == {
        "low": [[117, 5, 54]],
        "medium": [[220, 64, 84]],
        "high": [[300, 0, 90]],
    }
    assert record["post_turn"] == {
        "low": [[7, 0, 3]],
        "medium": [[20, 0, 4]],
        "high": [[0, 0, 0]],
    }
    assert record["measured_on"] == "2026-09-26"
    assert record["inputs"] == inputs
    assert parse_calibration(record).key == key


def test_the_row_decides_what_post_turn_work_is_and_not_its_purpose(tmp_path: Path) -> None:
    """§11.3: a fact's embedding is post-turn work under the purpose an upload's chunks use.

    Reading by purpose counted the fact's embedding into the turn and out of the retention —
    both figures wrong in the same direction, and the retention measured below the work it
    exists to cover. So the row says which it was (`CostEvent.post_turn`), and a `false` on
    the row is an answer too: an upload's chunks belong to the turn that uploaded them.
    """
    turns = [{"reservation_id": "r1", "dial": "low"}, {"reservation_id": "r2", "dial": "low"}]
    calls = [
        ("r1", "chat", False, (100, 0, 50)),
        ("r1", "embedding", True, (120, 0, 0)),
        ("r1", "title", True, (7, 0, 3)),
        ("r2", "chat", False, (200, 0, 80)),
        ("r2", "embedding", False, (500, 0, 0)),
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
                    "post_turn": post_turn,
                    "input_tokens": triple[0],
                    "cached_input_tokens": triple[1],
                    "output_tokens": triple[2],
                    "occurred_at": f"2026-09-2{index}T10:00:00+00:00",
                }
            )
            + "\n"
            for index, (reservation, purpose, post_turn, triple) in enumerate(calls)
        ),
        encoding="utf-8",
    )

    record = calibration.calibration_record(
        tmp_path,
        ModelKey(provider="p", model="m", service_tier="t"),
        {"configuration": {"model": "m"}, "modules": []},
    )

    # Keyed by the levels the evidence indexes, since it states none (no `measure.json`).
    assert record["turns"] == {"low": [[227, 0, 53], [700, 0, 80]]}
    assert record["post_turn"] == {"low": [[127, 0, 3], [0, 0, 0]]}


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


def test_a_directory_without_a_measurement_record_names_no_served_model(tmp_path: Path) -> None:
    for name in ("turns.jsonl", "calls.jsonl"):
        (tmp_path / name).write_bytes((calibration.DIRECTORY / name).read_bytes())

    code, payload, record = calibration.derive(tmp_path)

    assert code == calibration.EXIT_UNRUNNABLE
    assert "names no provider, model and service tier" in payload["error"]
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


@pytest.mark.parametrize("missing", ["provider", "model", "service_tier"])
def test_a_measurement_that_does_not_state_its_served_model_names_none(
    tmp_path: Path,
    settings: AppSettings,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    """The deriving machine's configuration is never a stand-in for any of the three: a
    record derived from it would claim one served model for another's turns, and `--check`
    would answer differently depending on where it ran."""
    _copy_evidence(tmp_path)
    measured = json.loads((tmp_path / "measure.json").read_text(encoding="utf-8"))
    del measured[missing]
    (tmp_path / "measure.json").write_text(json.dumps(measured), encoding="utf-8")
    monkeypatch.setattr(calibration, "load_settings", lambda environment: settings)

    code, payload, record = calibration.derive(tmp_path)

    assert code == calibration.EXIT_UNRUNNABLE
    assert "names no provider, model and service tier" in payload["error"]
    assert record is None


def test_an_incomplete_measurement_is_not_calibrated_from(tmp_path: Path) -> None:
    """A run that lost units lost the turns that failed, which are not a random sample: a
    hold derived from the survivors would sit below what the traffic costs."""
    _copy_evidence(tmp_path)
    measured = json.loads((tmp_path / "measure.json").read_text(encoding="utf-8"))
    measured["failures"] = ["bio-crispr-offtarget|en|high: provider_unavailable"]
    (tmp_path / "measure.json").write_text(json.dumps(measured), encoding="utf-8")

    code, payload, record = calibration.derive(tmp_path)

    assert code == calibration.EXIT_UNRUNNABLE
    assert "incomplete measurement" in payload["error"]
    assert record is None
    assert calibration.main(["derive", "--directory", str(tmp_path), "--check"]) == 2


def test_a_measurement_that_lost_cost_rows_is_not_calibrated_from(tmp_path: Path) -> None:
    """`failures` counts units; this counts rows. A refused row is a call missing from a turn
    that otherwise looks measured, which shrinks the sample one call at a time."""
    _copy_evidence(tmp_path)
    measured = json.loads((tmp_path / "measure.json").read_text(encoding="utf-8"))
    measured["calls_refused"] = 7
    (tmp_path / "measure.json").write_text(json.dumps(measured), encoding="utf-8")

    code, payload, record = calibration.derive(tmp_path)

    assert code == calibration.EXIT_UNRUNNABLE
    assert "7 refused cost row(s)" in payload["error"]
    assert record is None


def test_an_indexed_turn_with_no_measured_call_is_refused_not_skipped(tmp_path: Path) -> None:
    """Skipping it shrinks the sample silently: one dial can lose half its turns and still
    derive as though it had not."""
    _copy_evidence(tmp_path)
    index = [
        json.loads(line)
        for line in (tmp_path / "turns.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    calls = [
        json.loads(line)
        for line in (tmp_path / "calls.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    orphan = index[0]["reservation_id"]
    (tmp_path / "calls.jsonl").write_text(
        "".join(json.dumps(call) + "\n" for call in calls if call.get("reservation_id") != orphan),
        encoding="utf-8",
    )

    code, payload, record = calibration.derive(tmp_path)

    assert code == calibration.EXIT_UNRUNNABLE
    assert f"turn {orphan} is indexed but has no measured call" in payload["error"]
    assert record is None


# ------------------------------------------ every record, against its own evidence ---


def _repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *models: str) -> Path:
    """A repository of its own: one evidence directory and one shipped record per model.

    Each model's evidence is the committed measurement with `measure.json` naming that model,
    and its record is what that evidence yields — so every record starts out current.
    """
    root = tmp_path.resolve()
    monkeypatch.setattr(calibration, "REPOSITORY_ROOT", root)
    monkeypatch.setattr(holds, "CALIBRATION_DIRECTORY", root / "calibration")
    for model in models:
        directory = root / "evidence" / model
        _copy_evidence(directory)
        measured = json.loads((directory / "measure.json").read_text(encoding="utf-8"))
        (directory / "measure.json").write_text(
            json.dumps({**measured, "provider": "deepseek", "model": model}), encoding="utf-8"
        )
        key = ModelKey(provider="deepseek", model=model, service_tier="standard")
        path = calibration_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = calibration.calibration_record(
            directory,
            key,
            json.loads((directory / "measure.json").read_text(encoding="utf-8"))["inputs"],
        )
        path.write_text(calibration.serialise(record), encoding="utf-8", newline="\n")
    return root


def _record_path(model: str) -> Path:
    return calibration_path(ModelKey(provider="deepseek", model=model, service_tier="standard"))


def _edit(path: Path, change: Any) -> None:
    document = json.loads(path.read_text(encoding="utf-8"))
    change(document)
    path.write_text(calibration.serialise(document), encoding="utf-8", newline="\n")


def _statuses(capsys: pytest.CaptureFixture[str]) -> dict[str, str]:
    report = json.loads(capsys.readouterr().out)["records"]
    return {Path(name).stem: result["status"] for name, result in report.items()}


def test_check_covers_every_record_not_only_the_default_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """§25.2: `derive --check` re-derives every committed record. Two served models, two
    evidence directories — a check that read only `eval/economics/holds/` would never see the
    second record go stale."""
    _repository(tmp_path, monkeypatch, "model-a", "model-b")

    assert calibration.main(["derive", "--check"]) == calibration.EXIT_OK
    assert _statuses(capsys) == {"model-a": "current", "model-b": "current"}

    _edit(
        _record_path("model-b"),
        lambda document: next(iter(document["post_turn"].values()))[0].__setitem__(0, 10**9),
    )

    assert calibration.main(["derive", "--check"]) == calibration.EXIT_INCOMPLETE
    assert _statuses(capsys) == {"model-a": "current", "model-b": "stale"}


def test_a_record_with_nothing_to_derive_it_from_is_unverifiable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repository(tmp_path, monkeypatch, "model-a", "model-b")
    (root / "evidence" / "model-b" / "calls.jsonl").unlink()

    assert calibration.main(["derive", "--check"]) == calibration.EXIT_UNRUNNABLE

    assert _statuses(capsys) == {"model-a": "current", "model-b": "unverifiable"}


def test_a_stale_record_outranks_an_unverifiable_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 1 is a regression and exit 2 a gate that could not run; both fail, and the
    regression is the one to read first."""
    root = _repository(tmp_path, monkeypatch, "model-a", "model-b")
    (root / "evidence" / "model-b" / "turns.jsonl").unlink()
    _edit(
        _record_path("model-a"), lambda document: document.__setitem__("measured_on", "2020-01-01")
    )

    assert calibration.main(["derive", "--check"]) == calibration.EXIT_INCOMPLETE

    assert _statuses(capsys) == {"model-a": "stale", "model-b": "unverifiable"}


def test_a_record_filed_under_another_served_model_is_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The record's own key, its evidence's `measure.json` and its path must all agree, or
    `calibration_for` would hand one model another's turns."""
    _repository(tmp_path, monkeypatch, "model-a")
    _record_path("model-a").rename(_record_path("model-elsewhere"))

    assert calibration.main(["derive", "--check"]) == calibration.EXIT_INCOMPLETE

    assert _statuses(capsys) == {"model-elsewhere": "stale"}


@pytest.mark.parametrize(
    "evidence",
    [
        "somewhere else entirely",
        "evidence/model-a/calls.jsonl",
        "evidence/model-a/calls.jsonl, evidence/model-b/turns.jsonl",
        "/evidence/model-a/calls.jsonl, /evidence/model-a/turns.jsonl",
        "evidence/model-a/calls.jsonl, evidence/model-a/measure.json",
    ],
)
def test_a_record_whose_evidence_field_names_no_directory_is_unverifiable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    evidence: str,
) -> None:
    _repository(tmp_path, monkeypatch, "model-a")
    _edit(_record_path("model-a"), lambda document: document.__setitem__("evidence", evidence))

    assert calibration.main(["derive", "--check"]) == calibration.EXIT_UNRUNNABLE

    assert _statuses(capsys) == {"model-a": "unverifiable"}


def test_a_malformed_record_is_unverifiable_rather_than_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repository(tmp_path, monkeypatch, "model-a")
    _edit(_record_path("model-a"), lambda document: document.__setitem__("turns", {"low": []}))

    assert calibration.main(["derive", "--check"]) == calibration.EXIT_UNRUNNABLE

    assert _statuses(capsys) == {"model-a": "unverifiable"}


def test_a_repository_with_no_records_has_nothing_to_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Holding a model at its hard bounds is decided (§18.5), so an empty directory is a
    state rather than a failure; the process says so at startup instead."""
    _repository(tmp_path, monkeypatch)

    assert calibration.main(["derive", "--check"]) == calibration.EXIT_OK

    assert _statuses(capsys) == {}


# ------------------------------- the record against the product it describes ---


def _modules_that_drifted(record: dict[str, Any]) -> list[str]:
    """Registry modules whose digest the shipped record does not account for.

    A module is accounted for when the record's digest is the tree's, or when
    `reconciled.json` declares the difference and the entry still names the record's digest and
    the tree's *exactly*. The entry only excuses the drift; whether the excuse holds is
    `test_a_reconciled_module_still_sends_what_the_record_was_measured_with`'s question, which is
    why this returns a list rather than a verdict.
    """
    recorded = {module["path"]: module["sha256"] for module in record["inputs"]["modules"]}
    current = {module["path"]: module["sha256"] for module in calibration._modules()}
    declared = calibration.reconciliations()
    drifted = []
    for path in sorted(set(recorded) | set(current)):
        if recorded.get(path) == current.get(path):
            continue
        entry = declared.get(path)
        accounted = entry is not None and (
            entry.get("measured") == recorded.get(path)
            and entry.get("current") == current.get(path)
        )
        if not accounted:
            drifted.append(path)
    return drifted


def _record_digest() -> str:
    """The shipped record's digest, over LF-normalised bytes as `calibration._modules()` is."""
    return hashlib.sha256(SERVED.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _defer_or_skip(record: dict[str, Any], drifted: list[str]) -> None:
    """Skip this check when — and only when — a committed deferral covers exactly this staleness.

    Returns immediately when nothing is deferred. Otherwise the deferral must still describe this
    tree: the same record by name and by digest, the configuration the record itself holds, and
    exactly the modules that have actually drifted, each at the digest the record holds. A
    deferral that fails any of those no longer excuses anything, so it is an error rather than a
    silent fall-through — a stale deferral left in place would be a way to keep the gate quiet
    while the record it names is not the record this product ships.
    """
    deferral = calibration.deferred_remeasurement()
    if deferral is None:
        return
    shipped = SERVED.relative_to(calibration.REPOSITORY_ROOT).as_posix()
    assert deferral["record"] == shipped, (
        f"the deferred re-measurement names {deferral['record']} and this tree ships {shipped}: "
        f"delete {calibration.DEFERRED_REMEASUREMENT.name} and defer against the record that is "
        "shipped, or measure"
    )
    assert deferral["record_sha256"] == _record_digest(), (
        f"{shipped} has been replaced since its re-measurement was deferred, so the deferral "
        f"describes a record this tree no longer ships: delete "
        f"{calibration.DEFERRED_REMEASUREMENT.name} — this check is now owed against the record "
        "that is shipped"
    )
    recorded = {module["path"]: module["sha256"] for module in record["inputs"]["modules"]}
    assert deferral["configuration"] == record["inputs"]["configuration"], (
        "the deferred re-measurement records a configuration the shipped record does not hold "
        f"({deferral['configuration']} against {record['inputs']['configuration']}): delete "
        f"{calibration.DEFERRED_REMEASUREMENT.name} and defer against the record that is shipped"
    )
    assert deferral["modules"] == {path: recorded.get(path) for path in drifted}, (
        f"the deferred re-measurement covers {sorted(deferral['modules'])}, but this tree differs "
        f"from the record in {drifted}: the deferral does not describe this staleness, so it "
        "cannot stand in for the check — measure, or defer the full difference explicitly"
    )
    pytest.skip(f"re-measurement is deferred: {deferral['reason']} ({deferral['authorized_by']})")


def test_the_shipped_record_describes_the_configuration_this_product_declares() -> None:
    """The gate §25.2 asks for and `derive --check` cannot be.

    `--check` proves a record matches its own evidence; it cannot see that the evidence was
    gathered under a configuration this product no longer has, because such a record still
    derives byte for byte. This compares both halves of the record's `inputs` against the
    committed configuration and the current tree — so a change to a model-visible module, to
    the registry itself, or to a setting that decides a turn's tokens fails here and names
    the record to re-measure, rather than leaving holds sized for a turn nobody sends.

    A module whose bytes moved while its model-facing content did not may be declared in
    `reconciled.json` instead of re-measured, and the declaration is checked here and proved
    next door. That is the only way past the module half, and it cannot be widened: the entry
    names one digest the record holds and one the tree must have.

    The comparison is skipped outright, and by the same standard named in the open, while
    `deferred_remeasurement.json` declares that a measurement was deferred by decision — see
    `_defer_or_skip`. That file excuses only this staleness, only in the state it writes down.
    """
    record = json.loads(SERVED.read_text(encoding="utf-8"))
    declared = calibration.declared_configuration()
    settings = load_settings(Environment.LOCAL).model_copy(update=declared)
    configuration = holds.serving_configuration(settings)

    assert "inputs" in record, (
        "the shipped record names no configuration, so nothing can say which product its holds "
        "were measured from: re-measure (`gh workflow run ci.yml -f calibrate=true`) and commit "
        "the record it derives"
    )
    drifted = _modules_that_drifted(record)
    if record["inputs"]["configuration"] != configuration or drifted:
        _defer_or_skip(record, drifted)
    assert record["inputs"]["configuration"] == configuration, (
        f"the shipped record was measured under {record['inputs']['configuration']} and this "
        f"product is configured as {configuration}: re-measure and commit the record"
    )
    assert not drifted, (
        f"the modules a turn sends differ from the ones the shipped record was measured on "
        f"({', '.join(drifted)}): re-measure and commit the record, or declare the difference in "
        "eval/economics/holds/reconciled.json with a proof the suite runs"
    )

    # The record's own key is the configuration's, so a reader cannot be told one model and
    # measured on another.
    assert (configuration["provider"], configuration["model"], configuration["service_tier"]) == (
        record["provider"],
        record["model"],
        record["service_tier"],
    )
    assert declared["inference_provider"] == record["provider"]
    assert declared["inference_model"] == record["model"]
    assert declared["inference_service_tier"] == record["service_tier"]


def test_a_reconciled_module_still_sends_what_the_record_was_measured_with() -> None:
    """The proof a reconciliation is worth, derived rather than asserted.

    `reconciled.json` says a module's bytes moved without its model-facing content moving, which
    is the one claim a whole-file digest cannot make. So the claim is *recomputed* against the
    revision the entry names: the surface the module has now must be the surface that revision
    produced, and the surface the entry records must be the one its own `commit` produces —
    not one copied from the tree, which would let a dishonest entry assert its way past this
    gate. An entry with no surface to recompute is a promise rather than a proof and fails here,
    which is what keeps the file from becoming a way to silence the staleness gate.
    """
    record = json.loads(SERVED.read_text(encoding="utf-8"))
    recorded = {module["path"]: module["sha256"] for module in record["inputs"]["modules"]}
    current = {module["path"]: module["sha256"] for module in calibration._modules()}

    for path, entry in calibration.reconciliations().items():
        assert set(entry) == {"measured", "current", "commit", "surface"}, (
            f"{path} is reconciled with keys {sorted(entry)}; an entry is exactly the digest the "
            f"record holds, the digest the tree must have, the revision the evidence was measured "
            f"at, and the surface that revision produced"
        )
        assert entry["measured"] == recorded.get(path), (
            f"{path} is reconciled against {entry['measured']}, which is not the digest the "
            f"shipped record holds: re-measure, or correct the entry"
        )
        assert entry["current"] == current.get(path), (
            f"{path} has moved again since it was reconciled, so this entry does not cover the "
            f"tree: re-measure, or reconcile the new difference on its own proof"
        )
        surface = calibration._model_facing_surface(path)
        assert surface is not None, (
            f"{path} is reconciled with no model-facing surface to recompute, so nothing checks "
            f"the claim it makes: give it one, or re-measure"
        )
        at_revision = calibration.surface_at_revision(path, entry["commit"])
        assert at_revision is not None, (
            f"{path} has no model-facing surface at {entry['commit']}, so the claim this entry "
            f"makes cannot be recomputed at all: re-measure"
        )
        assert entry["surface"] == at_revision, (
            f"{path} records surface {entry['surface']}, but its own commit {entry['commit']} "
            f"produces {at_revision}: nothing in this history sent what the entry claims, so the "
            f"entry proves nothing — re-derive it with tools.economics_calibration."
            f"surface_at_revision, or re-measure"
        )
        assert surface == entry["surface"], (
            f"{path} no longer sends what it sent when the record was measured, so the "
            f"reconciliation is void: re-measure and commit the record"
        )


def test_a_revision_that_counts_tokens_at_import_can_still_be_scored() -> None:
    """A recent tree counts its skills' tokens at import, so it needs the tokenizer's rank file;
    with sources alone, no revision since could be scored, and no reconciliation proved against
    a new measurement. HEAD is such a revision, and it sends what this checkout sends."""
    path = "eulen/knowledge/external/boundary.py"

    assert calibration.surface_at_revision(path, "HEAD") == calibration._model_facing_surface(path)


def test_councils_surface_is_every_request_of_a_session() -> None:
    """Composed by the session's own methods, so a prompt that changes moves the digest."""
    sent = calibration._council_sends(importlib.import_module("eulen.agent.council"))

    for requests in sent.values():
        assert [request["purpose"] for request in requests] == (
            ["council_take"] * 4 + ["council_review"] * 4 + ["council_synthesis"]
        )
        assert "Take 2: take 1" in requests[4]["messages"][-1]["content"]
        assert "Review: review 3" in requests[8]["messages"][-1]["content"]
    assert set(sent) == {"en", "ar"}
    assert calibration._model_facing_surface("eulen/agent/council.py") is not None


def test_a_revision_this_checkout_does_not_hold_is_refused_by_name() -> None:
    """A proof that cannot see its revision says so, rather than dying on a subprocess.

    The commit an entry names has to be materialised to be scored, and a shallow clone —
    CI's default, and the state that gate actually failed in — does not carry it. The
    failure that produced was a bare `CalledProcessError` for exit 128, whose message named
    neither the revision nor the fact that history was missing; a reader had to read the
    traceback to learn what was absent. Refusal is right — scoring from a partial tree is
    exactly what this refuses — but it names its cause, and this holds the name there.
    """
    with pytest.raises(ValueError, match="is not in this checkout's history") as failure:
        calibration.surface_at_revision("eulen/knowledge/ingestion/chunking.py", "d" * 40)

    assert "d" * 40 in str(failure.value)


def test_every_measured_turn_still_retrieves_in_its_own_language() -> None:
    """The property the measured turns rest on, now that the router reads a language (§10.7.1).

    A turn's retrieval request carries the language the router decided, and C4 made the router
    read that language from the message's own text where the classifier left it null. It is only
    equivalent to the measurement — which ran while the field was null, so the request carried
    the account's own language — while the two agree. They do, for every message in the corpus,
    which is why the measured passages did not move; a change that made them disagree would move
    them and would have to be re-measured.
    """
    settings = load_settings(Environment.TEST)
    resolver = LanguageResolver(arabic_ratio=settings.arabic_verification_ratio)
    disagreed = [
        (scenario["id"], turn.get("n"), language, resolver.detect(turn[language]))
        for scenario in thinking_effort.load_corpus()["scenarios"]
        for turn in scenario["turns"]
        for language in ("en", "ar")
        if turn.get(language) is not None and resolver.detect(turn[language]) != language
    ]
    assert not disagreed, (
        "these measured turns would now retrieve in a language that is not their own "
        f"({disagreed[:5]}), so the passages they fetch have moved: re-measure and commit the "
        "record"
    )


def test_the_committed_measurement_states_what_it_ran_under() -> None:
    """A measurement that records neither its configuration nor the commit it ran from
    describes a turn that may no longer exist, and `derive` refuses one. This is the committed
    evidence itself, so the refusal is not the only thing saying so."""
    measured = json.loads((calibration.DIRECTORY / "measure.json").read_text(encoding="utf-8"))
    assert measured["inputs"]["configuration"]["context_budget_tokens"] >= 1
    assert measured["revision"]["commit"] is not None
    assert measured["revision"]["dirty"] is False


def test_a_measurement_that_records_no_inputs_is_unrunnable(tmp_path: Path) -> None:
    _copy_evidence(tmp_path)
    measured = json.loads((tmp_path / "measure.json").read_text(encoding="utf-8"))
    del measured["inputs"]
    (tmp_path / "measure.json").write_text(json.dumps(measured), encoding="utf-8")

    code, payload, record = calibration.derive(tmp_path)

    assert code == calibration.EXIT_UNRUNNABLE
    assert "does not record what it ran under" in payload["error"]
    assert record is None


def test_a_measurement_that_records_no_module_digests_is_unrunnable(tmp_path: Path) -> None:
    """The settings are what a deployment is compared against; the module digests are what
    the record is checked against the tree with. Without them a record is attributable to a
    configuration and not to a product."""
    _copy_evidence(tmp_path)
    measured = json.loads((tmp_path / "measure.json").read_text(encoding="utf-8"))
    del measured["inputs"]["modules"]
    (tmp_path / "measure.json").write_text(json.dumps(measured), encoding="utf-8")

    code, payload, record = calibration.derive(tmp_path)

    assert code == calibration.EXIT_UNRUNNABLE
    assert "no module digests" in payload["error"]
    assert record is None


def test_the_declared_configuration_is_the_configuration_the_record_carries() -> None:
    """Every setting that decides a turn's tokens is stated by the file, so the job that
    measures and the test that checks cannot be looking at different products.

    The keys are `AppSettings` field names, because the readers apply them to a settings
    object — a name that is not a field would be ignored in silence, which is the failure
    this test exists to make impossible.
    """
    declared = calibration.declared_configuration()

    assert set(declared) >= {
        "inference_base_url",
        "inference_model",
        "inference_provider",
        "inference_service_tier",
        "model_gateway_base_url",
        "model_gateway_provider",
        "embedding_model",
    }
    # Both retrieval stages are served since their activation (§32.109), so the record carries them.
    assert {"visual_embedding_model", "retrieval_reranker_model"} <= set(declared)
    # The secrets are exactly the ones deliberately absent: they decide who may call, not
    # how many tokens a turn sends, and a record must never carry one.
    assert not {
        "inference_api_key",
        "model_gateway_api_key",
        "web_search_api_key",
        "web_search_fallback_api_key",
    } & set(declared)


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


def test_the_measurement_includes_the_embedding_of_the_fact_a_turn_remembered(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The second of the two calls a turn's retention pays for that no purpose can name.

    The judge embeds the message it compares against itself, but the fact it stores is
    embedded by a job it enqueues instead (§11.4) — and this process has no broker, so a
    harness that drove only the judge and the title measured a turn that never embedded the
    fact. Both embeddings are post-turn work (§11.3), so both belong in the retention's
    measured cost.
    """
    from tests.tools.product_path import Provider, harness_settings, recorded_route

    settings = harness_settings(api_settings).model_copy(
        update={
            "embedding_model": "qwen/qwen3-embedding-4b",
            "model_gateway_base_url": "https://openrouter.ai/api/v1",
            "model_gateway_api_key": "recorded-gateway-key",
        }
    )
    monkeypatch.setattr(calibration, "load_settings", lambda environment: settings)
    provider = Provider(needs_retrieval=False, remembered="Studies biology")
    recorded_route(monkeypatch, provider.respond)

    arguments = ["measure", "--scenario", "chem-diprotic-titration", "--dial", "low"]
    arguments += ["--language", "en", "--directory", str(tmp_path)]
    assert calibration.main(arguments) == 0

    calls = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    remembered = [call for call in calls if call["purpose"] == "embedding" and call["post_turn"]]
    judged = [call for call in calls if call["purpose"] == "memory_lifecycle"]
    assert judged, calls
    # Two embeddings per judge call: the message it compared against, and the fact it
    # stored. Before the queue was driven, only the first was ever measured.
    assert len(remembered) == 2 * len(judged), calls


def test_a_queued_job_the_harness_cannot_drive_is_refused_and_not_skipped() -> None:
    """A post-turn job production runs and the measurement does not is a cost missing from
    every hold derived from it — and one nothing else would notice, since the record stays
    self-consistent. Raised, therefore, rather than logged and passed over."""
    queued = calibration._Enqueued()
    asyncio.run(queued.enqueue_job("a_job_added_since", "argument", _queue_name="post_turn"))

    async def drive() -> None:
        await calibration._drive_post_turn({}, queued)

    with pytest.raises(RuntimeError, match="a_job_added_since"):
        asyncio.run(drive())


def test_a_queued_job_is_driven_and_anything_it_enqueues_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`extract_memory` enqueues the fact's embedding rather than making the call (§11.4),
    so one pass over the queue would stop short of the work it is the queue's to run."""
    driven: list[tuple[object, ...]] = []
    queued = calibration._Enqueued()

    async def embed_memory(context: dict[str, Any], memory_id: str, *, panel: bool) -> str:
        driven.append((memory_id, panel))
        return "embedded"

    async def judge(context: dict[str, Any], message_id: str) -> str:
        driven.append((message_id,))
        await queued.enqueue_job(
            "embed_memory", f"{message_id}-fact", panel=False, _queue_name="post_turn"
        )
        return "added"

    monkeypatch.setitem(calibration.POST_TURN_JOBS, "judge", judge)
    monkeypatch.setitem(calibration.POST_TURN_JOBS, "embed_memory", embed_memory)
    asyncio.run(queued.enqueue_job("judge", "message", _queue_name="post_turn"))

    asyncio.run(calibration._drive_post_turn({}, queued))

    assert driven == [("message",), ("message-fact", False)]
    assert queued.jobs == []


def test_measure_writes_the_record_derive_reads_beside_its_evidence(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The procedure `OPERATIONS.md` gives — `measure --directory X`, then `derive
    --directory X` — with no `--out`: `derive` names the served model from `X/measure.json`
    alone, so a measurement that did not leave one there could never be calibrated from."""
    from tests.tools.product_path import Provider, harness_settings, recorded_route

    settings = harness_settings(api_settings)
    monkeypatch.setattr(calibration, "load_settings", lambda environment: settings)
    recorded_route(monkeypatch, Provider(needs_retrieval=False).respond)

    arguments = ["measure", "--scenario", "chem-diprotic-titration", "--dial", "low"]
    arguments += ["--language", "en", "--directory", str(tmp_path)]
    assert calibration.main(arguments) == 0

    measured = json.loads((tmp_path / "measure.json").read_text(encoding="utf-8"))
    assert calibration._measured_key(measured) == ModelKey(
        provider=settings.inference_provider,
        model=str(settings.inference_model),
        service_tier=settings.inference_service_tier,
    )
    # What the measurement ran from and with, so a record is attributable to more than a name.
    configuration = measured["inputs"]["configuration"]
    assert configuration["context_budget_tokens"] == settings.context_budget_tokens
    assert configuration["reasoning_levels"] == {
        "levels": list(settings.inference_reasoning_levels),
        "internal": settings.inference_internal_reasoning_level,
    }
    assert configuration["inference_max_output_tokens"] == settings.inference_max_output_tokens
    assert configuration["model"] == settings.inference_model
    # Every declared model-visible module, hashed from the tree the run read.
    assert measured["inputs"]["modules"] == calibration._modules()
    assert len(measured["inputs"]["modules"]) >= 12
    commit = measured["revision"]["commit"]
    assert commit is None or re.fullmatch(r"[0-9a-f]{40}", commit)
    assert isinstance(measured["revision"]["dirty"], bool | None)
    # One dial was measured, so there is no record to derive — and it says that, rather
    # than that the measurement names no served model.
    code, payload, _ = calibration.derive(tmp_path)
    assert code == calibration.EXIT_UNRUNNABLE
    assert "no measured turns at dial(s)" in payload["error"]


def test_measure_never_puts_more_actions_on_a_student_than_the_product_allows(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Most of the corpus sits under one account. `metering_max_concurrent_actions` is what
    a student may have in flight (§18.5); more workers than that on one account would be
    refused by the product, and the refusal would be the harness's rather than a turn's."""
    from tests.tools.product_path import Provider, harness_settings, recorded_route

    limit = 2
    settings = harness_settings(api_settings).model_copy(
        update={"metering_max_concurrent_actions": limit}
    )
    monkeypatch.setattr(calibration, "load_settings", lambda environment: settings)
    recorded_route(monkeypatch, Provider(needs_retrieval=False).respond)
    scopes: dict[tuple[str, str], list[str]] = {}
    for scenario in thinking_effort.load_corpus()["scenarios"]:
        scopes.setdefault((scenario["university"], scenario["major"]), []).append(scenario["id"])
    shared = max(scopes.values(), key=len)[:5]
    assert len(shared) > limit

    running: dict[uuid.UUID, int] = {}
    peak: dict[uuid.UUID, int] = {}

    async def observed(*args: Any, user_id: uuid.UUID, **kwargs: Any) -> Any:
        running[user_id] = running.get(user_id, 0) + 1
        peak[user_id] = max(peak.get(user_id, 0), running[user_id])
        await asyncio.sleep(0.2)
        running[user_id] -= 1
        return [], None

    monkeypatch.setattr(calibration, "_run_unit", observed)

    arguments = ["measure", "--dial", "low", "--language", "en", "--concurrency", "5"]
    for scenario_id in shared:
        arguments += ["--scenario", scenario_id]
    arguments += ["--directory", str(tmp_path)]
    assert calibration.main(arguments) == 0

    assert list(peak.values()) == [limit]


@pytest.mark.parametrize(
    ("failure", "attempts", "listed"),
    [
        ("chem turn 2: provider_unavailable", calibration.UNIT_ATTEMPTS, 1),
        ("chem turn 2: empty_response", calibration.UNIT_ATTEMPTS, 1),
        ("chem turn 2: rate_limited", 1, 1),
    ],
)
def test_only_an_unavailable_provider_or_an_empty_answer_is_run_again(
    api_settings: AppSettings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure: str,
    attempts: int,
    listed: int,
) -> None:
    """A provider's bad minute, or a call that completed with no answer, must not cost a
    multi-hour measurement its unit. Neither is charged, and the student's retry is the turn
    they pay for. Anything else failed for a reason a second run would not change, and is
    listed as it was."""
    from tests.tools.product_path import Provider, harness_settings, recorded_route

    settings = harness_settings(api_settings)
    monkeypatch.setattr(calibration, "load_settings", lambda environment: settings)
    recorded_route(monkeypatch, Provider(needs_retrieval=False).respond)
    runs: list[int] = []

    async def always_fails(*args: Any, **kwargs: Any) -> Any:
        runs.append(1)
        return [], failure

    monkeypatch.setattr(calibration, "_run_unit", always_fails)
    out = tmp_path / "out.json"

    arguments = ["measure", "--scenario", "chem-diprotic-titration", "--dial", "low"]
    arguments += ["--language", "en", "--directory", str(tmp_path), "--out", str(out)]
    assert calibration.main(arguments) == calibration.EXIT_INCOMPLETE

    assert len(runs) == attempts
    assert len(json.loads(out.read_text(encoding="utf-8"))["failures"]) == listed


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


def test_a_failed_unit_names_the_product_call_that_raised() -> None:
    """A unit that failed on a length bound says which call hit it, not only what it raised
    — the difference between a retry and a finding."""
    from decimal import Decimal

    from eulen.accounts.pricing.units import hold_credits

    with pytest.raises(ValueError) as inside:
        hold_credits(Decimal(-1))
    with pytest.raises(RuntimeError) as outside:
        raise RuntimeError("raised by nothing of the product's")

    origin = calibration._origin(inside.value)
    assert origin.startswith(" (at eulen/accounts/pricing/units.py:")
    assert origin.endswith(" in hold_credits)")
    assert calibration._origin(outside.value) == ""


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


# ------------------------------------------- resuming keeps completed work (resumable rule) ---

_RESUME_INPUTS = {"configuration": {"model": "m"}, "modules": [{"path": "a.py", "sha256": "1"}]}


def _previous(directory: Path, *, failures: list[str], **overrides: Any) -> Path:
    document = {
        "split": "all",
        "seed": 7,
        "dials": ["none", "high"],
        "languages": ["en", "ar"],
        "inputs": _RESUME_INPUTS,
        "run": "123",
        "calls_refused": 0,
        "failures": failures,
        "provider": "deepseek",
        "model": "deepseek-flash",
        "service_tier": "standard",
        **overrides,
    }
    (directory / "measure.json").write_text(json.dumps(document), encoding="utf-8")
    turns = [
        {"reservation_id": "r1", "unit": "done|en|none", "turn": 1},
        {"reservation_id": "r2", "unit": "done|en|none", "turn": 2},
        {"reservation_id": "r3", "unit": "broken|ar|high", "turn": 1},
    ]
    calls = [
        {"reservation_id": "r1", "input_tokens": 1},
        {"reservation_id": "r2", "input_tokens": 2},
        {"reservation_id": "r3", "input_tokens": 3},
        {"reservation_id": None, "input_tokens": 4},
    ]
    for name, rows in (("turns.jsonl", turns), ("calls.jsonl", calls)):
        (directory / name).write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
    return directory


def _resume(directory: Path) -> calibration.Kept | str:
    return calibration.resumable(
        directory,
        inputs=_RESUME_INPUTS,
        split="all",
        seed=7,
        dials=("none", "high"),
        languages=("en", "ar"),
    )


def test_a_resume_keeps_every_completed_unit_and_drops_the_failed_one(tmp_path: Path) -> None:
    kept = _resume(_previous(tmp_path, failures=["broken|ar|high turn 2: the turn failed"]))

    assert isinstance(kept, calibration.Kept)
    assert kept.units == frozenset({"done|en|none"})
    assert [row["reservation_id"] for row in kept.turns] == ["r1", "r2"]
    assert [call["reservation_id"] for call in kept.calls] == ["r1", "r2"]
    assert kept.run == "123"


def test_a_resume_is_refused_where_the_inputs_differ(tmp_path: Path) -> None:
    previous = _previous(tmp_path, failures=[], inputs={"configuration": {}, "modules": []})
    assert isinstance(_resume(previous), str)


def test_a_resume_is_refused_where_the_level_set_differs(tmp_path: Path) -> None:
    assert isinstance(_resume(_previous(tmp_path, failures=[], dials=["none"])), str)


def test_a_resume_keeps_nothing_from_a_stream_that_lost_rows(tmp_path: Path) -> None:
    previous = _previous(
        tmp_path, failures=["incomplete cost stream: 0 row(s) refused by the collector, 2 failed"]
    )
    assert isinstance(_resume(previous), str)
