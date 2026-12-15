"""The acceptance corpus builder: every check here is a defect it actually shipped with.

**A corpus that is quietly wrong is worse than no corpus**, because the bake-off still
produces a table and the table still looks like evidence. Each of the shapes below misread at
least once while `eval/ocr/acceptance-v1` was being assembled — ground truth read as its own
JSON encoding, an Arabic source filling an English bucket, a table bucket returning zero cases
because the source had no tables in it — and none of them announced themselves. They surfaced
as scores.

So what is tested here is the reading, not the downloading: the parsing helpers that turn one
upstream row into a case are pure functions over the shapes the sources actually publish, and
they are the layer where a silent corruption becomes a visible assertion.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import types
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from eulen.knowledge.ingestion.bakeoff import Capture
from tools import ocr_corpus
from tools.ocr_corpus import (
    BUCKETS,
    MAXIMUM_TRUTH_CHARACTERS,
    MINIMUM_TRUTH_CHARACTERS,
    Bucket,
    _fill,
    _format_of,
    _json_text,
    _looks_like,
    _records,
    _rows_of,
    _truth_of,
    _usable,
    table_rows,
)

ARABIC = "وأسوق مثلا آخر وأخيرا لاختلاف الرأي الموهوم حين تختلف العبارات في لفظها"
ENGLISH = "The mitochondrion is the organelle where respiration occurs in the cell."


# ------------------------------------------------------------- JSON-encoded truth ---


def test_a_json_encoded_truth_is_decoded_to_the_text_it_represents() -> None:
    r"""The defect that corrupted a whole bucket without emptying it.

    The English document source publishes its Markdown JSON-encoded — wrapped in quotes with
    `\n` as two literal characters. Read raw, every candidate loses the same marks for
    producing a real newline where the truth holds a backslash, which reads as agreement
    between engines and is measurement error.
    """
    assert _json_text(json.dumps("| a | b |\n| 1 | 2 |")) == "| a | b |\n| 1 | 2 |"


def test_a_plain_string_is_returned_unchanged() -> None:
    """Most sources publish text as text, and decoding it twice would strip real quotes."""
    assert _json_text(ARABIC) == ARABIC
    assert _json_text('"not valid json') == '"not valid json'


def test_a_missing_truth_reads_as_empty_rather_than_as_none() -> None:
    assert _json_text(None) == ""


# --------------------------------------------------------------- Markdown tables ---


def test_the_alignment_rule_is_not_a_row_of_cells() -> None:
    """`|---|---|` is styling. Counted as content it would give every engine a row of dashes
    to miss, and `bakeoff.table_structure` would report a recall it never measured."""
    rows = table_rows("| Ion | Charge |\n|---|:---:|\n| Na | +1 |")

    assert rows == (("Ion", "Charge"), ("Na", "+1"))


def test_emphasis_and_code_markers_are_not_part_of_a_cell() -> None:
    """What is scored is whether the content survived recognition, not whether an engine
    reproduced somebody's Markdown styling."""
    assert table_rows("| **Na** | `+1` |") == (("Na", "+1"),)


def test_text_with_no_table_yields_no_rows() -> None:
    """The failure that emptied a bucket in silence.

    A source picked for its tables turned out to publish none, so the bucket filled with zero
    cases and the run simply printed `table=0.000` — indistinguishable from an engine that
    could not read tables at all.
    """
    assert table_rows(ENGLISH) == ()


# ------------------------------------------------------------------ record tables ---


def test_records_put_the_header_row_first() -> None:
    """The header is what a reader sees at the top of the rendered table, so it is what an
    engine has to recover."""
    payload = {"Elements": [{"Symbol": "Na", "Charge": "+1"}, {"Symbol": "Cl", "Charge": "-1"}]}

    assert _records(payload) == (("Symbol", "Charge"), ("Na", "+1"), ("Cl", "-1"))


def test_records_parse_from_a_json_string_too() -> None:
    payload = {"T": [{"a": "1"}]}

    assert _records(json.dumps(payload)) == (("a",), ("1",))


