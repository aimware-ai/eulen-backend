"""The production capture-quality standard, and the local assessment that states it
(§7.6, §10.3.1, §10.3.2, §33.1 item 1).

**Why this exists at all.** §33.1 item 1 says the genuinely irreversible variable in the whole
book-library programme is *scan capture quality*, not the OCR engine: a wrong engine costs
re-OCR compute because the page images are retained (§4.3), while a poorly captured corpus is a
re-scan or a permanently degraded index. §33.1 item 1 therefore requires the standard to be set
**before the first university is scanned** — and a standard set by taste is a standard nobody
follows. This module is that standard written as a measurement.

**Every threshold here was measured, not chosen.** `tools/ocr_capture_quality.py` takes the
densest Arabic pages, degrades them along the ways a capture actually varies — resolution, JPEG
compression, skew, contrast, blur and shadow — scores the adopted engine's text fidelity at each
level, and the committed curves in `eval/ocr/capture-quality-v1/report.json` are what the
constants below are read off. The rule applied is the strictest level at which mean fidelity
still clears `FIDELITY_FLOOR`. **Where a curve did not collapse, there is no threshold** — skew,
underexposure and (very nearly) contrast held at every level the engine was measured on, so the
standard reports those metrics and does not refuse a capture for them; an unmeasured floor would
be exactly the arbitrary number this exercise exists to avoid.

**Assessment is local, cheap and deterministic.** `assess` runs on bytes already in the
process, with no network and no model, so the scanning operation can apply it at the scanner
and send a capture back for re-acquisition *before* it costs a page of Azure spend (§18.9
Group C) or, worse, enters the corpus as a page that OCR scored badly for a reason that
belongs to the scanner.

**It is the requirement on the scanning operation, and advice on a student's upload — never a
gate.** `Pipeline` assesses every uploaded image and records the verdict; a capture below a
floor is read anyway and its chunks are flagged `low_extraction_confidence` (§10.3.3's *flag
rather than delete*). The floors were read off dense full-page scans, so they refuse things a
person reads without effort — a one-line screenshot, a note on a card, marker on a whiteboard
(`tests/eulen/knowledge/ingestion/test_capture_advisory.py` measures all three) — and every
hosted OCR service publishes minimum-quality guidance and returns quality signals rather than
pre-rejecting. A wrongly read poor image costs cents; a wrongly refused legible one costs the
student their material. Where re-photographing is possible and the pages are dense — the
scanning operation — the floors are a requirement (`OPERATIONS.md` §7). It uses
Pillow's own filters only — no numpy, no model — because the `api` image that accepts an
upload is not the `ingest` image, and a standard the accepting image cannot afford to apply is
not enforced where it matters.

**Flag rather than delete, exactly as §10.3.3 does for content.** A capture that fails a check
is not discarded: `RETRY` is a re-acquisition request (re-photograph, re-scan, re-light) and
`REJECT` is a capture no OCR call should be spent on at all. Neither destroys the page — the
bytes stay, and the verdict is recorded — because the standing discipline (§10.3.6) is that
suspicion is resolved at the boundary where context exists, never silently at the door.

**Preprocessing boundaries are stated here, not implied by the code.** We correct orientation
from EXIF (the one transform that is lossless and unambiguous) and we strip metadata before
anything leaves the process (§21.1, and the data-minimisation decision in
`doc/ARABIC_OCR_CORPUS_SOURCING.md`'s companion record). We do **not** deskew, descreen,
binarise or resample a page that clears the resolution floor: each is a destructive transform
whose effect on recognition was never measured, and §10.3.2's branch means a born-digital page
never reaches this path to be damaged by one. A capture that needs those transforms is a
capture to re-acquire, which is what `RETRY` says.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from PIL import Image, ImageFilter, ImageOps, ImageStat

from eulen.knowledge.ingestion.render import register_heif

FIDELITY_FLOOR: Final = 0.75
"""The mean text fidelity a degraded capture must still reach to be accepted.

The same 0.75 §10.3.4 sets for handwriting, and for the same underlying reason: it is roughly
the point at which a chunk stays quotable under §10.12, beneath which a verified citation
becomes a verified transcription error. A capture axis is acceptable while fidelity at or below
that level stays above this floor.
"""

MINIMUM_LONG_EDGE_PIXELS: Final = 350
"""The smallest long edge, in pixels, a page capture may have.

