"""§33.1 item 1: the Arabic OCR/parsing acceptance gate, as a harness (§10.3.3, §10.3.4,
§18.9 Group D, §22.1, §32.72).

**The highest-priority experiment in the whole research effort**, and the reason it exists is
stated in §10.3.4 rather than assumed here: *shipping the book library without it risks a
corpus that silently does not work in one of Eulen's two equal languages* (§22.1). Neither
`Unlimited-OCR` nor `opendataloader-pdf`'s deterministic core has demonstrated Arabic
competence, and the latter's Java core has zero bidi handling. `PaddleOCR-VL` is the only
model examined across the entire effort with a published, quantified Arabic
document-parsing number.

**Three scores per engine per language, and one of them is not optional.** §33.1 item 1 asks
for reading order, text fidelity and table structure; §7.6 adds that the gate **must cover
handwriting**, because handwritten notes are on the day-one accepted list and handwriting OCR
is a distinct capability from typeset OCR. A run that scored only typeset pages would clear an
engine for something nobody measured, which is exactly what `OcrEngine.handles_handwriting`
refuses to assert on a vendor's word.

**`pdfplumber` is the measurement harness, as §33.1 item 1 names it** — "measured with
`pdfplumber`'s char-level output as the harness". Where a case supplies a born-digital PDF,
its own text layer is the ground truth and nobody has to transcribe it; where the case is a
scan or a photograph, the ground truth is a human transcription carried in the case file.

**For left-to-right text only** (§32.88). `pdfplumber` lays characters out by their x
position, so an Arabic line comes back in visual order and in presentation forms: a correct
engine scored 0.073 against it and a reversed one 0.080, which inverts the ranking the gate
exists to produce. An Arabic case therefore carries a transcription, and a set with one that
does not is refused rather than scored.

**Every score is reproducible, and the run report says how.** §10.3.4 requires the winner
recorded *with its numbers*, so a report carries the case-set fingerprint, the engine
identifiers, and every per-case metric — not a verdict. A verdict nobody can recompute is a
decision somebody has to take on trust.

**Group D spend is recorded twice, in two places that check each other** (§32.72). Every
`EngineReport` carries `ACTIVITY`, the page count, the wall-clock and the engine's own reported
cost — the run's account of itself — and `tools/ocr_bakeoff.py` files the same spend on §25.2's
stream, where it is summable against every other activity. A hosted engine bills per page and is
a `vendor_call`; a local engine spends CPU on hardware already paid for and files nothing.

**Nothing here selects an engine.** The harness measures; `INGESTION_OCR_ENGINE` and
`INGESTION_OCR_HANDWRITING_ACCEPTED` are what a person sets from the result, which is what
keeps §10.3.4's *"changes a configuration value and a dependency, not the pipeline"* literally
true.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from random import Random
from typing import Any, Final

from eulen.accounts.events.activity import Activity
from eulen.knowledge.ingestion.parsers import (
    DocumentParseError,
    OcrEngine,
    PageImage,
    ParsedDocument,
)
from eulen.knowledge.ingestion.render import render_pages, single_image
from eulen.knowledge.text import ARABIC_SUBTAG

logger = logging.getLogger(__name__)

ACTIVITY: Final = Activity.OCR_BAKEOFF
"""§18.9 Group D's activity for this run, as §32.72 fixes it.

A dimension on §25.2's cost stream rather than a `purpose`, because a bake-off creates no
`generations` row and §9.4's closed enum admits no member that could never appear in the
column.

`tools/ocr_bakeoff.py` files this run's spend against it on §25.2's stream, per **page** a
hosted engine read. It is the kernel's own member, not a copy of its wire value, so the run
report and the stream cannot name the run differently.
"""


class Modality(StrEnum):
    """What kind of page a case is, because an engine can be good at one and useless at
    another.

    §7.6 accepts handwritten notes from day one and calls handwriting OCR *a distinct
    capability from typeset OCR*, so an aggregate score across both would let a strong typeset
    engine carry a handwriting failure past the gate — which is the specific way this
    experiment could produce a wrong answer that looks right.
    """

    TYPESET = "typeset"
    """A printed page: a textbook scan, a digital PDF, a photographed printed page."""

    HANDWRITTEN = "handwritten"
    """A student's own notes. §7.6's day-one accepted type and §10.3.4's added bar."""

    TABLE = "table"
    """A page whose content is a table. Scored separately because §33.1 item 1 names table
    structure as its own measure, and because table extraction is where `opendataloader-pdf`'s
    own benchmark put Docling at 0.887 against its 0.489."""


class Capture(StrEnum):
    """How a page reached the engine, because a scan and a born-digital file are not the same
    measurement.

    **§10.3.2's branch is a cost model, and this is the same distinction applied to the
    corpus.** A born-digital page carries its own text layer and is a test of reproduction; a
    genuine scan carries the scanner's own artefacts — skew, bleed-through, a paper tint, a
    capture resolution — and is a test of recognition, which is the capability Eulen sells when
    it accepts a photographed page (§7.6). A mean over both is the number that lets an engine
    that only reproduces a text layer look like one that reads paper, so the report never
    aggregates across `Capture` and the corpus labels every case.

    **The label is provenance, never a guess from pixels.** A bucket's capture is set by where
    its rows came from — a scanned book collection, a rendered digital source, a phone capture —
    and travels into `cases.json` with the case. Inferring it from an image would make the one
    variable the comparison turns on a classifier's opinion about itself.
    """

    NATIVE_DIGITAL = "native-digital"
    """A page that exists as a digital document: a rendered PDF page, an exported slide, a
    text-layer page that was rasterised for scoring. No capture artefacts by construction."""

    SCAN = "scan"
    """A page photographed or scanned from paper. §10.3.2's branch exists because this is a
    different question from a text layer, and §33.1 item 1's iPhone captures live here."""