@pytest.mark.parametrize("value", ["", "not json", [1, 2], None, {"T": "not a list"}])
def test_an_unparseable_record_payload_yields_no_rows(value: Any) -> None:
    """A row that cannot be read is dropped, never guessed at."""
    assert _records(value) == ()


def test_a_record_tables_truth_is_its_cell_text_not_its_json() -> None:
    """An engine looking at a rendered table returns the values a reader sees.

    Scoring it against braces and quotation marks would measure serialisation rather than
    recognition, and would do it identically to every candidate.
    """
    bucket = Bucket(
        name="t",
        dataset="d",
        language="ar",
        modality="table",
        truth_column="data",
        count=1,
        licence="l",
        note="n",
        rows_format="records",
    )
    row = {"data": {"T": [{"Symbol": "Na"}, {"Symbol": "Cl"}]}}

    assert _truth_of(row, bucket) == "Symbol Na Cl"
    assert _rows_of(row, bucket) == (("Symbol",), ("Na",), ("Cl",))
    assert "{" not in _truth_of(row, bucket)


# ------------------------------------------------------------------ script filter ---


def test_a_bucket_is_filled_by_script_not_by_the_sources_label() -> None:
    """A dataset's own labelling is not evidence about a row.

    An Arabic-slide source selected as an English bucket filled it five-twelfths full before
    this check existed. §22.1 makes the two languages equal, which is only meaningful if the
    per-language split is what it says it is — and a mislabelled row does not fail loudly, it
    moves a mean.
    """
    assert _looks_like(ARABIC, "ar")
    assert not _looks_like(ARABIC, "en")
    assert _looks_like(ENGLISH, "en")
    assert not _looks_like(ENGLISH, "ar")


def test_too_little_text_is_not_evidence_of_any_script() -> None:
    """A handful of characters can be a majority of anything."""
    assert not _looks_like("Na +1", "en")
    assert not _looks_like("نعم", "ar")


@pytest.mark.parametrize(
    ("text", "usable"),
    [
        ("x" * (MINIMUM_TRUTH_CHARACTERS - 1), False),
        ("x" * MINIMUM_TRUTH_CHARACTERS, True),
        ("x" * MAXIMUM_TRUTH_CHARACTERS, True),
        ("x" * (MAXIMUM_TRUTH_CHARACTERS + 1), False),
    ],
)
def test_truth_length_is_bounded_at_both_ends(text: str, usable: bool) -> None:
    """Too short scores noise; too long is a page no single render represents fairly."""
    assert _usable(text) is usable


# ---------------------------------------------------------------- source metadata ---


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"metadata": {"format": "TABLE"}}, "TABLE"),
        ({"metadata": json.dumps({"format": "TABLE"})}, "TABLE"),
        ({"metadata": "{not json"}, ""),
        ({"metadata": None}, ""),
        ({}, ""),
    ],
)
def test_a_declared_format_is_read_through_either_encoding(
    row: dict[str, Any], expected: str
) -> None:
    """One source declares its per-row format as a dict, another as a JSON string. The
    table/non-table split of a single dataset depends on reading both."""
    assert _format_of(row) == expected


# ---------------------------------------------------------------- the bucket table ---


def test_every_bucket_is_named_once() -> None:
    """Case identifiers are `<bucket>-<n>`, so a duplicate name would collide two sources into
    one bucket and make a report's per-modality split silently wrong."""
    names = [bucket.name for bucket in BUCKETS]

    assert len(names) == len(set(names))


def test_every_bucket_records_where_it_came_from_and_under_what_licence() -> None:
    """§28 keeps a licence register, and a corpus assembled from third-party sources is
    material it has to cover. Provenance nobody wrote down is provenance nobody can check."""
    for bucket in BUCKETS:
        assert bucket.dataset and bucket.licence and bucket.note
        assert bucket.count > 0


