"""The capture-quality experiment: the curve arithmetic and the sweep's bookkeeping.

**What is asserted here is the tool, not the numbers it produced.** The published curves live in
`eval/ocr/capture-quality-v1/report.json` and the thresholds they imply in
`eulen/knowledge/ingestion/capture.py`; a test that re-ran a real sweep would need a hosted
engine and half an hour. What can be held cheaply is the part that turns a curve into a floor —
the strictest level that still clears the fidelity floor — and the sweep's honest bookkeeping:
every axis scored, every point carrying its `n`, and a failed call counted as a failure rather
than silently read off the curve as a resolution collapse.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from eulen.knowledge.ingestion import capture
from eulen.knowledge.ingestion.parsers import (
    DocumentParseError,
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from tests.eulen.knowledge.ingestion.conftest import png
from tools import ocr_capture_quality

TRUTH = "الميتوكوندريا هي موقع الفسفرة التأكسدية في الخلايا حقيقية النواة وهي عضية مهمة"


def _point(level: float, mean: float, *, n: int = 2, **metrics: float) -> dict[str, Any]:
    return {
        "level": level,
        "mean": mean,
        "n": n,
        "failures": 0,
        "interval": [mean, mean],
        "metrics": {
            "long_edge": level,
            "contrast": 0.2,
            "sharpness": 500.0,
            "bytes_per_pixel": 0.5,
            "dark_fraction": 0.02,
            **metrics,
        },
    }


def _results(**axes: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """A full `results` mapping, with a single neutral point for any axis not named."""
    units = {
        "resolution": "long-edge-px",
        "compression": "jpeg-quality",
        "skew": "degrees",
        "contrast": "factor",
        "blur": "gaussian-radius-px",
        "shadow": "brightness-factor",
    }
    return {
        name: {"unit": unit, "points": axes.get(name, [_point(1.0, 0.9)])}
        for name, unit in units.items()
    }


def test_a_threshold_is_the_strictest_level_that_still_clears_the_floor() -> None:
    """Levels are written best-first, so the last acceptable position is the floor — the point
    below which fidelity has demonstrably fallen, not the first point that looks fine."""
    results = _results(
        resolution=[
            _point(900, 0.95),
            _point(700, 0.80),
            _point(500, 0.60),
        ]
    )

    thresholds = ocr_capture_quality._thresholds(results)

    assert thresholds["minimum_long_edge_pixels"] == 700
    assert thresholds["fidelity_floor"] == capture.FIDELITY_FLOOR


def test_a_level_with_no_pages_cannot_set_a_threshold() -> None:
    """An unmeasured level is not a measurement. A resolution level no base page reached records
    `n = 0`, and its zero mean must not be read as a collapse that draws the floor upward."""
    results = _results(
        resolution=[
            _point(900, 0.95, n=2),
            _point(500, 0.0, n=0),
            _point(300, 0.90, n=2),
        ]
    )

    thresholds = ocr_capture_quality._thresholds(results)

    assert thresholds["minimum_long_edge_pixels"] == 300


def test_an_axis_the_engine_fails_entirely_has_no_threshold() -> None:
    """When nothing clears the floor the answer is `None`, not a fabricated floor — the same
    `None`-versus-zero distinction the bake-off's grounding measures keep."""
    results = _results(blur=[_point(0.0, 0.4), _point(9.0, 0.1)])

    thresholds = ocr_capture_quality._thresholds(results)

    assert thresholds["minimum_sharpness"] is None


def test_compression_contrast_and_blur_read_their_own_metrics() -> None:
    """Each axis draws its floor from the metric the standard actually measures, not from the
    level label: a JPEG level is a quality and becomes a bytes-per-pixel floor, a blur radius
    becomes a sharpness floor."""
    results = _results(
        compression=[_point(95, 0.95, bytes_per_pixel=0.6), _point(5, 0.40, bytes_per_pixel=0.01)],
        contrast=[_point(1.0, 0.95, contrast=0.23), _point(0.05, 0.50, contrast=0.02)],
        blur=[_point(0.0, 0.95, sharpness=8800.0), _point(9.0, 0.30, sharpness=90.0)],
        skew=[_point(0.0, 0.95), _point(10.0, 0.60)],
    )

    thresholds = ocr_capture_quality._thresholds(results)

    assert thresholds["minimum_bytes_per_pixel"] == pytest.approx(0.6)
    assert thresholds["minimum_contrast"] == pytest.approx(0.23)
    assert thresholds["minimum_sharpness"] == pytest.approx(8800.0)
    assert thresholds["maximum_skew_degrees"] == pytest.approx(0.0)


