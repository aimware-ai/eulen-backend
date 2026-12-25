"""The acceptance gate's command line (§10.3.4, §33.1 item 1).

**The three exit codes are the point of this module.** §33.1's standing selection rule says to
run the experiment and adopt the winner with no further approval; what that needs from a
command is that "no engine cleared the bar" and "the harness could not run" are never the same
answer. Collapsing them would let a missing dependency read as a failed engine, and an operator
would set `INGESTION_OCR_ENGINE` from a number that measured nothing.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from eulen.accounts.pricing.vendors import Vendor
from eulen.knowledge.ingestion.bakeoff import Capture, EngineReport, Modality, RunReport
from eulen.knowledge.ingestion.ocr import RAPIDOCR_ENGINE
from eulen.knowledge.ingestion.runtime import BILLED_OCR_ENGINES
from tests.eulen.knowledge.ingestion.conftest import png
from tools import ocr_bakeoff

TRUTH = "the mitochondrion is the site of oxidative phosphorylation"


@pytest.fixture
def case_set(tmp_path: Path) -> Path:
    """A minimal set that satisfies all three of `CaseSet.validate`'s refusals."""
    directory = tmp_path / "acceptance"
    directory.mkdir()
    (directory / "page.png").write_bytes(png(width=300, height=120))
    (directory / ocr_bakeoff.CASES_FILE).write_text(
        json.dumps(
            {
                "name": "acceptance-test",
                "cases": [
                    {
                        "id": "ar-hand",
                        "language": "ar",
                        "modality": Modality.HANDWRITTEN.value,
                        "source": "page.png",
                        "truth": "الميتوكوندريا هي موقع الفسفرة التأكسدية",
                    },
                    {
                        "id": "en-hand",
                        "language": "en",
                        "modality": Modality.HANDWRITTEN.value,
                        "source": "page.png",
                        "truth": TRUTH,
                    },
                    {
                        "id": "en-type",
                        "language": "en",
                        "modality": Modality.TYPESET.value,
                        "source": "page.png",
                        "truth": TRUTH,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    return directory


def test_a_case_set_loads_with_paths_relative_to_its_own_directory(case_set: Path) -> None:
    """A set is movable, and a report's fingerprint does not change because somebody checked
    the assets out somewhere else."""
    loaded = ocr_bakeoff.load_cases(case_set)

    assert loaded.name == "acceptance-test"
    assert len(loaded.cases) == 3
    assert loaded.cases[0].source.parent == case_set
    assert loaded.cases[0].source.exists()


def test_a_case_loads_its_capture_and_a_silent_one_is_a_scan(tmp_path: Path) -> None:
    """`capture` travels from `cases.json`, and a set old enough not to carry it defaults to the
    conservative label — a scan scored as born-digital would hide a capture artefact inside the
    easier number."""
    directory = tmp_path / "capture"
    directory.mkdir()
    (directory / "page.png").write_bytes(png())
    (directory / ocr_bakeoff.CASES_FILE).write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "id": "ar-1",
                        "language": "ar",
                        "modality": Modality.HANDWRITTEN.value,
                        "source": "page.png",
                        "truth": TRUTH,
                        "capture": Capture.NATIVE_DIGITAL.value,
                    },
                    {
                        "id": "en-1",
                        "language": "en",
                        "modality": Modality.TYPESET.value,
                        "source": "page.png",
                        "truth": TRUTH,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    loaded = ocr_bakeoff.load_cases(directory)

    assert loaded.cases[0].capture is Capture.NATIVE_DIGITAL
    assert loaded.cases[1].capture is Capture.SCAN


def test_a_missing_set_is_unrunnable_rather_than_a_failed_engine(tmp_path: Path) -> None:
    """A broken harness and a bad engine are different problems with different fixes."""
    assert (
        ocr_bakeoff.main(["--set", str(tmp_path / "nothing-here")]) == ocr_bakeoff.EXIT_UNRUNNABLE
    )


def test_a_set_that_cannot_produce_an_honest_number_is_unrunnable(tmp_path: Path) -> None:
    """`CaseSet.validate` runs before anything is spent, because discovering it afterwards
    means discovering it in the report."""
    directory = tmp_path / "typeset-only"
    directory.mkdir()
    (directory / "page.png").write_bytes(png())
    (directory / ocr_bakeoff.CASES_FILE).write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "id": "en-type",
                        "language": "en",
                        "modality": Modality.TYPESET.value,
                        "source": "page.png",
                        "truth": TRUTH,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    assert ocr_bakeoff.main(["--set", str(directory)]) == ocr_bakeoff.EXIT_UNRUNNABLE


def test_an_unimplemented_engine_is_refused_by_the_parser(case_set: Path) -> None:
    """`--engine` is constrained to what this build implements, so a typo is caught before a
    run rather than reported as a failing engine.

    `qari-ocr` is one of the candidates §10.3.4 ranks and this build does not implement —
    the shape of name somebody would plausibly type — which is what makes it the right
    stand-in here. Anything already registered would test the opposite property.
    """
    with pytest.raises(SystemExit):
        ocr_bakeoff.main(["--set", str(case_set), "--engine", "qari-ocr"])


def test_a_run_that_clears_nothing_exits_one(case_set: Path, tmp_path: Path) -> None:
    """A blank page is not handwriting, so no engine clears §7.6's bar — which is a real
    result rather than a broken harness."""
    destination = tmp_path / "report.json"

    code = ocr_bakeoff.main(
        ["--set", str(case_set), "--engine", RAPIDOCR_ENGINE, "--out", str(destination)]
    )

    assert code == ocr_bakeoff.EXIT_BAR_NOT_CLEARED
    assert destination.exists()

    report = json.loads(destination.read_text(encoding="utf-8"))
    assert report["engines"][0]["engine"] == RAPIDOCR_ENGINE
    assert report["engines"][0]["clears_handwriting"] is False
    assert report["fingerprint"]


def test_the_printed_table_never_aggregates_across_languages(
    case_set: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """§22.1 makes the two languages equal, and one mean over both is the number that lets a
    strong English engine hide an Arabic failure."""
    ocr_bakeoff.main(["--set", str(case_set), "--engine", RAPIDOCR_ENGINE])

    printed = capsys.readouterr().out

    assert "ar handwritten" in printed
    assert "en handwritten" in printed
    assert "handwriting bar" in printed


def test_a_run_that_did_not_verify_geometry_says_so_on_its_face(
    case_set: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unverified run must not be mistakable for an engine that scored zero.

    §10.4 makes `(document_id, page, bbox)` the addressing primitive, and the engine that led
    the first round's accuracy table returned no rectangles at all — so a report that was
    silent about geometry is exactly how such an engine gets adopted. Without `--reference`
    the run records `null` rather than `0.0` and prints the reason.
    """
    destination = tmp_path / "report.json"

    ocr_bakeoff.main(
        ["--set", str(case_set), "--engine", RAPIDOCR_ENGINE, "--out", str(destination)]
    )

    printed = capsys.readouterr().out
    assert "geometry not verified" in printed
    assert "grounding: not scored" in printed

    report = json.loads(destination.read_text(encoding="utf-8"))
    assert report["grounding_reference"] is None
    assert report["engines"][0]["grounding"] is None
    assert all(score["grounding"] is None for score in report["engines"][0]["scores"])


def test_the_report_records_the_run_rather_than_a_verdict(case_set: Path, tmp_path: Path) -> None:
    """§10.3.4 requires the winner recorded *with its numbers*.

    Per case, per language, per modality — so an operator setting `INGESTION_OCR_ENGINE` is
    acting on a measurement somebody else can recompute.
    """
    destination = tmp_path / "report.json"
    ocr_bakeoff.main(
        ["--set", str(case_set), "--engine", RAPIDOCR_ENGINE, "--out", str(destination)]
    )

    report = json.loads(destination.read_text(encoding="utf-8"))
    engine = report["engines"][0]

    assert report["activity"] == "ocr_bakeoff"
    assert len(engine["scores"]) == 3
    assert {"reading_order", "text_fidelity", "table_structure"} <= set(
        engine["summary"]["ar"][Modality.HANDWRITTEN.value]
    )


async def test_a_resumed_run_files_only_the_pages_it_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run that read the kept pages has already filed them, so filing the whole report again
    would double what the register says the bake-off cost."""
    filed: list[tuple[Vendor, int]] = []

    class Spend:
        async def record_vendor(self, vendor: Vendor, units: int) -> None:
            filed.append((vendor, units))

        def report(self) -> dict[str, object]:
            return {}

    monkeypatch.setattr(ocr_bakeoff, "recorder", lambda *_: Spend())
    hosted, vendor = next(iter(BILLED_OCR_ENGINES.items()))

    await ocr_bakeoff._record_spend(
        RunReport(
            case_set="acceptance-test",
            fingerprint="fingerprint",
            started_at=datetime.now(UTC),
            engines=(
                EngineReport(engine=hosted, pages=40, pages_read=3),
                EngineReport(engine=RAPIDOCR_ENGINE, pages=40, pages_read=40),
            ),
            handwriting_floor=0.5,
        )
    )

    assert filed == [(vendor, 3)]