METRICS: Final = ("reading_order", "text_fidelity", "table_structure")
"""The three scores §33.1 item 1 names, in the order every table prints them.

One tuple rather than three literals scattered through the report, so a summary, its counts
and its intervals are always keyed by the same names and a fourth measure cannot appear in one
and be missing from another.
"""


@dataclass(frozen=True, slots=True)
class Case:
    """One page of the acceptance set, and what it should read as."""

    identifier: str
    language: str
    modality: Modality
    source: Path
    """The file this page comes from — a PDF, or an image."""

    page: int = 1
    truth: str = ""
    """The ground-truth text, where a human supplied one.

    Empty means the harness derives it: `pdfplumber`'s char-level output from a born-digital
    left-to-right source is exact and needs no transcription (§33.1 item 1). A scan or a
    photograph has no text layer, and an Arabic page's layer does not read back in order
    (§32.88), so their truth has to be transcribed and carried here — and a case that is
    neither derivable nor transcribed cannot be scored, which `CaseSet.validate` refuses
    rather than silently skipping.
    """

    truth_rows: tuple[tuple[str, ...], ...] = ()
    """The table's cells, row by row, for a `TABLE` case. Empty for every other modality."""

    capture: Capture = Capture.SCAN
    """How this page reached the engine.

    Defaulted to `SCAN` rather than to `NATIVE_DIGITAL`, because the default is what a case set
    that says nothing gets and the two directions are not equally costly: mislabelling a scan as
    born-digital would let capture artefacts be scored as if they were a text layer and hidden
    inside the easier number, while mislabelling a born-digital page as a scan only makes an
    engine's scan figure conservative. The loader reads the real value from `cases.json`; the
    default is the safe answer for a set old enough not to carry one.
    """


@dataclass(frozen=True, slots=True)
class CaseSet:
    """The acceptance set, and the assets §33.1 item 1 requires it to be built from.

    KITAB-Bench (ACL 2025, 8,809 samples) and Misraj-DocOCR (400 expert-verified Arabic
    images) are off-the-shelf and cover handwriting among their domains; 20–30 real scanned
    Jordanian textbook pages **including phone-camera captures** and ~10 digital Arabic PDFs
    are the part nobody else has. The last two come from the scanning operation, which is an
    external dependency (plan §0.5) — so this harness is complete before they exist and the
    run it performs is only as good as the set it is pointed at, which is why the report
    fingerprints the set.
    """

    cases: tuple[Case, ...]
    name: str = "acceptance"

    def validate(self) -> None:
        """Refuse a set that cannot produce an honest number.

        Four refusals, and each closes a way this experiment could report a figure that looks
        like evidence and is not: a case with neither a text layer nor a transcription cannot
        be scored at all; an Arabic case without one would be scored against a text layer that
        reads back in visual order (§32.88); a set with no handwriting would clear an engine
        for a capability §7.6 sells; and a set in one language would answer §22.1's question
        for half of it.
        """
        if not self.cases:
            raise ValueError("An acceptance set with no cases scores nothing.")

        unscoreable = [
            case.identifier
            for case in self.cases
            if not case.truth and case.source.suffix.casefold() != ".pdf"
        ]
        if unscoreable:
            raise ValueError(
                "These cases carry no ground truth and no text layer to derive one from: "
                f"{', '.join(sorted(unscoreable))}."
            )

        untranscribed = [case.identifier for case in self.cases if _needs_transcription(case)]
        if untranscribed:
            raise ValueError(
                "These Arabic cases carry no transcription, and their text layer cannot stand "
                "in for one: pdfplumber reads Arabic back in visual order and in presentation "
                f"forms (§32.88): {', '.join(sorted(untranscribed))}."
            )

        modalities = {case.modality for case in self.cases}
        if Modality.HANDWRITTEN not in modalities:
            raise ValueError(
                "The set contains no handwritten cases. §7.6 accepts handwritten notes from "
                "day one and §10.3.4 requires the acceptance bar to cover them, so a run "
                "without them cannot clear an engine for handwriting."
            )

        languages = {case.language.split("-")[0].casefold() for case in self.cases}
        if not {"ar", "en"} <= languages:
            raise ValueError(
                "The set must carry both Arabic and English cases. §22.1 makes the two "
                "languages equal, and an engine scored in one of them is unscored."
            )

    def fingerprint(self) -> str:
        """A digest of what was scored, so a number can be tied to the set that produced it.

        Over the case identifiers, languages, modalities, captures and truths — not over the
        files — because what makes two runs comparable is that they asked the same questions,
        and a re-scan of the same page at a different resolution is the same question.

        A table's cells are not in it, and the published runs are tied to the digest without
        them: a set whose cells alone were corrected starts a checkpoint of its own.
        """
        digest = hashlib.sha256()
        for case in sorted(self.cases, key=lambda entry: entry.identifier):
            digest.update(
                f"{case.identifier}\x1f{case.language}\x1f{case.modality.value}\x1f"
                f"{case.capture.value}\x1f{case.page}\x1f{case.truth}".encode()
            )
        return digest.hexdigest()


def normalise(text: str) -> str:
    """One string, in the form every score below compares.

    NFC and collapsed whitespace — the same normalisation `knowledge/text.py` allows §10.12's
    substring check, and deliberately no more. Case folding or punctuation stripping would
    flatter every engine equally and would stop the number describing what a student would
    read.
    """
    return " ".join(unicodedata.normalize("NFC", text).split())


def _tokens(text: str) -> list[str]:
    return normalise(text).split()


