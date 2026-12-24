"""Reading a PDF's text layer locally, and saying when that is not enough (§32.82).

English runs end to end on real PDF bytes built by `pdf_fixtures`. Arabic cannot be drawn
without an embedded font, so its rules are tested on the strings measured from real Arabic PDFs:
PDFium returns a line with its words reversed, `pypdf` returns it in logical order, and the
module keeps `pypdf`'s only where the two agree on the words.
"""

from __future__ import annotations

import threading
import time

import pytest

from eulen.knowledge.external import pdf
from eulen.knowledge.ingestion import render
from eulen.knowledge.pdfium import PDFIUM_LOCK
from tests.eulen.knowledge.external.pdf_fixtures import PROSE, make_pdf, prose_page

LOGICAL = [
    "يشرح هذا المقرر مفهوم الرابطة الأيونية والتساهمية في الكيمياء العضوية",
    "ويبين الفرق بين المركبات الأيونية والمركبات التساهمية من حيث الخواص الفيزيائية",
    "وتعتمد الدرجة النهائية على الامتحانات النصفية والنهائية وعلى الواجبات المنزلية",
    "التي تقدم خلال الفصل الدراسي تحت إشراف أستاذ المقرر وبحسب التقويم المعلن للطلاب",
] * 3


def visual(line: str) -> str:
    """The line as PDFium returns it: every word intact, in reverse order."""
    return " ".join(reversed(line.split()))


# ------------------------------------------------------------------ English, end to end ---


def test_a_text_layer_is_read_and_vouched_for() -> None:
    data = make_pdf([prose_page(), prose_page(), prose_page(3)], title="Photosynthesis notes")

    layer = pdf.read_text_layer(data)

    assert layer is not None
    assert layer.complete
    assert (layer.pages, layer.examined, layer.vouched) == (3, 3, 3)
    assert layer.title == "Photosynthesis notes"
    assert PROSE.split(",")[0] in layer.text


def test_a_document_that_is_mostly_scan_is_incomplete_but_keeps_what_it_read() -> None:
    """A majority of pages with no text layer is a scan, which only the hosted parser can OCR —
    and the page that did have text is still returned, as the fallback if that rung is refused."""
    data = make_pdf([prose_page(), [], [], []])

    layer = pdf.read_text_layer(data)

    assert layer is not None
    assert not layer.complete
    assert layer.vouched == 1
    assert PROSE.split(",")[0] in layer.text


def test_a_minority_of_empty_pages_does_not_make_a_document_incomplete() -> None:
    """A figure page in a paper, a blank verso: the hosted parser reads four pages, so climbing
    to it for these would buy less than it costs."""
    layer = pdf.read_text_layer(make_pdf([prose_page(), [], prose_page(), prose_page()]))

    assert layer is not None
    assert layer.complete


