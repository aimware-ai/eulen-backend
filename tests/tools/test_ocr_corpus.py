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

import json
from typing import Any

import pytest

from tools.ocr_corpus import (
    BUCKETS,
    MAXIMUM_TRUTH_CHARACTERS,
    MINIMUM_TRUTH_CHARACTERS,
    Bucket,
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