BOOTSTRAP_RESAMPLES: Final = 2_000
BOOTSTRAP_SEED: Final = 20_240_930
"""A percentile bootstrap, seeded so a report is reproducible byte for byte (§10.3.4).

**A mean over a few dozen pages is a point estimate, and at this corpus size the interval
around it is wider than most of the differences between engines.** Reporting the mean alone
would invite a reader to treat 0.005 as a gap when the sampling interval is 0.05, which is the
opposite of the reproducibility §10.3.4 asks a report to carry. Two thousand resamples is the
standard floor for a stable 95% percentile interval, and the seed is fixed rather than drawn so
that a re-run of the same set reproduces the same interval — an interval that moved on every
run would be a second source of noise beside the one it is measuring.
"""


def bootstrap_interval(
    values: Sequence[float],
    *,
    seed: int = BOOTSTRAP_SEED,
    resamples: int = BOOTSTRAP_RESAMPLES,
    confidence: float = 0.95,
) -> tuple[float, float] | None:
    """The percentile-bootstrap interval of a mean, or `None` where nothing was scored.

    `None` rather than a degenerate interval for an empty sample, for the reason `grounded`
    gives: an interval around no observations would publish a precision nobody has. A sample of
    one produces the single value as both ends, which is honest — one page does not estimate a
    population — and the report carries `n` beside every interval so a reader can see that.
    """
    if not values:
        return None
    rng = Random(seed)
    size = len(values)
    means = sorted(
        sum(values[rng.randrange(size)] for _ in range(size)) / size for _ in range(resamples)
    )
    tail = (1.0 - confidence) / 2.0
    low = means[min(resamples - 1, max(0, int(tail * resamples)))]
    high = means[min(resamples - 1, max(0, int((1.0 - tail) * resamples) - 1))]
    return round(low, 4), round(high, 4)


def edit_distance(left: Sequence[str], right: Sequence[str]) -> int:
    """Levenshtein distance between two sequences, iteratively.

    Iterative and single-row, because a page of a textbook is a few thousand characters and a
    recursive implementation over the whole set would spend the run's time on stack frames.
    """
    if not left:
        return len(right)
    previous = list(range(len(right) + 1))
    for index, item in enumerate(left, start=1):
        current = [index]
        for position, other in enumerate(right, start=1):
            current.append(
                min(
                    previous[position] + 1,
                    current[position - 1] + 1,
                    previous[position - 1] + (item != other),
                )
            )
        previous = current
    return previous[-1]


def text_fidelity(produced: str, truth: str) -> float:
    """`1 - normalised character edit distance`, in `[0, 1]` (§33.1 item 1).

    Character-level rather than word-level, and that is the choice that makes the number mean
    anything in Arabic: Arabic is written with an abjad whose diacritics and letter forms are
    separate code points, so a word-level score reports a whole word wrong for a single
    misrecognised shadda — and `PaddleOCR-VL`'s published Arabic figure (edit distance 0.122)
    is a character measure, so scoring any other way would make Eulen's numbers incomparable
    with the one published number that exists.
    """
    left, right = normalise(produced), normalise(truth)
    if not right:
        return 1.0 if not left else 0.0
    return max(0.0, 1.0 - edit_distance(left, right) / len(right))


def reading_order(produced: str, truth: str) -> float:
    """How much of the truth's word *order* survived, in `[0, 1]` (§33.1 item 1).

    The longest common subsequence of the two token streams, over the truth's length. Order is
    scored separately from fidelity because they fail separately and for different reasons: a
    two-column page read straight across produces every word correctly in the wrong sequence,
    which fidelity barely notices and which makes every chunk taken from that page a
    interleaving of two arguments.
    """
    produced_tokens, truth_tokens = _tokens(produced), _tokens(truth)
    if not truth_tokens:
        return 1.0 if not produced_tokens else 0.0

    previous = [0] * (len(truth_tokens) + 1)
    for token in produced_tokens:
        current = [0]
        for index, other in enumerate(truth_tokens, start=1):
            current.append(
                previous[index - 1] + 1 if token == other else max(previous[index], current[-1])
            )
        previous = current
    return previous[-1] / len(truth_tokens)


def table_structure(produced: str, rows: Sequence[Sequence[str]]) -> float:
    """The share of the table's cells that appear in the produced text, in `[0, 1]`.

    Cell recovery rather than a grid comparison, deliberately. §10.3.4's engine-agnostic
    contract emits blocks and rectangles rather than a table model, so comparing grids would
    measure how well each engine's own table representation survived translation into a shape
    it does not have — which is a fact about the harness. What a grounded answer actually
    needs is that the cells are present and readable in the chunk, and that is what this
    counts.
    """
    cells = [normalise(cell) for row in rows for cell in row if normalise(cell)]
    if not cells:
        return 1.0
    body = normalise(produced)
    return sum(1 for cell in cells if cell in body) / len(cells)


# --------------------------------------------------------------------- grounding ---
#
# §10.4 makes `(document_id, page, bbox)` the addressing primitive, and until now this
# harness scored only the text half of that pair. An engine could have returned perfect
# prose against rectangles pointing at the wrong part of the page and every number here
# would still have risen. These measures close that hole.


GROUNDED_FLOOR: Final = 0.5
"""Agreement at which a rectangle counts as pointing at its own text.

Half the characters rather than all of them, because the verifier below is itself an OCR
engine reading a small crop: demanding an exact match would score the verifier's own errors
as the candidate's mislocation. Half sits comfortably above what a wrong region produces — a
box over the neighbouring column agrees with its claimed text at close to zero — and
comfortably below what a right one does.
"""


@dataclass(frozen=True, slots=True)
class GroundedBlock:
    """One block as an engine returned it: what it says, and where it says that is."""

    text: str
    bbox: tuple[float, float, float, float] | None = None
    """`(x0, y0, x1, y1)` in the page image's own pixels, or `None` where the engine returned
    text with no rectangle at all — a different answer from a wrong rectangle, and scored as
    one."""