def test_both_languages_are_present_in_every_modality() -> None:
    """§22.1 makes English and MSA equal, and the report splits by language for exactly that
    reason. A modality present in only one language would leave a hole no mean reveals."""
    covered = {(bucket.language, bucket.modality) for bucket in BUCKETS}

    for modality in ("typeset", "table", "handwritten"):
        assert ("ar", modality) in covered
        assert ("en", modality) in covered


# ------------------------------------------------------------------------- the builder ---
#
# The download is faked and the *selection* is not. What decides whether this corpus can
# produce an honest number is which rows are admitted — the script check, the truth bounds,
# the table bucket that would otherwise score a vacuous 1.0 — and a transient gateway error
# must not take a bucket with it. All of that is Eulen's own logic sitting between
# `load_dataset` and `cases.json`, and none of it is exercised by a real download.


def _image() -> Any:
    from PIL import Image

    return Image.new("RGB", (24, 12), (255, 255, 255))


def _bucket(**overrides: Any) -> Bucket:
    fields: dict[str, Any] = {
        "name": "ar-test",
        "dataset": "example/arabic",
        "language": "ar",
        "modality": "typeset",
        "truth_column": "text",
        "count": 2,
        "licence": "CC-BY-4.0",
        "note": "a bucket built for this test",
    }
    fields.update(overrides)
    return Bucket(**fields)


@dataclass(frozen=True)
class _ImageFeature:
    """The shape of `datasets.Image`: a `decode` flag, and a decoder for one stored value.
    The rows here already hold the image, so decoding returns it."""

    decode: bool = True

    def decode_example(self, value: Any) -> Any:
        assert self.decode, "the builder must decode with a decoding-enabled copy of the feature"
        return value


class _Stream:
    """A streamed split as `load_dataset(..., streaming=True)` returns one: iterable, with
    features, and with decoding switched off by `.decode(False)`."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.features: dict[str, Any] = {"image": _ImageFeature()}

    def decode(self, enable: bool = True) -> _Stream:
        self.features = {"image": _ImageFeature(decode=enable)}
        return self

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self._rows)


def _loader(rows: list[dict[str, Any]]) -> Any:
    def load_dataset(dataset: str, split: str, streaming: bool) -> _Stream:
        assert streaming, "a shard runs to gigabytes; the corpus needs a few dozen rows"
        return _Stream(rows)

    return load_dataset


ARABIC = "الميتوكوندريا هي موقع الفسفرة التأكسدية في الخلايا حقيقية النواة وهي عضية مهمة"


def test_a_bucket_fills_from_the_rows_that_pass_every_check(tmp_path: Path) -> None:
    pages = tmp_path / "pages"
    pages.mkdir()
    cases: list[dict[str, Any]] = []
    rows = [
        {"text": ARABIC, "image": _image()},
        {"text": "too short", "image": _image()},
        {
            "text": "This English sentence is long enough to be usable but is not Arabic.",
            "image": _image(),
        },
        {"text": ARABIC, "image": None},
        {"text": ARABIC, "image": _image()},
    ]

    taken, failure = _fill(_bucket(), pages, cases, _loader(rows))

    assert failure == ""
    assert taken == 2
    assert [case["id"] for case in cases] == ["ar-test-000", "ar-test-001"]
    assert [case["source"] for case in cases] == ["pages/ar-test-000.png", "pages/ar-test-001.png"]
    assert sorted(path.name for path in pages.iterdir()) == [
        "ar-test-000.png",
        "ar-test-001.png",
    ]
    assert cases[0]["language"] == "ar"
    assert cases[0]["modality"] == "typeset"


def test_a_per_row_predicate_selects_one_bucket_out_of_a_shared_download(
    tmp_path: Path,
) -> None:
    """The English document set publishes its own `metadata.format`, so typeset and table are
    two filters over one download — which is what keeps them comparable."""
    pages = tmp_path / "pages"
    pages.mkdir()
    cases: list[dict[str, Any]] = []
    rows = [
        {"text": ARABIC, "image": _image(), "kind": "table"},
        {"text": ARABIC, "image": _image(), "kind": "typeset"},
    ]

    taken, _ = _fill(
        _bucket(keep=lambda row: row["kind"] == "typeset"), pages, cases, _loader(rows)
    )

    assert taken == 1


def test_a_table_row_with_no_recoverable_cells_is_skipped_and_leaves_no_page(
    tmp_path: Path,
) -> None:
    """A table case with no cells would score a vacuous 1.0 on the measure it exists for, and
    the image it would have left behind is an orphan nothing references."""
    pages = tmp_path / "pages"
    pages.mkdir()
    cases: list[dict[str, Any]] = []
    rows = [{"text": ARABIC, "image": _image()}]

    taken, _ = _fill(_bucket(modality="table"), pages, cases, _loader(rows))

    assert taken == 0
    assert cases == []
    assert list(pages.iterdir()) == []


def test_a_table_row_with_cells_carries_them_into_the_case(tmp_path: Path) -> None:
    pages = tmp_path / "pages"
    pages.mkdir()
    cases: list[dict[str, Any]] = []
    truth = "| العنصر | الرمز |\n| --- | --- |\n| هيدروجين | H |\n" + ARABIC
    rows = [{"text": truth, "image": _image()}]

    taken, _ = _fill(_bucket(modality="table"), pages, cases, _loader(rows))

    assert taken == 1
    assert cases[0]["truth_rows"][0] == ["العنصر", "الرمز"]


def test_a_failed_bucket_is_recorded_rather_than_taking_the_run_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other buckets are real work a transient gateway error must not discard, and a thin
    set has to be visible in the report rather than inferred from a small `n`.

    `CaseSet.validate` is the backstop: a failure that empties a bucket §7.6 or §22.1 makes
    mandatory refuses the whole bake-off rather than scoring what is left.
    """
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    attempts: list[int] = []

    def load_dataset(dataset: str, split: str, streaming: bool) -> list[dict[str, Any]]:
        attempts.append(1)
        raise TimeoutError("the gateway went away")

    pages = tmp_path / "pages"
    pages.mkdir()

    taken, failure = _fill(_bucket(), pages, [], load_dataset, attempts=3)

    assert taken == 0
    assert failure == "TimeoutError after 3 attempts"
    assert len(attempts) == 3, "it retries before giving up on a bucket"


