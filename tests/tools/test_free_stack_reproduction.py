"""§10.7's free-stack evidence, recomputed from the committed rows and compared byte for byte.

Each tool here turns committed raw evidence — the campaign's per-provider lists, the
translated arm, the blind grades — into a committed figure a report or a decision cites.
**Re-running the analysis must produce the record exactly**, or the figure is no longer the
tool's output. Where a record carries the instant it was computed, the tool's one clock seam
is held at that instant, so the comparison is of everything the evidence determines.

Two records failed this when it was first asserted: `free-stack-doaj.json`, whose DOAJ
attribution had been generated before the analysis was revised in the same commit (and whose
old reading claimed a refusal "recorded on each" discovery, which the `before` arm never had),
and whose `source` was a Windows path. Both were regenerated with the current tool.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from tools import (
    free_stack_ablation,
    free_stack_arabic_final,
    free_stack_contribution,
    free_stack_doaj,
    free_stack_ndcg,
    free_stack_production,
    free_stack_retrieval,
    free_stack_translation,
    free_stack_translation_subsets,
)
from tools.paths import fingerprint


def _committed(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_the_arabic_headline_pairing_is_reproduced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    committed = free_stack_arabic_final.OUT
    monkeypatch.setattr(free_stack_arabic_final, "OUT", tmp_path / committed.name)

    assert free_stack_arabic_final.main() == 0

    assert (tmp_path / committed.name).read_text(encoding="utf-8") == _committed(committed)


def test_the_translated_provider_subsets_are_reproduced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    committed = free_stack_translation_subsets.OUT
    monkeypatch.setattr(free_stack_translation_subsets, "OUT", tmp_path / committed.name)

    assert free_stack_translation_subsets.main() == 0

    assert (tmp_path / committed.name).read_text(encoding="utf-8") == _committed(committed)


def test_the_translation_arm_report_is_reproduced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    committed = free_stack_translation.LAUNCH_PATH
    monkeypatch.setattr(free_stack_translation, "LAUNCH_PATH", tmp_path / committed.name)

    assert free_stack_translation.main(["report"]) == 0

    assert (tmp_path / committed.name).read_text(encoding="utf-8") == _committed(committed)


def test_the_campaign_report_is_reproduced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    committed = free_stack_retrieval.OUTPUT
    stamped = datetime.fromisoformat(json.loads(_committed(committed))["_at"])
    monkeypatch.setattr(free_stack_retrieval, "OUTPUT", tmp_path / committed.name)
    monkeypatch.setattr(free_stack_retrieval, "now", lambda: stamped)

    assert free_stack_retrieval.main(["report"]) == 0

    assert (tmp_path / committed.name).read_text(encoding="utf-8") == _committed(committed)


def test_the_doaj_history_and_measurement_are_reproduced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`history`, then `measure`, over a copy of the evidence document: each rewrites its own
    section and the document's `_at`, so each runs with the clock at its own instant."""
    committed = json.loads(_committed(free_stack_doaj.EVIDENCE))
    working = tmp_path / free_stack_doaj.EVIDENCE.name
    shutil.copy(free_stack_doaj.EVIDENCE, working)
    monkeypatch.setattr(free_stack_doaj, "EVIDENCE", working)

    history_at = datetime.fromisoformat(committed["history"]["_at"])
    monkeypatch.setattr(free_stack_doaj, "now", lambda: history_at)
    assert free_stack_doaj.main(["history"]) == 0

    measured_at = datetime.fromisoformat(committed["measurement"]["_at"])
    monkeypatch.setattr(free_stack_doaj, "now", lambda: measured_at)
    assert free_stack_doaj.main(["measure"]) == 0

    assert working.read_text(encoding="utf-8") == _committed(free_stack_doaj.EVIDENCE)


def test_the_history_names_its_source_relative_to_the_repository() -> None:
    """A record read on another machine must name the same file: never an absolute path,
    never a separator the reader's platform does not use."""
    committed = json.loads(_committed(free_stack_doaj.EVIDENCE))
    assert committed["history"]["source"] == "eval/papers/grades-v1.jsonl"


def test_the_ordering_ablation_is_reproduced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    committed = free_stack_ablation.OUTPUT
    stamped = datetime.fromisoformat(json.loads(_committed(committed))["_at"])
    monkeypatch.setattr(free_stack_ablation, "now", lambda: stamped)
    out = tmp_path / committed.name

    assert free_stack_ablation.report(["--out", str(out)]) == 0

    assert out.read_text(encoding="utf-8") == _committed(committed)


@pytest.mark.parametrize(
    "tool", [free_stack_ndcg, free_stack_contribution], ids=lambda m: m.__name__
)
def test_a_report_over_an_appendable_input_pins_what_it_read(tool: Any, tmp_path: Path) -> None:
    """Not a reproduction: these two read the canonical grades file, which later experiments
    append to, and `eval/papers/free-stack-ndcg-contribution.md` records which state produced
    the committed tables. What is held is that a record written now names its inputs exactly."""
    out = tmp_path / "report.json"

    assert tool.main(["report", "--out", str(out)]) == 0

    source = json.loads(out.read_text(encoding="utf-8"))["_source"]
    assert source["grades"] == fingerprint(tool.GRADES)
    assert source["raw"] == fingerprint(tool.RAW)
    assert source["grades"]["path"] == "eval/papers/free-stack-grades-v1.jsonl"


def test_the_production_order_record_is_reproduced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record the topology decision cites, recomputed from the committed campaign.

    Unlike the two appendable inputs above, this record is a reproduction: the campaign's rows and
    every grade are frozen, so the tool must produce these bytes. Because its `_method` records the
    shipping plan, a participation or weight change in `plans.py` fails here until the record is
    regenerated and the decision re-read.
    """
    committed = free_stack_production.OUTPUT
    stamped = datetime.fromisoformat(json.loads(_committed(committed))["_at"])
    monkeypatch.setattr(free_stack_production, "now", lambda: stamped)
    out = tmp_path / committed.name

    assert free_stack_production.main(["report", "--out", str(out)]) == 0

    assert out.read_text(encoding="utf-8") == _committed(committed)