@dataclass(frozen=True, slots=True)
class GroundingScore:
    """How well one page's rectangles did their job."""

    blocks: int
    boxed: int

    valid: float
    """Fraction of returned rectangles usable at all: inside the page, positive area. An
    unusable rectangle is not a near miss — §10.4's check constraint would refuse the row."""

    localisation: float
    """Mean agreement between what each rectangle claims and what is actually inside it."""

    well_grounded: float
    """Fraction of rectangles clearing `GROUNDED_FLOOR`.

    Reported beside the mean because the two fail differently: a mean of 0.6 describes both
    an engine slightly blurry everywhere and an engine two-thirds right and one-third
    pointing somewhere else entirely, and only the second breaks a citation highlight.
    """

    coverage: float
    """Fraction of the page's ground truth living inside some rectangle.

    An engine that boxes one confident line and drops the rest scores well on all three
    measures above while losing most of the page to citation, so presence is scored too.
    """


def box_validity(blocks: Sequence[GroundedBlock], width: float, height: float) -> float:
    """Fraction of rectangles inside the page and enclosing a positive area.

    Checked before anything is cropped, because an inverted or out-of-bounds rectangle makes
    every later measure meaningless rather than merely bad.
    """
    boxed = [block.bbox for block in blocks if block.bbox is not None]
    if not boxed:
        return 0.0
    good = 0
    for x0, y0, x1, y1 in boxed:
        if x1 > x0 and y1 > y0 and x0 >= -1 and y0 >= -1 and x1 <= width + 1 and y1 <= height + 1:
            good += 1
    return good / len(boxed)


def coverage(blocks: Sequence[GroundedBlock], truth: str) -> float:
    """The share of truth words that sit inside some rectangle.

    Words rather than characters, and membership rather than sequence: the question is
    whether a student following a citation could be shown this part of the page at all, which
    is about presence. `reading_order` already scores sequence.
    """
    wanted = _tokens(truth)
    if not wanted:
        return 1.0
    inside: set[str] = set()
    for block in blocks:
        if block.bbox is not None:
            inside.update(_tokens(block.text))
    return sum(1 for word in wanted if word in inside) / len(wanted)


DEFAULT_GROUNDING_LIMIT: Final = 6
"""How many of a page's rectangles are read back, largest first.

The verification pass is the expensive half of the harness — one recognition per rectangle,
against engines that emit between four and several hundred per page — so it is a sample, and
the sample size is part of the measurement: two runs at different limits are not comparable,
which is why the report records the value it used.

Six rather than more because the largest rectangles carry most of a page's text and the curve
flattens quickly; more than that buys precision on the blocks a citation is least likely to
land in.
"""

MINIMUM_CROP: Final = 16
"""Smallest side, in pixels, a rectangle must have before its contents are read back.

Below this a crop carries no legible text, so the agreement it would produce would describe
the crop's size rather than the rectangle's correctness.
"""


def _crop(image: Any, bbox: tuple[float, float, float, float], pad: int = 2) -> Any:
    x0, y0, x1, y1 = bbox
    return image.crop(
        (
            max(0, int(x0) - pad),
            max(0, int(y0) - pad),
            min(image.width, int(x1) + pad),
            min(image.height, int(y1) + pad),
        )
    )


def localisation(
    blocks: Sequence[GroundedBlock],
    seen: PageImage,
    reference: OcrEngine,
    *,
    language: str | None = None,
    limit: int = DEFAULT_GROUNDING_LIMIT,
) -> tuple[float, float]:
    """Read what is actually inside each rectangle and compare it with the claim.

    **This is what the grounding question reduces to.** A rectangle is right when the text
    attached to it is the text drawn there, and without hand-annotated boxes the only way to
    establish that is to look: crop the region out of the page the engine was shown and
    recognise it with an engine that is not the one under test.

    The verifier is a confound, and is deliberately the same independent engine for every
    candidate — so comparison between candidates holds even though the absolute figure
    carries the verifier's own error. It also cannot confirm what it cannot read, Arabic
    handwriting most obviously, which makes a low score there a statement about two engines
    rather than one. A report that does not say so is misreporting it.

    `limit` scores the largest rectangles rather than all of them: a page can carry a hundred,
    each needing its own recognition pass, and the largest blocks carry most of the text.
    """
    from PIL import Image

    boxed = [b for b in blocks if b.bbox is not None and normalise(b.text)]
    if not boxed:
        return 0.0, 0.0

    def area(block: GroundedBlock) -> float:
        x0, y0, x1, y1 = block.bbox or (0.0, 0.0, 0.0, 0.0)
        return max(0.0, x1 - x0) * max(0.0, y1 - y0)

    boxed.sort(key=area, reverse=True)
    page = Image.open(io.BytesIO(seen.content)).convert("RGB")

    agreements: list[float] = []
    for block in boxed[:limit]:
        # Intersect with the page before cropping. A rectangle that is inverted, or that lies
        # wholly outside the page, addresses nothing — and clamping such a box to the page
        # produces an inverted one, which PIL refuses. `box_validity` counts these; here they
        # simply localise nothing.
        x0, y0, x1, y1 = block.bbox or (0.0, 0.0, 0.0, 0.0)
        x0, y0 = max(0.0, min(x0, x1)), max(0.0, min(y0, y1))
        x1, y1 = min(float(page.width), max(x0, x1)), min(float(page.height), max(y0, y1))
        if x1 - x0 < MINIMUM_CROP or y1 - y0 < MINIMUM_CROP:
            agreements.append(0.0)
            continue
        window = _crop(page, (x0, y0, x1, y1))
        if window.width < MINIMUM_CROP or window.height < MINIMUM_CROP:
            # Too small to carry legible text, and the reference detector segfaults on some
            # degenerate shapes — a native crash cannot be caught, so it has to be avoided.
            agreements.append(0.0)
            continue
        buffer = io.BytesIO()
        window.save(buffer, format="PNG")
        image = PageImage(
            number=1,
            content=buffer.getvalue(),
            width=window.width,
            height=window.height,
        )
        try:
            read = reference.recognise((image,), language=language).text
        except (DocumentParseError, OSError, ValueError):
            agreements.append(0.0)
            continue
        agreements.append(text_fidelity(read, block.text))

    mean = sum(agreements) / len(agreements)
    cleared = sum(1 for value in agreements if value >= GROUNDED_FLOOR) / len(agreements)
    return mean, cleared


