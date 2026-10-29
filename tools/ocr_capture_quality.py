"""§33.1 item 1's capture-quality experiment: the curves `ingestion/capture.py` reads its
thresholds from (§7.6, §10.3.4, §18.9 Group D).

```
uv run --group ingest python -m tools.ocr_capture_quality \
    --set eval/ocr/acceptance-v1 --out eval/ocr/capture-quality-v1/report.json
```

**This is what makes the capture standard evidence rather than taste.** §33.1 item 1 names scan
capture quality the irreversible variable of the whole book-library programme, and a threshold
nobody measured is a threshold nobody can defend. So the experiment takes clean Arabic pages
whose text is known exactly, degrades them one axis at a time along the five ways a capture
actually varies — resolution, JPEG compression, skew, contrast and blur — and scores the
adopted engine's text fidelity at every level with the same measure the acceptance gate uses.
The strictest level that still clears `capture.FIDELITY_FLOOR` is the floor; anything beneath
it is a capture to re-acquire.

**One axis at a time, deliberately.** A real bad capture is usually bad along more than one,
but a joint sweep cannot attribute a fidelity drop to resolution or to compression, and the
standard needs per-axis floors. The interaction is real and is named as a limitation in the
report rather than hidden by an aggregate.

**Its spend is §18.9 Group D**, the same `ocr_bakeoff` line the acceptance run files against,
because it is the same class of one-off evaluation work against the same hosted engine.

**Exit codes follow the other evaluation tools**: zero is a completed run, two is a run that
could not happen (a missing case set, an uninstalled engine) — never conflated, because a
broken harness must not look like a measured result.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx2
from PIL import Image, ImageEnhance, ImageFilter

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from eulen.knowledge.ingestion.bakeoff import Modality, bootstrap_interval, text_fidelity
from eulen.knowledge.ingestion.capture import FIDELITY_FLOOR, measure
from eulen.knowledge.ingestion.parsers import OcrEngine, PageImage
from eulen.knowledge.ingestion.runtime import build_ocr_engine
from tools.ocr_bakeoff import load_cases
from tools.spend import recorder

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2

BASE_LIMIT: Final = 3
"""How many clean pages seed the sweep.

**The densest Arabic pages available, deliberately.** A capture standard set on the easiest pages
would accept captures that fail on a real textbook, so the base is the three with the most truth
text — dense prose — where the same pixel width means smaller glyphs. The first sweep used short
historical-book blocks and the resolution curve stayed flat to 180 px, which is a finding about
the *base*, not about the floor. Three pages across the deepest level of every axis is enough to
see a collapse, and the base count travels in the report as `n`.
"""

MONTHLY_PAGE_BUDGET: Final = 500
"""The F0 free tier's monthly allowance, which the whole sweep stays inside by construction.

A run that would exceed it is refused before it spends, so this experiment cannot become the
reason a student's upload is throttled later in the month (§32.44)."""


def _png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="PNG")
    return buffer.getvalue()