def test_the_underexposure_ceiling_comes_from_the_shadow_curve() -> None:
    """A darkened page raises the near-black fraction; the ceiling is where fidelity falls."""
    results = _results(
        shadow=[
            _point(1.0, 0.90, dark_fraction=0.02),
            _point(0.2, 0.40, dark_fraction=0.60),
        ]
    )

    thresholds = ocr_capture_quality._thresholds(results)

    assert thresholds["maximum_dark_fraction"] == pytest.approx(0.02)


class _StubEngine:
    """A stand-in for the adopted engine that answers instantly, raising on request."""

    name = "stub"

    def __init__(self, text: str = TRUTH, *, fail: bool = False) -> None:
        self._text = text
        self._fail = fail

    def available(self) -> bool:
        return True

    def handles_handwriting(self) -> bool:
        return False

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        if self._fail:
            raise DocumentParseError(self.name, "the service refused the page")
        return ParsedDocument(
            pages=(ParsedPage(number=1, blocks=(ParsedBlock(text=self._text),)),), engine=self.name
        )


def _case(tmp_path: Path) -> tuple[str, str, Path]:
    """One base page large enough to carry the resolution axis's deepest level.

    Small pages are skipped there by design, so a tiny fixture would score `n = 0` on that axis
    and read as a missing measurement rather than the sweep's own skip rule.
    """
    path = tmp_path / "page.png"
    path.write_bytes(png(width=800, height=600))
    return ("ar-1", TRUTH, path)


def test_the_sweep_scores_every_axis_and_carries_n_and_failures(tmp_path: Path) -> None:
    """Every point records how many pages it scored and how many calls failed, so a mean is
    never read without its sample — and a throttled call cannot masquerade as degradation."""
    results = ocr_capture_quality._sweep(_StubEngine(), [_case(tmp_path)])

    assert set(results) == {axis.name for axis in ocr_capture_quality.AXES}
    resolution = results["resolution"]["points"][0]
    assert resolution["n"] == 1
    assert resolution["failures"] == 0
    assert "long_edge" in resolution["metrics"]


def test_a_failed_call_is_counted_rather_than_read_off_the_curve(tmp_path: Path) -> None:
    results = ocr_capture_quality._sweep(_StubEngine(fail=True), [_case(tmp_path)])

    for axis in ocr_capture_quality.AXES:
        for point in results[axis.name]["points"]:
            assert point["failures"] == 1
            assert point["mean"] == 0.0


def test_a_set_with_no_arabic_page_is_unrunnable(tmp_path: Path) -> None:
    """A broken sweep and a clean one are different answers; a set the experiment cannot use
    exits two rather than writing an empty curve that reads as a measured zero."""
    directory = tmp_path / "set"
    directory.mkdir()
    (directory / "page.png").write_bytes(png())
    (directory / "cases.json").write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "id": "en-1",
                        "language": "en",
                        "modality": "typeset",
                        "source": "page.png",
                        "truth": "An English sentence long enough to be usable here.",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    code = ocr_capture_quality.main(["--set", str(directory), "--out", str(tmp_path / "out.json")])

    assert code == ocr_capture_quality.EXIT_UNRUNNABLE


def test_the_entry_point_sweeps_and_writes_its_curves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole command, with the engine stubbed: a curve per axis, the thresholds read off
    them, and the document written where it was asked for."""
    directory = tmp_path / "set"
    directory.mkdir()
    (directory / "page.png").write_bytes(png(width=200, height=120))
    (directory / "cases.json").write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "id": "ar-1",
                        "language": "ar",
                        "modality": "typeset",
                        "capture": "native-digital",
                        "source": "page.png",
                        "truth": TRUTH,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ocr_capture_quality, "build_ocr_engine", lambda settings: _StubEngine())

    async def _no_spend(engine_name: str, pages: int) -> dict[str, object]:
        return {"recorded": False}

    monkeypatch.setattr(ocr_capture_quality, "_record_spend", _no_spend)
    destination = tmp_path / "curves.json"

    code = ocr_capture_quality.main(["--set", str(directory), "--out", str(destination)])

    assert code == ocr_capture_quality.EXIT_OK
    document = json.loads(destination.read_text(encoding="utf-8"))
    assert set(document["axes"]) == {axis.name for axis in ocr_capture_quality.AXES}
    assert document["thresholds"]["fidelity_floor"] == capture.FIDELITY_FLOOR
    assert document["base_cases"] == ["ar-1"]