def score_grounding(
    blocks: Sequence[GroundedBlock],
    case: Case,
    seen: PageImage,
    reference: OcrEngine,
    *,
    limit: int = DEFAULT_GROUNDING_LIMIT,
) -> GroundingScore:
    """Every grounding measure for one page, over the image of it the engine was shown.

    An engine that returned text and no rectangles scores zero here rather than being
    excluded, for the same reason `CaseScore.failed` scores zero: a measure that quietly
    skips what an engine cannot do reports a number that rises as capability falls.

    `limit` is how many of the page's rectangles are read back, largest first. It is a
    parameter rather than a constant because the verification pass is the expensive half of
    the whole harness — one recognition per rectangle, against engines that emit anywhere
    between four and a hundred per page — and the sample has to be the same for every
    candidate in a run for the comparison to hold.
    """
    boxed = sum(1 for block in blocks if block.bbox is not None)
    if not blocks or not boxed:
        return GroundingScore(len(blocks), 0, 0.0, 0.0, 0.0, 0.0)
    mean, cleared = localisation(blocks, seen, reference, language=case.language, limit=limit)
    return GroundingScore(
        blocks=len(blocks),
        boxed=boxed,
        valid=round(box_validity(blocks, seen.width, seen.height), 4),
        localisation=round(mean, 4),
        well_grounded=round(cleared, 4),
        coverage=round(coverage(blocks, ground_truth(case)), 4),
    )


@dataclass(frozen=True, slots=True)
class CaseScore:
    """One engine's result on one case."""

    case: str
    language: str
    modality: Modality
    capture: Capture
    reading_order: float
    text_fidelity: float
    table_structure: float
    seconds: float
    failed: bool = False
    """Whether the engine raised. **Scored as zero rather than skipped**, for the reason
    `evaluation/tier1.py` records: the one failure an evaluation harness must not have is a
    number that goes *up* as coverage decays, and silently dropping the cases an engine could
    not read is exactly how that happens."""

    grounding: GroundingScore | None = None
    """This page's rectangles, verified — or `None` where the run scored no grounding.

    `None` and a zero are different answers and the report keeps them apart: zero means the
    engine returned rectangles that point at the wrong things, and `None` means nobody looked.
    A run looks only when it is given a reference engine to look with (`--reference`).
    """


@dataclass(frozen=True, slots=True)
class EngineReport:
    """Everything §10.3.4 requires recorded about one engine."""

    engine: str
    activity: Activity = ACTIVITY
    scores: tuple[CaseScore, ...] = field(default_factory=tuple)
    pages: int = 0
    pages_read: int = 0
    """The pages this run itself put to the engine: `pages` without those a resumed run kept,
    whose reading the run that did it has already filed."""

    seconds: float = 0.0
    """What reading every case took, the cases a resumed run kept included.

    The unit a *local* engine's cost is reconstructed from: three of the five run on hardware
    the ingestion image already pays for, so seconds are what they spend and the ledger
    would be wrong to carry them as money."""

    cost_usd: float = 0.0
    """What this engine spent, from the provider's own reported figure.

    Zero for a local engine, and that zero is a real answer rather than a missing one: its
    marginal cost is CPU on a machine the ingestion image already pays for. For a hosted
    engine it is the number §18.9 Group C actually needs — book-library OCR is the largest
    single item on the platform-cost register, and a per-page price against a corpus measured
    in hundreds of thousands of pages is what decides whether the accuracy is affordable.

    **Reported here and filed in the ledger, not one or the other.** This is the run's own
    account, checkable against `tools.ledger --report register`, which is where the same
    spend is summable against every other activity's (§25.2, §32.72).
    """

    @property
    def failures(self) -> int:
        """Cases the engine could not read at all — the reliability axis.

        Distinct from a low score: an engine that returns bad text on every page is usable
        and disappointing, while one that raises on a tenth of them is a pipeline that will
        put a tenth of the corpus into §7.7's `failed` state.
        """
        return sum(1 for score in self.scores if score.failed)

    @property
    def seconds_per_page(self) -> float:
        return self.seconds / self.pages if self.pages else 0.0

    @property
    def cost_per_page_usd(self) -> float:
        return self.cost_usd / self.pages if self.pages else 0.0

    def by(
        self,
        *,
        language: str | None = None,
        modality: Modality | None = None,
        capture: Capture | None = None,
    ) -> tuple[CaseScore, ...]:
        return tuple(
            score
            for score in self.scores
            if (language is None or score.language.split("-")[0].casefold() == language)
            and (modality is None or score.modality is modality)
            and (capture is None or score.capture is capture)
        )

    def interval(self, metric: str, **selector: Any) -> tuple[float, float] | None:
        """The bootstrap interval of one metric's mean over a slice (§10.3.4).

        Beside `mean` rather than instead of it: the mean is what the ledger and the table
        read, and the interval is what says how much of a difference between two engines at
        this corpus size is sampling rather than capability.
        """
        return bootstrap_interval([float(getattr(score, metric)) for score in self.by(**selector)])

    def mean(self, metric: str, **selector: Any) -> float:
        """One metric's mean over a slice. Zero for an empty slice, never `None`.

        Zero rather than an absent value because this is read straight into a comparison
        table: an engine that scored nothing in Arabic must sort below one that scored badly,
        and a blank cell sorts wherever the reader's eye puts it.
        """
        selected = self.by(**selector)
        if not selected:
            return 0.0
        return sum(float(getattr(score, metric)) for score in selected) / len(selected)

    def grounded(self, metric: str, **selector: Any) -> float | None:
        """One grounding measure's mean over a slice, or `None` where none was scored.

        `None` rather than `mean`'s zero, and the difference is the whole reason the two are
        separate methods: an accuracy metric with no cases is an engine that scored nothing
        and belongs at the bottom of a table, while a grounding metric with no cases is a run
        that did not verify geometry — reporting that as 0.0 would publish "every rectangle is
        wrong" about an engine nobody checked.
        """
        scored = [score.grounding for score in self.by(**selector) if score.grounding is not None]
        if not scored:
            return None
        return sum(float(getattr(entry, metric)) for entry in scored) / len(scored)

    def clears_handwriting(self, floor: float) -> bool:
        """Whether this engine may be trusted with §7.6's handwritten-note type.

        What an operator reads before setting `INGESTION_OCR_HANDWRITING_ACCEPTED`. Scored per
        language and taking the **worse** of the two, because §22.1 makes them equal and an
        engine that reads English handwriting and not Arabic handwriting has not cleared a bar
        Eulen sells in both.
        """
        return (
            min(
                self.mean("text_fidelity", language="ar", modality=Modality.HANDWRITTEN),
                self.mean("text_fidelity", language="en", modality=Modality.HANDWRITTEN),
            )
            >= floor
        )