def _jpeg(image: Image.Image, quality: int) -> bytes:
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def _at_resolution(image: Image.Image, long_edge: float) -> bytes:
    """The page resampled so its long edge is `long_edge` pixels — the resolution axis."""
    target = int(long_edge)
    scale = target / max(image.size)
    resized = image.resize(
        (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
        Image.Resampling.LANCZOS,
    )
    return _png(resized)


def _at_quality(image: Image.Image, quality: float) -> bytes:
    return _jpeg(image, int(quality))


def _at_skew(image: Image.Image, degrees: float) -> bytes:
    return _png(
        image.rotate(
            degrees, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=(255, 255, 255)
        )
    )


def _at_contrast(image: Image.Image, factor: float) -> bytes:
    return _png(ImageEnhance.Contrast(image).enhance(factor))


def _at_blur(image: Image.Image, radius: float) -> bytes:
    return _png(image.filter(ImageFilter.GaussianBlur(radius)))


def _at_shadow(image: Image.Image, factor: float) -> bytes:
    """The page darkened, as a capture under an uneven light measures — the underexposure axis."""
    return _png(ImageEnhance.Brightness(image).enhance(factor))


@dataclass(frozen=True, slots=True)
class Axis:
    """One way a capture varies, and the levels sampled along it."""

    name: str
    unit: str
    levels: tuple[float, ...]
    degrade: Callable[[Image.Image, float], bytes]
    higher_is_better: bool
    skips_smaller_pages: bool = False
    """Whether a page smaller than the level is skipped rather than upscaled.

    True on the resolution axis alone: upscaling a small page to a larger one adds no
    information, so scoring it would report the fidelity of the original size under a larger
    label. A level is scored over the pages that actually carry it, and `n` travels with the
    point so a thin level is visible rather than averaged in.
    """


AXES: Final[tuple[Axis, ...]] = (
    Axis(
        name="resolution",
        unit="long-edge-px",
        # Levels chosen to *find* the collapse, not to bracket a comfortable range: earlier
        # sweeps stopped at 300 px and every level still read ~0.90, which measured the range
        # rather than the floor. These reach an unreadable page.
        levels=(700, 500, 350, 250),
        degrade=_at_resolution,
        higher_is_better=True,
        skips_smaller_pages=True,
    ),
    Axis(
        name="compression",
        unit="jpeg-quality",
        levels=(95, 20, 5, 1),
        degrade=_at_quality,
        higher_is_better=True,
    ),
    Axis(
        name="skew",
        unit="degrees",
        levels=(0.0, 10.0),
        degrade=_at_skew,
        higher_is_better=False,
    ),
    Axis(
        name="contrast",
        unit="factor",
        levels=(1.0, 0.2, 0.05),
        degrade=_at_contrast,
        higher_is_better=True,
    ),
    Axis(
        name="blur",
        unit="gaussian-radius-px",
        # Fine-grained around the collapse the coarse sweep bracketed between radius 0 (0.98)
        # and 4 (0.01): a floor drawn from that bracket alone would be a choice, and these
        # levels make it a measurement.
        levels=(0.0, 1.0, 2.0, 3.0),
        degrade=_at_blur,
        higher_is_better=False,
    ),
    Axis(
        name="shadow",
        unit="brightness-factor",
        levels=(1.0, 0.2),
        degrade=_at_shadow,
        higher_is_better=True,
    ),
)


def _clean_cases(directory: Path) -> list[tuple[str, str, Path]]:
    """The densest Arabic typeset pages whose truth is exact, most text first.

    Born-digital and scanned alike. **Sorted by truth length rather than by page size**, because
    what makes a capture hard to read is how much text shares the same pixels, not how large the
    frame is: the densest page is the hard case, and a standard measured on an easy page would
    refuse nothing. Handwriting and table assets are excluded — their units are lines and cropped
    cells rather than pages, and a page-capture standard measured on a line would draw its floor
    in the wrong place.
    """
    case_set = load_cases(directory)
    selected = [
        (case.identifier, case.truth or "", case.source)
        for case in case_set.cases
        if case.language.split("-")[0] == "ar"
        and case.modality is Modality.TYPESET
        and case.truth.strip()
    ]
    return sorted(selected, key=lambda entry: len(entry[1]), reverse=True)[:BASE_LIMIT]


def _sweep(engine: OcrEngine, cases: Sequence[tuple[str, str, Path]]) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for axis in AXES:
        points: list[dict[str, Any]] = []
        for level in axis.levels:
            fidelities: list[float] = []
            metrics: list[dict[str, float]] = []
            failures = 0
            for _identifier, truth, source in cases:
                with Image.open(source) as opened:
                    image = opened.convert("RGB")
                if axis.skips_smaller_pages and max(image.size) < level:
                    continue
                content = axis.degrade(image, level)
                with Image.open(io.BytesIO(content)) as probe:
                    width, height = probe.width, probe.height
                measured = measure(content)
                metrics.append(
                    {
                        "contrast": measured.contrast,
                        "sharpness": measured.sharpness,
                        "bytes_per_pixel": measured.bytes_per_pixel,
                        "dark_fraction": measured.dark_fraction,
                        "long_edge": float(max(width, height)),
                    }
                )
                page = PageImage(number=1, content=content, width=width, height=height)
                try:
                    produced = engine.recognise((page,), language="ar").text
                except Exception:
                    # A page the service refused scores zero — but it is counted as a failure
                    # too, because a throttled call must not be read off the curve as a
                    # resolution collapse. The two look identical in a mean.
                    produced = ""
                    failures += 1
                fidelities.append(text_fidelity(produced, truth))
            points.append(
                {
                    "level": level,
                    "mean": round(sum(fidelities) / len(fidelities), 4) if fidelities else 0.0,
                    "n": len(fidelities),
                    "failures": failures,
                    "interval": bootstrap_interval(fidelities),
                    "metrics": {
                        key: round(sum(m[key] for m in metrics) / len(metrics), 5)
                        for key in (
                            "contrast",
                            "sharpness",
                            "bytes_per_pixel",
                            "dark_fraction",
                            "long_edge",
                        )
                    }
                    if metrics
                    else {},
                }
            )
        results[axis.name] = {"unit": axis.unit, "points": points}
        sys.stdout.write(
            f"{axis.name}: " + " ".join(f"{p['mean']:.3f}(n={p['n']})" for p in points) + "\n"
        )
    return results


def _thresholds(results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The strictest level on each axis whose mean fidelity still clears the floor.

    "Strictest" is per axis: the smallest resolution, the lowest quality, the largest skew, the
    lowest contrast and the largest blur that still clear. The level after it is where the
    standard draws its line.
    """

    def index_of_acceptance(name: str) -> int | None:
        points = results[name]["points"]
        ranked = [
            (position, point)
            for position, point in enumerate(points)
            if point["n"] > 0 and point["mean"] >= FIDELITY_FLOOR
        ]
        if not ranked:
            return None
        # Levels are ordered best-first within each axis as written, so the last acceptable
        # position is the strictest that still clears.
        return max(position for position, _ in ranked)

    thresholds: dict[str, Any] = {"fidelity_floor": FIDELITY_FLOOR}
    resolution = index_of_acceptance("resolution")
    thresholds["minimum_long_edge_pixels"] = (
        int(results["resolution"]["points"][resolution]["level"])
        if resolution is not None
        else None
    )
    compression = index_of_acceptance("compression")
    thresholds["minimum_bytes_per_pixel"] = (
        results["compression"]["points"][compression]["metrics"]["bytes_per_pixel"]
        if compression is not None
        else None
    )
    contrast = index_of_acceptance("contrast")
    thresholds["minimum_contrast"] = (
        results["contrast"]["points"][contrast]["metrics"]["contrast"]
        if contrast is not None
        else None
    )
    blur = index_of_acceptance("blur")
    thresholds["minimum_sharpness"] = (
        results["blur"]["points"][blur]["metrics"]["sharpness"] if blur is not None else None
    )
    skew = index_of_acceptance("skew")
    thresholds["maximum_skew_degrees"] = (
        float(results["skew"]["points"][skew]["level"]) if skew is not None else None
    )
    shadow = index_of_acceptance("shadow")
    thresholds["maximum_dark_fraction"] = (
        results["shadow"]["points"][shadow]["metrics"]["dark_fraction"]
        if shadow is not None
        else None
    )
    return thresholds


async def _record_spend(engine_name: str, pages: int) -> dict[str, object]:
    """File the sweep's spend on §25.2's stream against the same Group D activity the
    acceptance run uses, because it is the same hosted engine and the same class of one-off
    evaluation work (§32.72)."""
    from eulen.knowledge.ingestion.runtime import BILLED_OCR_ENGINES

    vendor = BILLED_OCR_ENGINES.get(engine_name)
    if vendor is None:
        return {"recorded": False, "reason": f"{engine_name} is not a per-page billed engine"}
    settings = load_settings(Environment.LOCAL)
    async with httpx2.AsyncClient() as http:
        spend = recorder(settings, http, Activity.OCR_BAKEOFF)
        await spend.record_vendor(vendor, pages)
        return spend.report()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--set", dest="case_set", required=True, type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--engine", default="azure-document-intelligence")
    arguments = parser.parse_args(argv)

    try:
        cases = _clean_cases(arguments.case_set)
        if not cases:
            raise ValueError(
                "the case set carries no born-digital Arabic typeset page to degrade. Build it "
                "with tools.ocr_corpus first."
            )
        settings = load_settings(Environment.LOCAL).model_copy(
            update={"ingestion_ocr_engine": arguments.engine}
        )
        engine = build_ocr_engine(settings)
        if engine is None or not engine.available():
            raise ValueError(f"the engine {arguments.engine!r} is not installed or configured")
    except (OSError, KeyError, ValueError) as error:
        sys.stderr.write(f"The capture sweep could not run: {error}\n")
        return EXIT_UNRUNNABLE

    planned = len(cases) * sum(len(axis.levels) for axis in AXES)
    if planned > MONTHLY_PAGE_BUDGET:
        sys.stderr.write(
            f"The sweep would spend {planned} pages, above the {MONTHLY_PAGE_BUDGET}-page "
            "budget; lower BASE_LIMIT or the axis levels.\n"
        )
        return EXIT_UNRUNNABLE

    results = _sweep(engine, cases)
    document = {
        "activity": "ocr_bakeoff",
        "engine": engine.name,
        "case_set": arguments.case_set.name,
        "fingerprint": load_cases(arguments.case_set).fingerprint(),
        "started_at": datetime.now(UTC).isoformat(),
        "fidelity_floor": FIDELITY_FLOOR,
        "base_cases": [identifier for identifier, _truth, _source in cases],
        "axes": results,
        "thresholds": _thresholds(results),
    }
    arguments.out.parent.mkdir(parents=True, exist_ok=True)
    arguments.out.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    spend = asyncio.run(_record_spend(engine.name, planned))
    sys.stdout.write(f"\nthresholds: {json.dumps(document['thresholds'], ensure_ascii=False)}\n")
    sys.stdout.write(f"spend: {json.dumps(spend, ensure_ascii=False)}\n")
    sys.stdout.write(f"report written to {arguments.out}\n")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