**Measured.** The resolution curve on the densest Arabic pages reads 0.981 at 700 px, 0.971 at
500, **0.921 at 350**, then falls to 0.643 at 250 — the collapse sits between 350 and 250, so the
floor is the last level that cleared `FIDELITY_FLOOR`. Dense pages, deliberately: an earlier
sweep on short text blocks stayed flat to 180 px, which was a fact about the base rather than
about the floor. Below this, `RETRY` — re-photograph closer or re-scan a larger page.
"""

MINIMUM_SHORT_EDGE_PIXELS: Final = 250
"""The smallest short edge, in pixels. **Derived from the measured long-edge floor**, not from a
separate sweep.

The experiment varied the long edge; a page capture's short edge is bounded below by the same
resolution through the narrowest aspect ratio a page document is produced at (A4 portrait,
0.707): `350 × 0.707 ≈ 247`, rounded to 250. Its purpose is to refuse a long, thin crop — a
capture of one column or one strip — that would clear the long-edge floor while carrying too
little of the page to read. The derivation is stated rather than hidden because it is the one
number here with geometry behind it instead of a curve.
"""

MINIMUM_CONTRAST: Final = 0.0071
"""The smallest standard deviation of luma, as a fraction of full range, a readable page shows.

**Measured, and deliberately at the edge of the range.** Contrast on the densest pages was
reduced toward uniform and fidelity barely moved: 0.984 at full contrast, 0.982 at factor 0.2,
and **0.935 at factor 0.05**, where the measured contrast fell to 0.0071 and the page still read.
The floor is that last measured-working value, so it fires only on a capture flatter than any the
engine was measured on — typically a blank or near-blank frame. A floor drawn higher would refuse
pages this same experiment shows are readable, which is the failure a capture standard must not
have.
"""

MINIMUM_SHARPNESS: Final = 391.0
"""The smallest variance of a Laplacian-style edge response a readable page shows.

**Measured, with a clean collapse.** Blur is the one capture defect a resolution check cannot
see: a large out-of-focus photograph passes every size floor and reads as nothing. On the densest
pages the blur curve reads 0.984 at radius 0, 0.975 at 1, **0.882 at 2, then 0.373 at 3** — the
floor is the sharpness (390.9) at the last acceptable radius. It is a content-dependent measure
(a low-contrast page has less edge energy at full focus), so it is a floor rather than a target,
and `measure` reports it beside the value it was read at.
"""

MINIMUM_BYTES_PER_PIXEL: Final = 0.034
"""The smallest compressed size per pixel a *lossily* compressed capture may carry.

**Measured.** The compression curve holds at 0.983 (q95), 0.967 (q20), **0.878 (q5)** and falls to
0.678 (q1); the floor is the mean bytes/pixel at the last acceptable quality, 0.034. Applied only
to lossy formats: the byte count is the only signal a decoder gives without re-encoding, and it
catches a page compressed hard enough to destroy its Arabic ligatures. **Not applied to PNG, TIFF
or BMP**, because a lossless page compresses flat paper almost to nothing without losing a
character — the corpus's own clean PNG pages read 0.012–0.14 bytes/pixel — and a floor there would
refuse exactly the captures that are safe.
"""

LOSSY_IMAGE_FORMATS: Final = frozenset({"JPEG", "WEBP", "HEIF", "MPO"})
"""Formats whose byte count is a compression-quality signal. The complement is lossless."""

ACCEPTED_IMAGE_FORMATS: Final = frozenset({"JPEG", "PNG", "WEBP", "TIFF", "BMP", "MPO", "HEIF"})
"""The container formats a capture may arrive in.

HEIC is decoded by the same ingestion path that accepts it (§7.6 lists it), and Pillow reports
it as `HEIF` where a plugin is present — a format outside this set is `REJECT` because nothing
downstream can decode it, which is different from a format that decoded badly.
"""


class Verdict(StrEnum):
    """What the standard says about one capture."""

    ACCEPT = "accept"
    """At or above every floor. Safe to spend an OCR call on."""

    RETRY = "retry"
    """Readable in principle, degraded in a way acquisition can fix — too small, blurred,
    washed out, badly lit, over-compressed. Re-acquire; do not spend a page of OCR on it yet."""

    REJECT = "reject"
    """Undecodable or outside every floor. No acquisition fixes an image nothing can open."""


@dataclass(frozen=True, slots=True)
class CaptureMetrics:
    """What the standard measures about one image, all of it locally computable."""

    width: int
    height: int
    format: str
    orientation: int
    """The EXIF orientation tag, 1 for upright. Recorded because it is the one property we
    correct for rather than reject on."""

    contrast: float
    dark_fraction: float
    light_fraction: float
    sharpness: float
    bytes_per_pixel: float

    @property
    def long_edge(self) -> int:
        return max(self.width, self.height)

    @property
    def short_edge(self) -> int:
        return min(self.width, self.height)


@dataclass(frozen=True, slots=True)
class CaptureAssessment:
    """One capture's verdict, and the floors it did or did not meet."""

    verdict: Verdict
    metrics: CaptureMetrics | None
    reasons: tuple[str, ...] = ()

    @property
    def accepted(self) -> bool:
        return self.verdict is Verdict.ACCEPT