@dataclass(frozen=True, slots=True)
class RunReport:
    """The whole bake-off, as it is published (§10.3.4).

    Reproducible by construction: the set's fingerprint, every engine's identifier, and every
    per-case number. §10.3.4 asks for the winner recorded *with its numbers*, and a report that
    carried only a verdict would be a decision nobody could recompute.
    """

    case_set: str
    fingerprint: str
    started_at: datetime
    engines: tuple[EngineReport, ...]
    handwriting_floor: float
    reference: str | None = None
    """The engine the geometry was verified with, or `None` where none was.

    Recorded because it is a confound: the absolute grounding figures carry the verifier's own
    error, and two runs verified by different engines are not comparable. Its own geometry is
    never scored — an engine confirming its own rectangles measures its consistency, not their
    correctness — so its grounding block is absent rather than flattering.
    """

    grounding_limit: int = DEFAULT_GROUNDING_LIMIT
    """How many rectangles per page were read back. Part of the measurement, not a setting."""

    def as_json(self) -> dict[str, Any]:
        return {
            "case_set": self.case_set,
            "fingerprint": self.fingerprint,
            "started_at": self.started_at.isoformat(),
            "activity": ACTIVITY,
            "handwriting_floor": self.handwriting_floor,
            "grounding_reference": self.reference,
            "grounding_limit": self.grounding_limit,
            "engines": [
                {
                    **{key: value for key, value in asdict(report).items() if key != "scores"},
                    "failures": report.failures,
                    "seconds_per_page": round(report.seconds_per_page, 3),
                    "cost_per_page_usd": round(report.cost_per_page_usd, 6),
                    "clears_handwriting": report.clears_handwriting(self.handwriting_floor),
                    "grounding": (
                        {
                            metric: (
                                None
                                if (value := report.grounded(metric)) is None
                                else round(value, 4)
                            )
                            for metric in ("valid", "localisation", "well_grounded", "coverage")
                        }
                        if report.grounded("valid") is not None
                        else None
                    ),
                    "summary": {
                        language: {
                            modality.value: {
                                metric: round(
                                    report.mean(metric, language=language, modality=modality), 4
                                )
                                for metric in METRICS
                            }
                            for modality in Modality
                        }
                        for language in ("ar", "en")
                    },
                    "counts": {
                        language: {
                            modality.value: len(report.by(language=language, modality=modality))
                            for modality in Modality
                        }
                        for language in ("ar", "en")
                    },
                    "intervals": {
                        language: {
                            modality.value: {
                                metric: report.interval(
                                    metric, language=language, modality=modality
                                )
                                for metric in METRICS
                            }
                            for modality in Modality
                        }
                        for language in ("ar", "en")
                    },
                    "by_capture": {
                        capture.value: {
                            "n": len(report.by(capture=capture)),
                            "text_fidelity": {
                                language: {
                                    "mean": round(
                                        report.mean(
                                            "text_fidelity", language=language, capture=capture
                                        ),
                                        4,
                                    ),
                                    "n": len(report.by(language=language, capture=capture)),
                                    "interval": report.interval(
                                        "text_fidelity", language=language, capture=capture
                                    ),
                                }
                                for language in ("ar", "en")
                            },
                            # Capture crossed with modality, because capture alone is confounded
                            # by it: the born-digital cases here are typeset and table pages
                            # while the scans include handwriting, so a capture-only mean would
                            # compare a reproduction task against a recognition task and read
                            # the difference as a capture effect. This is the apples-to-apples
                            # cell — Arabic typeset exists under both captures.
                            "by_modality": {
                                modality.value: {
                                    language: {
                                        "mean": round(
                                            report.mean(
                                                "text_fidelity",
                                                language=language,
                                                modality=modality,
                                                capture=capture,
                                            ),
                                            4,
                                        ),
                                        "n": len(
                                            report.by(
                                                language=language,
                                                modality=modality,
                                                capture=capture,
                                            )
                                        ),
                                        "interval": report.interval(
                                            "text_fidelity",
                                            language=language,
                                            modality=modality,
                                            capture=capture,
                                        ),
                                    }
                                    for language in ("ar", "en")
                                    if report.by(
                                        language=language, modality=modality, capture=capture
                                    )
                                }
                                for modality in Modality
                                if report.by(modality=modality, capture=capture)
                            },
                        }
                        for capture in Capture
                        if report.by(capture=capture)
                    },
                    "scores": [_score_payload(score) for score in report.scores],
                }
                for report in self.engines
            ],
        }

    def write(self, destination: Path) -> None:
        destination.write_text(
            json.dumps(self.as_json(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


DEFAULT_HANDWRITING_FLOOR: Final = 0.75
"""The text-fidelity mean a handwriting case set must reach for an engine to clear §7.6's bar.

Not a number §10.3.4 supplies, and stated as a default rather than as a decision: what the
architecture fixes is that the bar *must include handwriting*, and where the bar sits is a
judgement to be made against a real set. Three-quarters of characters correct is roughly the
point at which a chunk stays quotable under §10.12 — beneath it, a verified citation becomes a
verified transcription error.
"""


def _needs_transcription(case: Case) -> bool:
    """Whether this case's truth cannot be derived from its own text layer (§32.88)."""
    return not case.truth and case.language.strip().casefold().split("-")[0] == ARABIC_SUBTAG


def ground_truth(case: Case) -> str:
    """The case's expected text — transcribed where one was supplied, derived where not.

    Derived with `pdfplumber`'s char-level output, which §33.1 item 1 names as the measurement
    harness: a born-digital page's own text layer is exact, so transcribing it by hand would
    add work and error to a truth the file already contains. Not for Arabic, whose layer
    `pdfplumber` reads back in visual order: that case is refused, because a wrong truth scores
    a correct engine as wrong and a reversed one as right.
    """
    if case.truth:
        return case.truth
    if _needs_transcription(case):
        raise ValueError(
            f"{case.identifier} is Arabic and carries no transcription; a pdfplumber "
            "derivation would score it in visual order (§32.88)."
        )

    import pdfplumber

    with pdfplumber.open(case.source) as pdf:
        page = pdf.pages[case.page - 1]
        try:
            return page.extract_text() or ""
        finally:
            page.flush_cache()


def _images(case: Case) -> Any:
    if case.source.suffix.casefold() == ".pdf":
        return render_pages(case.source.read_bytes(), pages=(case.page,))
    return (single_image(case.source.read_bytes()),)


def _grounded_blocks(
    document: ParsedDocument, width: float, height: float
) -> tuple[GroundedBlock, ...]:
    """The parse, in the space the grounding measures read.

    `ParsedBlock.bbox` is a fraction of the visible page (§10.4); a rectangle is verified by
    cropping the page image, which is pixels. The multiplication is here rather than inside
    the measures so that `GroundedBlock` keeps one meaning — an engine's own coordinates, as
    the engine reported them — whatever produced it.
    """
    blocks: list[GroundedBlock] = []
    for block in document.all_blocks:
        rect = block.bbox
        if rect is None:
            blocks.append(GroundedBlock(text=block.text))
            continue
        x0 = rect.left * width
        y0 = rect.top * height
        blocks.append(
            GroundedBlock(
                text=block.text,
                bbox=(x0, y0, x0 + rect.width * width, y0 + rect.height * height),
            )
        )
    return tuple(blocks)


def score_case(
    engine: OcrEngine,
    case: Case,
    *,
    reference: OcrEngine | None = None,
    grounding_limit: int = DEFAULT_GROUNDING_LIMIT,
) -> CaseScore:
    """Run one engine over one case and score every measure (§33.1 item 1).

    An engine that raises scores zero on every measure rather than being skipped — see
    `CaseScore.failed`.

    `reference` is the independent engine the geometry is verified with, and grounding is
    scored only when one is supplied. It is not scored for the reference engine itself: an
    engine confirming its own rectangles is measuring its own consistency, which is a
    different and much easier question than whether the rectangle is right.
    """
    truth = ground_truth(case)
    started = time.monotonic()
    grounding: GroundingScore | None = None
    images: tuple[PageImage, ...] = ()
    document = ParsedDocument()
    try:
        images = _images(case)
        document = engine.recognise(images, language=case.language)
        produced = document.text
        failed = False
    except (DocumentParseError, OSError, ValueError):
        logger.warning(
            "An engine failed a case; it scores zero rather than being skipped",
            exc_info=True,
            extra={"bakeoff_case": case.identifier, "bakeoff_engine": engine.name},
        )
        produced, failed = "", True
    seconds = time.monotonic() - started

    # A failed case has no rectangles to verify, and scoring it as zero grounding would count
    # one failure twice — once on every accuracy measure and again here.
    if reference is not None and reference.name != engine.name and not failed and images:
        page = images[0]
        grounding = score_grounding(
            _grounded_blocks(document, float(page.width), float(page.height)),
            case,
            page,
            reference,
            limit=grounding_limit,
        )

    return CaseScore(
        case=case.identifier,
        language=case.language,
        modality=case.modality,
        capture=case.capture,
        reading_order=0.0 if failed else reading_order(produced, truth),
        text_fidelity=0.0 if failed else text_fidelity(produced, truth),
        table_structure=(
            0.0
            if failed
            else table_structure(produced, case.truth_rows)
            if case.modality is Modality.TABLE
            else 0.0
        ),
        seconds=seconds,
        failed=failed,
        grounding=grounding,
    )


class Checkpoint:
    """Each scored case, kept as it is scored, so an interrupted run resumes rather than
    restarts (the project's resumable-work rule).

    One JSON line per case: the engine, the case-set fingerprint, the score, and what the case
    cost. A resumed run keeps every case scored successfully against the same set by the same
    engine, and scores only the failed and missing ones; a case that failed is scored again,
    because a failure is what the resume exists to fix. Written before the next case starts, so
    an interruption loses at most the case in flight, and a line cut off half-way is that case.
    """

    def __init__(self, path: Path, *, fingerprint: str) -> None:
        self._path = path
        self._fingerprint = fingerprint
        self._kept: dict[tuple[str, str], tuple[CaseScore, float]] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if entry["fingerprint"] != fingerprint or entry["score"]["failed"]:
                    continue
                score = _case_score(entry["score"])
                self._kept[(entry["engine"], score.case)] = (score, float(entry["cost_usd"]))

    def kept(self, engine: str, case: str) -> tuple[CaseScore, float] | None:
        """The successful score `engine` already has for `case`, and what it cost."""
        return self._kept.get((engine, case))

    def record(self, engine: str, score: CaseScore, cost_usd: float) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            # The line break comes first, so that a line cut off before this one stays its own.
            handle.write(
                "\n"
                + json.dumps(
                    {
                        "engine": engine,
                        "fingerprint": self._fingerprint,
                        "cost_usd": cost_usd,
                        "score": _score_payload(score),
                    },
                    ensure_ascii=False,
                )
            )


def _score_payload(score: CaseScore) -> dict[str, Any]:
    return {
        **asdict(score),
        "modality": score.modality.value,
        "capture": score.capture.value,
        "grounding": asdict(score.grounding) if score.grounding is not None else None,
    }


def _case_score(payload: dict[str, Any]) -> CaseScore:
    grounding = payload.get("grounding")
    return CaseScore(
        **{
            **payload,
            "modality": Modality(payload["modality"]),
            "capture": Capture(payload["capture"]),
            "grounding": GroundingScore(**grounding) if grounding is not None else None,
        }
    )


def score_engine(
    engine: OcrEngine,
    case_set: CaseSet,
    *,
    reference: OcrEngine | None = None,
    grounding_limit: int = DEFAULT_GROUNDING_LIMIT,
    checkpoint: Checkpoint | None = None,
) -> EngineReport:
    """Every case, for one engine.

    Cost is read **off the engine** rather than computed here, because only the engine knows
    whether it spent anything and only the provider knows what it charged. An engine that
    keeps no such attributes reports zero, which is the honest figure for one that runs
    locally.
    """
    scores: list[CaseScore] = []
    pages_read = 0
    kept_cost = 0.0
    for case in case_set.cases:
        kept = checkpoint.kept(engine.name, case.identifier) if checkpoint is not None else None
        if kept is not None:
            scores.append(kept[0])
            kept_cost += kept[1]
            continue
        before = float(getattr(engine, "cost_usd", 0.0))
        score = score_case(engine, case, reference=reference, grounding_limit=grounding_limit)
        scores.append(score)
        pages_read += 1
        if checkpoint is not None:
            checkpoint.record(engine.name, score, float(getattr(engine, "cost_usd", 0.0)) - before)
    return EngineReport(
        engine=engine.name,
        scores=tuple(scores),
        pages=len(scores),
        pages_read=pages_read,
        seconds=sum(score.seconds for score in scores),
        cost_usd=kept_cost + float(getattr(engine, "cost_usd", 0.0)),
    )


def run(
    engines: Sequence[OcrEngine],
    case_set: CaseSet,
    *,
    handwriting_floor: float = DEFAULT_HANDWRITING_FLOOR,
    reference: OcrEngine | None = None,
    grounding_limit: int = DEFAULT_GROUNDING_LIMIT,
    checkpoint: Path | None = None,
) -> RunReport:
    """The bake-off (§10.3.4, §33.1 item 1).

    Validates the set before spending anything on it, because a set that cannot produce an
    honest number is a run whose cost buys nothing — and because discovering it afterwards
    means discovering it in the report.

    **`reference` is what turns geometry from a claim into a measurement.** Without one the
    report carries the three accuracy measures and says so; with one it also carries, per
    engine, whether the rectangles point at their own text. An engine with excellent fidelity
    and unusable rectangles is not a usable engine — §10.4 makes `(document_id, page, bbox)`
    the addressing primitive — and a report that could not tell them apart is how such an
    engine gets adopted.
    """
    case_set.validate()
    kept = (
        Checkpoint(checkpoint, fingerprint=case_set.fingerprint())
        if checkpoint is not None
        else None
    )
    return RunReport(
        case_set=case_set.name,
        fingerprint=case_set.fingerprint(),
        started_at=datetime.now(UTC),
        engines=tuple(
            score_engine(
                engine,
                case_set,
                reference=reference,
                grounding_limit=grounding_limit,
                checkpoint=kept,
            )
            for engine in engines
        ),
        handwriting_floor=handwriting_floor,
        reference=reference.name if reference is not None else None,
        grounding_limit=grounding_limit,
    )


__all__ = [
    "ACTIVITY",
    "BOOTSTRAP_RESAMPLES",
    "BOOTSTRAP_SEED",
    "DEFAULT_GROUNDING_LIMIT",
    "DEFAULT_HANDWRITING_FLOOR",
    "METRICS",
    "Capture",
    "Case",
    "CaseScore",
    "CaseSet",
    "Checkpoint",
    "EngineReport",
    "Modality",
    "RunReport",
    "bootstrap_interval",
    "edit_distance",
    "ground_truth",
    "normalise",
    "reading_order",
    "run",
    "score_case",
    "score_engine",
    "table_structure",
    "text_fidelity",
]