def test_the_build_writes_a_case_set_beside_its_pages_with_its_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each source carries its own licence, so where a case came from travels with it."""
    rows = [{"text": ARABIC, "image": _image()}, {"text": ARABIC, "image": _image()}]
    module = types.ModuleType("datasets")
    module.load_dataset = _loader(rows)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "datasets", module)
    destination = tmp_path / "acceptance-test"

    document = ocr_corpus.build(destination, buckets=(_bucket(),))

    assert document["name"] == "acceptance-test"
    assert document["provenance"][0]["licence"] == "CC-BY-4.0"
    assert document["provenance"][0]["taken"] == 2
    assert "error" not in document["provenance"][0]
    written = json.loads((destination / "cases.json").read_text(encoding="utf-8"))
    assert len(written["cases"]) == 2
    assert (destination / "pages" / "ar-test-000.png").exists()


def test_a_bucket_that_could_not_be_filled_records_its_error_in_the_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    def load_dataset(dataset: str, split: str, streaming: bool) -> list[dict[str, Any]]:
        raise ConnectionError("no route to host")

    module = types.ModuleType("datasets")
    module.load_dataset = load_dataset  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "datasets", module)

    document = ocr_corpus.build(tmp_path / "thin", buckets=(_bucket(),))

    assert document["cases"] == []
    assert document["provenance"][0]["error"].startswith("ConnectionError")


def test_the_entry_point_reports_what_it_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [{"text": ARABIC, "image": _image()}]
    module = types.ModuleType("datasets")
    module.load_dataset = _loader(rows)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "datasets", module)
    destination = tmp_path / "acceptance-test"

    code = ocr_corpus.main(["--out", str(destination)])

    printed = capsys.readouterr().out
    written = json.loads((destination / "cases.json").read_text(encoding="utf-8"))
    assert code == ocr_corpus.EXIT_OK
    # The real bucket table, against a source that only satisfies the Arabic ones: every
    # bucket is reported with what it took, so a thin set is visible rather than inferred.
    assert f"{len(written['cases'])} cases written to" in printed
    assert "ar-digital" in printed
    assert "en-handwritten" in printed


def test_a_corpus_that_could_not_be_built_is_unrunnable_rather_than_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit two, not zero: a builder that failed and a builder that found nothing are
    different problems, and collapsing them would let a broken run look like a thin source."""

    def explode(destination: Path) -> dict[str, Any]:
        raise OSError("the destination is not writable")

    monkeypatch.setattr(ocr_corpus, "build", explode)

    code = ocr_corpus.main(["--out", str(tmp_path / "nowhere")])

    assert code == ocr_corpus.EXIT_UNRUNNABLE
    assert "could not be built" in capsys.readouterr().err