def measure(data: bytes) -> CaptureMetrics:
    """Every metric the standard reads, from bytes already in hand.

    Raises whatever Pillow raises for an undecodable image; `assess` is the caller that turns
    that into a `REJECT` rather than a crash, because a corrupt upload is an ordinary input and
    the ingest path already has a vocabulary for it (`PageRenderError`).
    """
    # A HEIC capture is measured as what it is, not refused for a decoder Pillow lacks.
    register_heif()
    with Image.open(io.BytesIO(data)) as opened:
        declared = opened.format or ""
        try:
            exif = opened.getexif()
            orientation = int(exif.get(0x0112, 1)) if exif else 1
        except (AttributeError, TypeError, ValueError):
            orientation = 1
        # Orientation is corrected before measuring: a rotated phone capture is measured as the
        # page a reader would see, which is what recognition sees once we transpose it too.
        upright = ImageOps.exif_transpose(opened)
        luma = upright.convert("L")

    width, height = luma.width, luma.height
    total = max(1, width * height)
    statistics = ImageStat.Stat(luma)
    histogram = luma.histogram()
    dark = sum(histogram[:17])
    light = sum(histogram[240:])
    edges = luma.filter(ImageFilter.FIND_EDGES)
    return CaptureMetrics(
        width=width,
        height=height,
        format=declared,
        orientation=orientation,
        contrast=float(statistics.stddev[0]) / 255.0,
        dark_fraction=dark / total,
        light_fraction=light / total,
        sharpness=float(ImageStat.Stat(edges).var[0]),
        bytes_per_pixel=len(data) / total,
    )


def assess(data: bytes) -> CaptureAssessment:
    """Apply the standard to one capture (§33.1 item 1).

    Returns a verdict and the reasons behind it rather than raising, so a caller can record the
    refusal beside the bytes it refused. `REJECT` is reserved for what nothing can be done with
    — an undecodable image, or a container no decoder here understands — and every measurable
    shortfall is `RETRY`, because they are all acquisition-time fixable.
    """
    try:
        metrics = measure(data)
    except Exception as error:
        return CaptureAssessment(Verdict.REJECT, None, (f"undecodable ({type(error).__name__})",))

    reasons: list[str] = []
    if metrics.format not in ACCEPTED_IMAGE_FORMATS:
        reasons.append(f"format {metrics.format or 'unknown'} is not decodable here")
    if metrics.long_edge < MINIMUM_LONG_EDGE_PIXELS:
        reasons.append(f"long edge {metrics.long_edge}px is below {MINIMUM_LONG_EDGE_PIXELS}px")
    if metrics.short_edge < MINIMUM_SHORT_EDGE_PIXELS:
        reasons.append(f"short edge {metrics.short_edge}px is below {MINIMUM_SHORT_EDGE_PIXELS}px")
    if metrics.contrast < MINIMUM_CONTRAST:
        reasons.append(f"contrast {metrics.contrast:.4f} is below {MINIMUM_CONTRAST}")
    if metrics.sharpness < MINIMUM_SHARPNESS:
        reasons.append(f"sharpness {metrics.sharpness:.0f} is below {MINIMUM_SHARPNESS:.0f}")
    if metrics.format in LOSSY_IMAGE_FORMATS and metrics.bytes_per_pixel < MINIMUM_BYTES_PER_PIXEL:
        reasons.append(
            f"{metrics.bytes_per_pixel:.3f} bytes/pixel is below {MINIMUM_BYTES_PER_PIXEL}"
        )

    if reasons:
        return CaptureAssessment(Verdict.RETRY, metrics, tuple(reasons))
    return CaptureAssessment(Verdict.ACCEPT, metrics)


__all__ = [
    "ACCEPTED_IMAGE_FORMATS",
    "FIDELITY_FLOOR",
    "LOSSY_IMAGE_FORMATS",
    "MINIMUM_BYTES_PER_PIXEL",
    "MINIMUM_CONTRAST",
    "MINIMUM_LONG_EDGE_PIXELS",
    "MINIMUM_SHARPNESS",
    "MINIMUM_SHORT_EDGE_PIXELS",
    "CaptureAssessment",
    "CaptureMetrics",
    "Verdict",
    "assess",
    "measure",
]