def test_a_file_that_cannot_be_opened_is_none_whatever_is_wrong_with_it() -> None:
    good = make_pdf([prose_page()])

    assert (
        pdf.read_text_layer(good[: len(good) // 2]) is None
    )  # truncated: no cross-reference table
    assert pdf.read_text_layer(b"%PDF-1.4 this is not a pdf") is None
    assert pdf.read_text_layer(b"") is None


def test_a_page_that_cannot_be_loaded_does_not_cost_the_document() -> None:
    """The page tree promises a seventh page the file does not hold."""
    data = make_pdf([prose_page() for _ in range(6)]).replace(b"/Count 6", b"/Count 7")

    layer = pdf.read_text_layer(data)

    assert layer is not None
    assert layer.complete
    assert (layer.pages, layer.examined, layer.vouched) == (7, 7, 6)


def test_the_character_bound_stops_reading_and_says_so() -> None:
    data = make_pdf([prose_page(12) for _ in range(40)])

    layer = pdf.read_text_layer(data)

    assert layer is not None
    assert len(layer.text) <= pdf.MAXIMUM_CHARACTERS
    assert layer.truncated
    assert layer.examined < layer.pages


def test_a_page_of_letters_that_are_not_words_is_not_vouched_for() -> None:
    """A font with no usable `/ToUnicode` map: the text layer decodes to letters, and a
    character count reads it as content. Eighty "words" with no function word among them are
    not language."""
    nonsense = [" ".join(["qzxv", "kjhw", "bnmp", "rtlz", "wqvx"] * 4) for _ in range(5)]

    layer = pdf.read_text_layer(make_pdf([nonsense]))

    assert layer is not None
    assert layer.vouched == 0
    assert not layer.complete


# ------------------------------------------------------------------------------ Arabic ---


def patch_readers(
    monkeypatch: pytest.MonkeyPatch, pdfium_lines: list[str], pypdf_page: str | None
) -> None:
    monkeypatch.setattr(
        pdf, "_read_with_pdfium", lambda data, started: (["\n".join(pdfium_lines)], 1, None)
    )
    monkeypatch.setattr(pdf, "_open_pypdf", lambda data: object())
    monkeypatch.setattr(pdf, "_pypdf_page", lambda reader, index: pypdf_page)


def test_arabic_is_kept_in_logical_order_where_the_two_readers_agree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PDFium's line is backwards; `pypdf`'s is the sentence. The words agree, so the logical
    text is what is returned and the backwards text never is."""
    patch_readers(monkeypatch, [visual(line) for line in LOGICAL], "\n".join(LOGICAL))

    layer = pdf.read_text_layer(b"%PDF-")

    assert layer is not None
    assert layer.complete
    assert LOGICAL[0].split(" في ")[0] in layer.text
    assert visual(LOGICAL[0]) not in layer.text


def test_arabic_the_other_reader_cannot_corroborate_is_not_vouched_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scanned book whose OCR layer `pypdf` orders differently (agreement 0.33–0.73): the
    module would rather hand the page to the parser that can OCR it than return a passage whose
    word order it cannot stand behind."""
    scrambled = " ".join(["كلمة", "مختلفة", "تماما", "عن", "النص", "الأصلي"] * 12)
    patch_readers(monkeypatch, [visual(line) for line in LOGICAL], scrambled)

    layer = pdf.read_text_layer(b"%PDF-")

    assert layer is not None
    assert layer.vouched == 0
    assert not layer.complete


def test_arabic_with_no_second_reader_is_not_vouched_for(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_readers(monkeypatch, [visual(line) for line in LOGICAL], None)

    layer = pdf.read_text_layer(b"%PDF-")

    assert layer is not None
    assert layer.vouched == 0


def arabic(text: str) -> str:
    """The text with its digits as Arabic ones, so a case can be read in the source."""
    return text.translate({ord("0") + digit: 0x0660 + digit for digit in range(10)})


def test_a_year_in_arabic_digits_is_the_year_the_page_prints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`pypdf` writes it back to front, and every word around it still agrees."""
    year = arabic("2005")
    lines = [*LOGICAL, f"صدر القرار في عام {year}"]
    patch_readers(
        monkeypatch,
        [visual(line) for line in lines],
        "\n".join(lines).replace(year, year[::-1]),
    )

    layer = pdf.read_text_layer(b"%PDF-")

    assert layer is not None
    assert year in layer.text
    assert year[::-1] not in layer.text


@pytest.mark.parametrize(
    ("read", "printed", "kept"),
    [
        ("8491", "1948", "1948"),
        ("41.3 432,1 5002/9/61 03:01",) + ("3.14 1,234 16/9/2005 10:30",) * 2,
        ("21 8491 12", "1948 12 21", "12 1948 21"),  # a number and its reverse, both printed
        ("12 1948 21", "1948 12 21", "12 1948 21"),  # already the right way round
        ("8491 753", "1948", "1948 753"),  # a number the other reader does not have
        ("no numbers", "none", "no numbers"),
    ],
)
def test_arabic_numbers_are_kept_the_way_round_the_page_has_them(
    read: str, printed: str, kept: str
) -> None:
    assert pdf._numbers_as_printed(arabic(read), arabic(printed)) == arabic(kept)


def test_a_number_in_western_digits_is_never_turned_round() -> None:
    """`pypdf` reads those from left to right, whatever they touch."""
    western = "عام 1665، ثم 12 و21 وعام "

    read = pdf._numbers_as_printed(western + arabic("8491"), western + arabic("1948"))

    assert read == western + arabic("1948")


def test_agreement_is_the_share_of_one_readers_words_the_other_has() -> None:
    assert pdf._agreement("a b c d", "d c b a") == 0.0  # one-letter tokens are not words
    assert pdf._agreement("كتاب جميل كتاب", "جميل كتاب") == pytest.approx(2 / 3)
    assert pdf._agreement("", "كتاب") == 0.0


# ------------------------------------------------------------------------ small rules ---


def test_a_line_ending_in_a_hyphen_is_rejoined_and_a_short_sentence_end_breaks_a_paragraph() -> (
    None
):
    page = "\n".join(
        [
            "The chloroplast is the organelle in which photo-",
            "synthesis takes place in plants and in algae of many kinds.",
            "It has two membranes.",
            "The next paragraph starts here and runs across a full line of text here.",
            "And continues onto a second full line of the same width as the first.",
        ]
    )

    assert pdf._paragraphs(page) == (
        "The chloroplast is the organelle in which photosynthesis takes place in plants and "
        "in algae of many kinds. It has two membranes.\n\n"
        "The next paragraph starts here and runs across a full line of text here. "
        "And continues onto a second full line of the same width as the first."
    )


def test_a_word_the_page_breaks_at_a_line_end_is_read_whole() -> None:
    data = make_pdf(
        [
            [
                "The chloroplast is the organelle in which photo-",
                "synthesis takes place in plants and in algae of many kinds.",
            ]
        ]
    )

    layer = pdf.read_text_layer(data)

    assert layer is not None
    assert layer.text == (
        "The chloroplast is the organelle in which photosynthesis takes place in plants and "
        "in algae of many kinds."
    )


def test_a_page_of_a_hundred_thousand_lines_is_joined_within_a_second() -> None:
    page = "\n".join(["a line of a page nobody typeset"] * 100_000)

    started = time.thread_time()
    joined = pdf._paragraphs(page)

    assert time.thread_time() - started < 1.0
    assert joined == page.replace("\n", " ")


def test_ligatures_and_presentation_forms_are_folded_so_they_can_be_searched_and_quoted() -> None:
    assert pdf._fold("eﬃcient ﬁle") == "efficient file"
    assert pdf._fold("ﻟﺄ") == "لأ"  # lam + alef-hamza in presentation forms


@pytest.mark.parametrize(
    ("metadata", "first_page", "expected"),
    [
        ("Photosynthesis notes", None, "Photosynthesis notes"),
        (
            "Microsoft Word - notes.doc",
            "Lecture one: photosynthesis",
            "Lecture one: photosynthesis",
        ),
        ("untitled", "A sentence that ends the line.", None),
        (None, "Photo", None),
        (None, "Introduction to cell biology", "Introduction to cell biology"),
        (None, "x" * 200, None),
    ],
)
def test_a_title_is_the_documents_own_or_nothing(
    metadata: str | None, first_page: str | None, expected: str | None
) -> None:
    assert pdf._title(metadata, first_page) == expected


# -------------------------------------------------------------------------- the lock ---


def pdf_module_lock() -> object:
    return vars(pdf)["PDFIUM_LOCK"]


def render_module_lock() -> object:
    return vars(render)["PDFIUM_LOCK"]


def test_the_ingestion_renderer_and_the_web_reader_take_the_same_lock() -> None:
    """PDFium is not thread-safe, and the two callers run in threads of the same process."""
    assert pdf_module_lock() is render_module_lock() is PDFIUM_LOCK


def test_reading_waits_for_anyone_else_inside_pdfium() -> None:
    data = make_pdf([prose_page()])
    finished = threading.Event()

    def read() -> None:
        pdf.read_text_layer(data)
        finished.set()

    with PDFIUM_LOCK:
        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        assert not finished.wait(timeout=0.5)
    assert finished.wait(timeout=10)
    thread.join()
