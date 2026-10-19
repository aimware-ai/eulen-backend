"""The pure decisions of the upload flow: when to look again, what a failure is called, what a
document's language is, whether a PDF is a paper, and how a chunked file is read back.

Each of these was a defect in the first build or is the rule a defect was closed by, and each is
a function of its arguments with no database in it, so they are checked here and the flow that
uses them is checked against Postgres in `chat/test_ingestion.py` and
`workspace/test_library_ingestion.py`.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from eulen.chat.attachment_context import reassemble
from eulen.knowledge.ingestion.grobid import has_reference_section
from eulen.knowledge.ingestion.hardening import SanitisationError
from eulen.knowledge.ingestion.pipeline import RouteUnavailableError
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.sniff import UnrecognisedUploadError
from eulen.knowledge.ingestion.upload import (
    UPLOAD_GRACE_SECONDS,
    UPLOAD_WAIT_CEILING_SECONDS,
    UPLOAD_WAIT_SCHEDULE,
    IngestErrorReason,
    failure_reason,
    upload_wait_delay,
)
from eulen.knowledge.text import dominant_language

# ------------------------------------------------------------------ the upload grace ---


def test_the_first_looks_follow_the_published_schedule() -> None:
    assert [upload_wait_delay(index) for index in range(len(UPLOAD_WAIT_SCHEDULE))] == list(
        UPLOAD_WAIT_SCHEDULE
    )


def test_after_the_schedule_the_wait_settles_at_the_ceiling() -> None:
    assert upload_wait_delay(len(UPLOAD_WAIT_SCHEDULE)) == UPLOAD_WAIT_CEILING_SECONDS


def test_the_grace_period_ends_and_the_total_wait_never_exceeds_it() -> None:
    """A slow link gets half an hour, not thirty seconds — and not forever."""
    total = 0.0
    waited = 0
    while (step := upload_wait_delay(waited)) is not None:
        total += step
        waited += 1
        assert waited < 1_000, "the schedule never ended"

    assert total <= UPLOAD_GRACE_SECONDS
    assert total > UPLOAD_GRACE_SECONDS - UPLOAD_WAIT_CEILING_SECONDS


# ------------------------------------------------------------------ failure vocabulary ---


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (UnrecognisedUploadError("application/pdf", "x"), IngestErrorReason.TYPE_REJECTED),
        (SanitisationError("x"), IngestErrorReason.NOT_SANITISABLE),
        (RouteUnavailableError(IngestionRoute.IMAGE), IngestErrorReason.ROUTE_UNAVAILABLE),
        (ValueError("anything else a parser raises"), IngestErrorReason.PARSE_FAILED),
    ],
)
def test_a_failure_is_named_in_the_products_vocabulary(error: Exception, reason: str) -> None:
    assert failure_reason(error) == reason


# ----------------------------------------------------------------- the document's language ---


def test_english_text_is_english_whoever_uploaded_it() -> None:
    assert dominant_language("The mitochondrion is the site of oxidative phosphorylation.") == "en"


def test_arabic_text_is_arabic() -> None:
    assert (
        dominant_language("الميتوكوندريا هي موقع الفسفرة التأكسدية في الخلايا حقيقية النواة")
        == "ar"
    )


def test_a_page_too_short_to_judge_is_undetermined_rather_than_guessed() -> None:
    assert dominant_language("Fig. 3") is None
    assert dominant_language("") is None
    assert dominant_language("1234567890 !!! ??? 2026-10-11 ... 99.5%") is None


def test_digits_and_punctuation_do_not_decide_the_language() -> None:
    assert dominant_language("2026 " * 40 + "the cell cycle has four phases in all") == "en"


def test_a_bilingual_page_is_judged_by_where_most_of_its_letters_are() -> None:
    arabic = "الخلية هي الوحدة الأساسية للحياة في جميع الكائنات"
    assert dominant_language(f"{arabic} {arabic} cell") == "ar"
    assert (
        dominant_language(
            f"{arabic} "
            + "The cell is the basic unit of life in all organisms and the unit of heredity"
        )
        == "en"
    )


# ------------------------------------------------------------------ is this a paper? ---


@dataclass(frozen=True)
class _Chunk:
    text: str


@pytest.mark.parametrize(
    "heading",
    [
        "References",
        "REFERENCES",
        "7. References",
        "Bibliography",
        "Works Cited",
        "المراجع",
        "قائمة المراجع",
        "المصادر والمراجع",
    ],
)
def test_a_reference_heading_on_a_line_of_its_own_marks_a_paper(heading: str) -> None:
    assert has_reference_section(
        [_Chunk("Intro text."), _Chunk(f"Conclusion.\n\n{heading}\n\n[1] A.")]
    )


@pytest.mark.parametrize(
    "text",
    [
        "Lecture 4: cell respiration",
        "See the references in chapter two for more detail.",
        "The bibliography of this course is on the portal.",
        "",
    ],
)
def test_a_sentence_that_mentions_references_does_not(text: str) -> None:
    """Lecture slides and handwritten notes cost no call to a JVM service that has nothing to
    read in them."""
    assert not has_reference_section([_Chunk(text)])


def test_no_chunks_is_not_a_paper() -> None:
    assert not has_reference_section([])


# ------------------------------------------------------------- reading a file back ---


def test_the_overlap_each_chunk_records_is_dropped_once() -> None:
    chunks = [("alpha\n\nbeta", 0), ("beta\n\ngamma", 4), ("gamma\n\ndelta", 5)]

    assert reassemble(chunks) == "alpha\n\nbeta\n\ngamma\n\ndelta"


def test_a_closing_fragment_is_dropped_as_exactly_as_a_whole_block() -> None:
    """The case the paragraph comparison missed: the carry is the last words of a paragraph,
    equal to no whole paragraph, and every boundary read them twice."""
    chunks = [("one two three four five", 0), ("four five six seven", 9)]

    assert reassemble(chunks) == "one two three four five six seven"


def test_text_the_document_repeats_is_kept_when_nothing_was_carried() -> None:
    """Without a recorded carry nothing is removed, however alike the seam looks: a document
    can say `beta` twice, and source code says `}` on line after line."""
    chunks = [("alpha\n\nbeta", 0), ("beta\n\ngamma", 0)]

    assert reassemble(chunks) == "alpha\n\nbeta\n\nbeta\n\ngamma"


def test_code_comes_back_with_its_line_ends_and_indentation() -> None:
    chunks = [("def f():\n    a = 1\n    b = 2", 0), ("    b = 2\n    return a + b", 9)]

    assert reassemble(chunks) == "def f():\n    a = 1\n    b = 2\n    return a + b"


def test_a_single_chunk_and_no_chunks_round_trip() -> None:
    assert reassemble([("only\n\ntext", 0)]) == "only\n\ntext"
    assert reassemble([]) == ""


def test_a_chunk_that_is_only_the_repeat_adds_nothing() -> None:
    assert reassemble([("alpha\n\nbeta", 0), ("beta", 4)]) == "alpha\n\nbeta"
