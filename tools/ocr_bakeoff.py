"""The Arabic OCR/parsing acceptance gate's entry point (§10.3.4, §33.1 item 1, §18.9 Group D).

```
uv run python -m tools.ocr_bakeoff --set eval/ocr/<name> --out eval/ocr/<name>/report.json
```

**This is the highest-priority experiment in the whole program, and it is a command rather
than a decision.** §33.1's standing selection rule is explicit: run the experiment at
implementation time and adopt whichever option delivers the highest efficiency, confidence and
accuracy on its stated measure, with no further approval required. What this tool produces is
the measurement; what an operator does with it is set two configuration values —
`INGESTION_OCR_ENGINE` and `INGESTION_OCR_HANDWRITING_ACCEPTED` — which is exactly what
§10.3.4's engine-agnostic pipeline was built so that the outcome would cost.

**Geometry is verified, not assumed — but only when asked.** `--reference <engine>` crops each
rectangle out of the page and reads it back with an independent engine, which is the only way
to establish that a box points at its own text without hand-annotated ground truth. It is off
by default because it costs one recognition per rectangle; a report without it carries the
three accuracy measures and **says on its face that geometry was not verified**, so a run that
skipped it cannot be mistaken for an engine that scored zero. §10.4 makes
`(document_id, page, bbox)` the addressing primitive, and an engine with excellent fidelity
and unusable rectangles is not a usable engine — which is exactly how one nearly got adopted.

**It scores whichever engines this build implements.** `--engine` names them; omitted, it
scores every entry in `runtime.OCR_ENGINES`. Registering a new candidate is an adapter behind
`parsers.OcrEngine` plus a line in the ingestion dependency group, and it becomes scoreable
here without this file changing.

**The case set is data, not code.** `cases.json` beside the assets it names, so adding a real
scanned Jordanian page is a file and a line rather than a release — and so a score can be tied
to the set that produced it through the report's fingerprint.

**Its spend is §18.9 Group D, `activity = ocr_bakeoff`** (§32.72), and it is the one
activity that spends in *both* of §25.2's cost shapes. The adopted engine bills per **page**
and is filed as vendor spend against `azure_document_intelligence`; `paddleocr-vl` runs on
`INFERENCE_BASE_URL` and is filed as token spend from its own reported usage; the three local
engines spend CPU on hardware the image already pays for and are filed as nothing, which is a
measured zero rather than an unrecorded one. Until this shipped the whole line reached only
`report.json`, so §18.9's register — where Group C calls book-library OCR its largest single
item — reported it as zero.

**Three exit codes, deliberately distinct**, following `tools/retrieval_eval.py`: zero is a
completed run, one is a run where no engine cleared §7.6's handwriting bar, and two is a run
that could not happen — a missing set, an unimplemented engine, an absent dependency.
Collapsing the last two would let a broken harness look exactly like a failed engine.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Final

import httpx2

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from eulen.knowledge.ingestion.bakeoff import (
    DEFAULT_GROUNDING_LIMIT,
    DEFAULT_HANDWRITING_FLOOR,
    Capture,
    Case,
    CaseSet,
    Modality,
    RunReport,
    run,
)
from eulen.knowledge.ingestion.parsers import OcrEngine
from eulen.knowledge.ingestion.runtime import BILLED_OCR_ENGINES, OCR_ENGINES, build_ocr_engine
from tools.spend import Usage, recorder

CASES_FILE: Final = "cases.json"

EXIT_OK: Final = 0
EXIT_BAR_NOT_CLEARED: Final = 1
EXIT_UNRUNNABLE: Final = 2


def load_cases(directory: Path) -> CaseSet:
    """Read `cases.json` and resolve every asset path against its own directory.

    Relative paths, so a case set is movable and a report's fingerprint does not change
    because somebody checked the assets out somewhere else.
    """
    document = json.loads((directory / CASES_FILE).read_text(encoding="utf-8"))
    return CaseSet(
        name=str(document.get("name") or directory.name),
        cases=tuple(
            Case(
                identifier=str(entry["id"]),
                language=str(entry["language"]),
                modality=Modality(entry["modality"]),
                source=directory / str(entry["source"]),
                page=int(entry.get("page", 1)),
                truth=str(entry.get("truth") or ""),
                truth_rows=tuple(
                    tuple(str(cell) for cell in row) for row in entry.get("truth_rows") or ()
                ),
                capture=Capture(str(entry.get("capture") or Capture.SCAN.value)),
            )
            for entry in document["cases"]
        ),
    )


def build_engines(names: list[str]) -> list[OcrEngine]:
    """One engine per requested name, refusing an unavailable one rather than scoring zero.

    **An engine whose dependency is absent is unrunnable, not bad**, and the distinction is the
    whole reason `EXIT_UNRUNNABLE` exists: scoring it zero would publish a number saying an
    engine failed when what happened is that nobody installed it.
    """
    # `ingestion_ocr_handwriting_accepted` is forced false rather than inherited, and that is
    # not tidiness: `runtime.py` refuses the flag for an engine no run has cleared, so a
    # deployment configured with the adopted engine could not score the others at all. The
    # value would also be circular here — this run is what decides it.
    settings = load_settings(Environment.LOCAL).model_copy(
        update={"ingestion_ocr_handwriting_accepted": False}
    )
    engines: list[OcrEngine] = []
    for name in names:
        engine = build_ocr_engine(settings.model_copy(update={"ingestion_ocr_engine": name}))
        if engine is None:
            raise ValueError(f"{name!r} resolved to no engine.")
        if not engine.available():
            raise ValueError(
                f"{name!r} is not installed here. Install the `ingest` dependency group, or "
                "score it on a machine that has it."
            )
        engines.append(engine)
    return engines


def report_lines(report: RunReport) -> list[str]:
    """The comparison table, for a reader rather than for a file.

    Per engine, per language, per modality — never aggregated across languages, because §22.1
    makes them equal and one mean over both is the number that lets a strong English engine
    hide an Arabic failure.
    """
    lines = [
        f"case set: {report.case_set}  fingerprint: {report.fingerprint[:12]}",
        f"handwriting floor: {report.handwriting_floor}",
        (
            f"grounding reference: {report.reference} (limit {report.grounding_limit})"
            if report.reference
            else "grounding reference: none — geometry not verified in this run"
        ),
        "",
    ]
    for engine in report.engines:
        cost = (
            f", ${engine.cost_usd:.4f} (${engine.cost_per_page_usd:.5f}/page)"
            if engine.cost_usd
            else ", no marginal cost"
        )
        lines.append(
            f"{engine.engine}  ({engine.pages} pages, {engine.seconds:.1f}s "
            f"= {engine.seconds_per_page:.2f}s/page, {engine.failures} failed{cost})"
        )
        for language in ("ar", "en"):
            for modality in Modality:
                selected = engine.by(language=language, modality=modality)
                if not selected:
                    continue
                order = engine.mean("reading_order", language=language, modality=modality)
                fidelity = engine.mean("text_fidelity", language=language, modality=modality)
                table = engine.mean("table_structure", language=language, modality=modality)
                lines.append(
                    f"  {language} {modality.value:<12} order={order:.3f} "
                    f"fidelity={fidelity:.3f} table={table:.3f} (n={len(selected)})"
                )
        for capture in Capture:
            for modality in Modality:
                for language in ("ar", "en"):
                    selected = engine.by(language=language, modality=modality, capture=capture)
                    if not selected:
                        continue
                    low, high = engine.interval(
                        "text_fidelity", language=language, modality=modality, capture=capture
                    ) or (0.0, 0.0)
                    mean = engine.mean(
                        "text_fidelity", language=language, modality=modality, capture=capture
                    )
                    lines.append(
                        f"  {language} {capture.value:<14} {modality.value:<12} "
                        f"fidelity={mean:.3f} [{low:.3f}, {high:.3f}] (n={len(selected)})"
                    )
        valid = engine.grounded("valid")
        if valid is None:
            lines.append(
                "  grounding: not scored"
                + (
                    " (this run's reference engine — an engine cannot verify its own boxes)"
                    if engine.engine == report.reference
                    else " (pass --reference to verify geometry)"
                )
            )
        else:
            lines.append(
                f"  grounding: valid={valid:.3f} "
                f"localisation={engine.grounded('localisation') or 0.0:.3f} "
                f"well_grounded={engine.grounded('well_grounded') or 0.0:.3f} "
                f"coverage={engine.grounded('coverage') or 0.0:.3f}"
            )
        cleared = engine.clears_handwriting(report.handwriting_floor)
        lines.append(f"  handwriting bar: {'cleared' if cleared else 'NOT cleared'}")
        lines.append("")
    return lines


async def _record_spend(report: RunReport) -> dict[str, object]:
    """File every engine's spend against `activity = ocr_bakeoff` (§32.72, §18.9 Group D).

    **Both cost shapes, from one run, which is the clearest demonstration that §25.2 can now
    hold both.** A page read by the hosted OCR service is a vendor unit priced from the
    price catalog's Azure Document Intelligence entry; a page read by `paddleocr-vl` is a
    model call priced from the catalog like every other token row; a page read by
    a local engine is neither, and recording a zero-unit row for it would inflate the call
    count with calls nobody was billed for.

    Engines are filed by name through `BILLED_OCR_ENGINES`, not by guessing from a non-zero
    `cost_usd`: an engine on a free tier legitimately reports zero and still consumed billable
    pages against a quota, and the distinction between "free at this tier" and "cost nothing"
    is the one this mechanism exists to keep.
    """
    settings = load_settings(Environment.LOCAL)
    async with httpx2.AsyncClient() as http:
        spend = recorder(settings, http, Activity.OCR_BAKEOFF)
        for engine in report.engines:
            vendor = BILLED_OCR_ENGINES.get(engine.engine)
            if vendor is not None:
                await spend.record_vendor(vendor, engine.pages)
                continue
            usage = Usage(input_tokens=engine.input_tokens, output_tokens=engine.output_tokens)
            if not usage.empty:
                await spend.record(usage)
        return spend.report()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--set", dest="case_set", required=True, type=Path)
    parser.add_argument("--engine", action="append", default=[], choices=sorted(OCR_ENGINES))
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--handwriting-floor", type=float, default=DEFAULT_HANDWRITING_FLOOR)
    parser.add_argument(
        "--reference",
        choices=sorted(OCR_ENGINES),
        default=None,
        help=(
            "verify geometry by cropping each rectangle out of the page and reading it back "
            "with this engine; omitted, the run scores accuracy only and says so"
        ),
    )
    parser.add_argument("--grounding-limit", type=int, default=DEFAULT_GROUNDING_LIMIT)
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=None,
        help=(
            "a JSON-lines file each scored case is appended to; a rerun pointed at it keeps every "
            "case scored successfully on the same set and scores only the failed and missing ones"
        ),
    )
    arguments = parser.parse_args(argv)

    try:
        case_set = load_cases(arguments.case_set)
        engines = build_engines(arguments.engine or sorted(OCR_ENGINES))
        reference = build_engines([arguments.reference])[0] if arguments.reference else None
        report = run(
            engines,
            case_set,
            handwriting_floor=arguments.handwriting_floor,
            reference=reference,
            grounding_limit=arguments.grounding_limit,
            checkpoint=arguments.checkpoint,
        )
    except (OSError, KeyError, ValueError) as error:
        sys.stderr.write(f"The bake-off could not run: {error}\n")
        return EXIT_UNRUNNABLE

    spend = asyncio.run(_record_spend(report))
    sys.stdout.write("\n".join(report_lines(report)) + "\n")
    sys.stdout.write(f"spend: {json.dumps(spend, ensure_ascii=False)}\n")
    if arguments.out is not None:
        report.write(arguments.out)
        sys.stdout.write(f"report written to {arguments.out}\n")

    cleared = any(engine.clears_handwriting(report.handwriting_floor) for engine in report.engines)
    return EXIT_OK if cleared else EXIT_BAR_NOT_CLEARED


if __name__ == "__main__":
    sys.exit(main())