# ------------------------------------------------------------------------ capture ---


def test_every_bucket_declares_a_capture_the_harness_understands() -> None:
    """The report never averages across `Capture` (§10.3.2), so a bucket whose label the
    harness cannot parse would break the one split the corpus exists to make."""
    for bucket in BUCKETS:
        assert bucket.capture in {capture.value for capture in Capture}


def test_both_captures_are_present_among_the_buckets() -> None:
    """A corpus with no born-digital pages could not tell reproduction from recognition, and one
    with no scans could not describe the case Eulen actually accepts (§7.6)."""
    declared = {bucket.capture for bucket in BUCKETS}

    assert declared == {Capture.NATIVE_DIGITAL.value, Capture.SCAN.value}


def test_a_case_carries_its_capture_and_the_digest_of_its_pixels(tmp_path: Path) -> None:
    """The capture travels from the bucket; the digest ties a scored row to the exact bytes,
    one layer below the case-set fingerprint."""
    pages = tmp_path / "pages"
    pages.mkdir()
    cases: list[dict[str, Any]] = []
    rows = [{"text": ARABIC, "image": _image()}]

    taken, _ = _fill(_bucket(capture="native-digital"), pages, cases, _loader(rows))

    assert taken == 1
    assert cases[0]["capture"] == "native-digital"
    written = (pages / "ar-test-000.png").read_bytes()
    assert cases[0]["sha256"] == hashlib.sha256(written).hexdigest()


def test_a_case_with_no_declared_capture_is_a_scan(tmp_path: Path) -> None:
    """The default is the conservative one, matching `bakeoff.Case.capture`."""
    pages = tmp_path / "pages"
    pages.mkdir()
    cases: list[dict[str, Any]] = []

    _fill(_bucket(), pages, cases, _loader([{"text": ARABIC, "image": _image()}]))

    assert cases[0]["capture"] == "scan"


def test_the_build_records_where_its_sourcing_decision_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader of a case set must be able to find the reasoning without searching, and a
    future bucket change has to be measured against the document the set names."""
    module = types.ModuleType("datasets")
    module.load_dataset = _loader([{"text": ARABIC, "image": _image()}])  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "datasets", module)

    document = ocr_corpus.build(tmp_path / "acceptance-test", buckets=(_bucket(),))

    assert document["sourcing"] == ocr_corpus.SOURCING_FILE
    assert (Path(ocr_corpus.SOURCING_FILE)).name == "ARABIC_OCR_CORPUS_SOURCING.md"


def test_the_build_ends_its_process_even_with_library_threads_left(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A thread the download leaves running must not keep the process alive after the set is
    written: the CLI ends it, with the code `main` returned, and names what was left."""
    import threading

    release = threading.Event()
    left = threading.Thread(target=release.wait, name="library_worker", daemon=False)
    left.start()
    ended: list[int] = []

    def end(code: int) -> None:
        ended.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(os, "_exit", end)
    try:
        with pytest.raises(SystemExit):
            ocr_corpus.finish(0)
    finally:
        release.set()
        left.join()

    assert ended == [0]
    assert "library_worker" in capsys.readouterr().err
