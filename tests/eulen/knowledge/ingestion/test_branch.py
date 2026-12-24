"""§10.3.2's born-digital branch, and §10.3.3's first gate that decides it.

**The branch is the largest cost lever in the whole pipeline.** §18.9 Group C names
book-library OCR the largest single item on the platform-cost register, and every page this
branch routes correctly to the structural parser is a page that item never pays for. Each of
the five signals is asserted separately, because each of them is individually sufficient to
make a text layer worthless and none of them is individually sufficient to make one good.

`score_triage` is §10.3.3's stated obligation that the routing decision **publishes its own
precision and recall** — the ratio that *is* the ingestion cost model.
"""

from __future__ import annotations

import io

import pytest

from eulen.knowledge.ingestion.branch import (
    MAXIMUM_IMAGE_AREA_RATIO,
    MINIMUM_CHARACTERS_PER_PAGE,
    REPLACEMENT_CHARACTER,
    REPLACEMENT_RATIO_CEILING,
    SCRIPT_COVERAGE_FLOOR,
    TAGGED_MINIMUM_CHARACTERS,
    PageProbe,
    draw_pdf,
    printable_characters,
    probe_pdf,
    script_coverage,
)
from eulen.knowledge.ingestion.quality import score_triage
from tests.eulen.knowledge.ingestion.conftest import (
    _assemble,
    born_digital_pdf,
    drawn_pdf,
    embedded_cmap_pdf,
    identity_font_pdf,
    imageless_pdf,
)

DENSE = [
    "Cell Structure and Function",
    "The mitochondrion is the site of oxidative phosphorylation in eukaryotic",
    "cells. Chloroplasts capture light energy and convert it into chemical",
    "energy stored as carbohydrate, which the cell later respires.",
    "Ribosomes assemble polypeptides from messenger RNA templates.",
]
"""Enough text that the characters-per-page floor is cleared comfortably."""


def _probe(**overrides: object) -> PageProbe:
    values: dict[str, object] = {
        "number": 1,
        "character_count": 900,
        "replacement_ratio": 0.0,
        "script_coverage": 1.0,
        "image_area_ratio": 0.1,
    }
    values.update(overrides)
    return PageProbe(**values)  # type: ignore[arg-type]


# ------------------------------------------------------------ the five signals ---


def test_a_healthy_page_carries_text() -> None:
    assert _probe().carries_text


def test_the_replacement_ratio_threshold_is_the_one_the_architecture_fixes() -> None:
    """§10.3.3: "replacement-character ratio (`>= 0.3` routes to OCR fallback)".

    Quoted rather than tuned — it is the one number §10.3.3 states, so a change here is a
    change to the architecture rather than to a heuristic.
    """
    assert REPLACEMENT_RATIO_CEILING == 0.3
    assert not _probe(replacement_ratio=0.3).carries_text
    assert _probe(replacement_ratio=0.29).carries_text


def test_a_page_beneath_the_character_floor_routes_to_ocr() -> None:
    """A scan with a thin OCR layer somebody else added, or a page that is an image."""
    assert not _probe(character_count=MINIMUM_CHARACTERS_PER_PAGE - 1).carries_text
    assert _probe(character_count=MINIMUM_CHARACTERS_PER_PAGE).carries_text


def test_a_page_whose_script_does_not_match_its_language_routes_to_ocr() -> None:
    """The Arabic case, and the reason this is not an English-only heuristic.

    A page declared `ar` whose text layer decodes to Latin punctuation is garbage that a
    character count reads as content — plenty of characters, none of them the page.
    """
    assert not _probe(script_coverage=SCRIPT_COVERAGE_FLOOR - 0.01).carries_text
    assert _probe(script_coverage=SCRIPT_COVERAGE_FLOOR).carries_text


def test_a_tagged_document_is_judged_on_the_lower_floor() -> None:
    """The fifth signal is positive-only: a tagged PDF was authored, not scanned, so a title
    page or a figure page with a few real words is a page with text — and an untagged page with
    the same few words is judged exactly as before."""
    few = TAGGED_MINIMUM_CHARACTERS
    assert few < MINIMUM_CHARACTERS_PER_PAGE
    assert _probe(character_count=few, tagged=True).carries_text
    assert not _probe(character_count=few - 1, tagged=True).carries_text
    assert not _probe(character_count=few, tagged=False).carries_text


def test_a_tagged_document_still_fails_the_other_signals() -> None:
    """Tagging relaxes the floor and nothing else: a tagged page of replacement characters, of
    the wrong script, or one big image is still not a page with text."""
    assert not _probe(replacement_ratio=0.5, tagged=True).carries_text
    assert not _probe(script_coverage=0.0, tagged=True).carries_text
    assert not _probe(image_area_ratio=0.99, tagged=True).carries_text


def test_the_documents_marked_flag_reaches_every_page_probe() -> None:
    """The flag was read and then never used: it is what makes the relaxation reachable."""
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import BooleanObject, DictionaryObject, NameObject

    plain = born_digital_pdf(DENSE)
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(plain)))
    writer._root_object[NameObject("/MarkInfo")] = DictionaryObject(
        {NameObject("/Marked"): BooleanObject(True)}
    )
    buffer = io.BytesIO()
    writer.write(buffer)

    assert probe_pdf(plain, language="en").tagged is False
    tagged = probe_pdf(buffer.getvalue(), language="en")
    assert tagged.tagged is True
    assert tagged.pages and all(page.tagged for page in tagged.pages)


def test_a_full_bleed_image_page_routes_to_ocr() -> None:
    """A photograph with a caption: plenty of characters, none of them the page."""
    assert not _probe(image_area_ratio=MAXIMUM_IMAGE_AREA_RATIO + 0.01).carries_text
    assert _probe(image_area_ratio=MAXIMUM_IMAGE_AREA_RATIO).carries_text


@pytest.mark.parametrize(
    ("figures", "share"),
    [
        ([(0, 0, 600, 400)], 0.5),
        ([(0, 0, 600, 400)] * 2, 0.5),
        ([(0, 0, 600, 400), (0, 200, 600, 400)], 0.75),
        ([(0, 8 * row, 600, 8) for row in range(50)], 0.5),
        ([(-300, -400, 600, 800)], 0.25),
        ([], 0.0),
    ],
    ids=["once", "twice", "overlapping", "in-strips", "off-the-edge", "none"],
)
def test_image_area_counts_each_spot_of_the_page_once(
    figures: list[tuple[int, int, int, int]], share: float
) -> None:
    """A picture and its shadow, or one drawn twice in place, cover what one of them covers. The
    page here is cropped and starts away from the origin, as a printer's page does."""
    draws = b"".join(
        b"q %d 0 0 %d %d %d cm /I Do Q\n" % (width, height, 200 + left, 300 + bottom)
        for left, bottom, width, height in figures
    )
    data = _assemble(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [100 200 900 1200] "
            b"/CropBox [200 300 800 1100] /Contents 4 0 R "
            b"/Resources << /XObject << /I 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n%s\nendstream" % (len(draws), draws),
            b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
            b"/BitsPerComponent 8 /Length 1 >>\nstream\n\x80\nendstream",
        ]
    )

    assert probe_pdf(data).pages[0].image_area_ratio == pytest.approx(share, abs=0.01)


def test_only_characters_a_reader_could_read_count_towards_the_floor() -> None:
    """The floor counts letters, digits, punctuation and symbols — not control codes.

    A text layer that does not decode still yields *characters*, and a floor applied to the
    raw length reads them as content. Counting only what a reader could read is what keeps
    the floor measuring presence of text rather than presence of bytes.
    """
    assert printable_characters("Mitochondria\x00\x01\x02 respire.") == 20


# ----------------------------------------------------------------- script coverage ---


def test_arabic_prose_covers_the_arabic_script() -> None:
    assert script_coverage("الميتوكوندريا هي موقع الفسفرة التأكسدية", "ar") == 1.0


def test_english_prose_declared_arabic_covers_nothing() -> None:
    """The exact failure the signal exists for: a broken CMap on an Arabic page."""
    assert script_coverage("Mitochondria are the site of respiration", "ar") == 0.0


def test_a_mixed_arabic_page_still_clears_the_floor() -> None:
    """A genuine Arabic page carries Latin script — an English title beside the Arabic one,
    a DOI, a chemical formula — and a floor set to catch garbage must not catch that."""
    body = "الفسفرة التأكسدية oxidative phosphorylation DOI 10.1000/x"

    assert script_coverage(body, "ar") >= SCRIPT_COVERAGE_FLOOR


def test_an_undeclared_language_makes_no_claim() -> None:
    """`1.0` for an undeclared language, so a signal never fires on the absence of a claim —
    which would route every unlabelled document to OCR."""
    assert script_coverage("anything at all", None) == 1.0


def test_a_page_of_numbers_makes_no_script_claim() -> None:
    """No letters, no opinion. Flagging it would mark every table of figures in the corpus."""
    assert script_coverage("1 2 3 4.5 6,7", "ar") == 1.0


# --------------------------------------------------------------- against real PDFs ---


def test_a_born_digital_pdf_is_recognised_as_one() -> None:
    """The whole document, against a real file with a real text layer."""
    triage = probe_pdf(born_digital_pdf(DENSE), language="en")

    assert triage.born_digital
    assert triage.scanned_pages == ()
    assert triage.page_count == 1


def test_a_pdf_with_no_text_layer_routes_every_page_to_ocr() -> None:
    """The scan case. Three pages, none of them carrying text, all three routed."""
    triage = probe_pdf(imageless_pdf(3))

    assert not triage.born_digital
    assert triage.scanned_pages == (1, 2, 3)


def test_page_routing_is_per_page_rather_than_per_document() -> None:
    """A real scanned corpus is not uniform.

    A born-digital textbook routinely carries a photographed appendix; routing per page is
    what stops one page's failure costing a whole book's OCR bill.
    """
    triage = probe_pdf(born_digital_pdf(DENSE, pages=2))

    assert triage.page_count == 2
    assert triage.scanned_pages == ()


def test_an_arabic_document_whose_layer_decodes_to_latin_is_not_born_digital() -> None:
    """The signal that matters most for §22.1, end to end against a real file.

    The page carries a perfectly healthy English text layer and is declared Arabic — which is
    exactly what a bad `/ToUnicode` CMap on an Arabic scan looks like from the outside.
    """
    triage = probe_pdf(born_digital_pdf(DENSE), language="ar")

    assert not triage.born_digital
    assert triage.scanned_pages == (1,)


def test_a_page_there_was_no_memory_for_is_not_sent_to_ocr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rest of its file would go to Docling, page and all, which would ask for more still."""
    from docling_parse.pdf_parser import PageParseResult

    said = "Error rendering page 0: std::bad_alloc"

    def refuse(_page: object) -> None:
        raise RuntimeError(said)

    monkeypatch.setattr(PageParseResult, "get_page", refuse)
    monkeypatch.setattr(PageParseResult, "error_message", said)

    with pytest.raises(MemoryError):
        probe_pdf(born_digital_pdf(DENSE))
    with pytest.raises(MemoryError):
        draw_pdf(born_digital_pdf(DENSE), on_page=lambda: None)


def test_a_page_too_long_to_draw_does_not_refuse_its_file() -> None:
    """A strip of 25 metres: Docling reads the file's other pages, and OCR gets this one."""
    drawn: list[None] = []

    draw_pdf(drawn_pdf(b"", width=70_000), on_page=lambda: drawn.append(None))

    assert len(drawn) == 1


def test_a_text_layer_that_decodes_to_nothing_readable_routes_to_ocr() -> None:
    """§10.3.3 gate 1's actual shape, against a real file: a layer present and worthless.

    The page is typeset with a Type0 font whose `/Encoding` is an embedded CMap and which
    carries no `/ToUnicode`, so the codes in the content stream are glyph ids that nothing in
    the file maps back to characters. What comes back is control codes — 290 characters, 6 of
    them printable — and a floor applied to the raw length would read five lines of prose and
    index the garbage.
    """
    triage = probe_pdf(embedded_cmap_pdf(DENSE), language="en")

    assert not triage.born_digital
    assert triage.scanned_pages == (1,)


# ----------------------------------- characters in a font that maps to no Unicode ---


def _layer(data: bytes) -> str:
    """What `docling-parse` reads off page 1, as the branch and the parser it gates both see it."""
    from docling_parse.pdf_parser import DoclingPdfParser

    page = DoclingPdfParser().load(io.BytesIO(data), lazy=True).get_page(1)
    return "".join(cell.text for cell in page.char_cells)


def test_the_text_a_subset_font_without_a_unicode_map_decodes_to_is_printable_and_wrong() -> None:
    """The gap, pinned as a precondition rather than assumed. With `/ToUnicode` gone,
    `docling-parse` answers each glyph id as a code point, which in a Latin font is a printable
    letter — too few U+FFFD for the replacement-ratio signal to see. If this ever starts
    returning the real text, or enough U+FFFD to cross `REPLACEMENT_RATIO_CEILING` on its own,
    `_maps_to_unicode` is no longer what catches the page, and the rule should be revisited.

    The ratio rather than zero, because the measurement moved: `docling-parse` 7.16 returned no
    U+FFFD here, and 7.22.3 (the advisory upgrade, `uv.lock`) returns 39 in 290 characters —
    0.134, under the 0.3 ceiling — while every other character is still a wrong, printable
    letter."""
    text = _layer(identity_font_pdf(DENSE, to_unicode=False))

    assert "Cell Structure and Function" not in text
    assert text.count(REPLACEMENT_CHARACTER) / len(text) < REPLACEMENT_RATIO_CEILING
    assert printable_characters(text) > MINIMUM_CHARACTERS_PER_PAGE


def test_a_page_set_in_a_font_that_maps_to_no_unicode_routes_to_ocr() -> None:
    """The finding against a real file. Replacement ratio 0.0, script coverage 1.0 and 455
    printable characters made this page indistinguishable from a good one."""
    triage = probe_pdf(identity_font_pdf(DENSE, to_unicode=False), language="en")
    page = triage.pages[0]

    assert page.replacement_ratio >= REPLACEMENT_RATIO_CEILING
    assert not page.carries_text
    assert not triage.born_digital
    assert triage.scanned_pages == (1,)


def test_the_same_page_with_its_unicode_map_is_read_in_place() -> None:
    """The control, byte for byte the same file with one object restored: the font is not what
    is being refused, the missing map is."""
    data = identity_font_pdf(DENSE, to_unicode=True)
    triage = probe_pdf(data, language="en")

    assert "Cell Structure and Function" in _layer(data)
    assert triage.pages[0].replacement_ratio == 0.0
    assert triage.pages[0].carries_text
    assert triage.born_digital


@pytest.mark.parametrize("inline_font", [False, True])
def test_the_font_is_found_through_a_form_and_whether_or_not_it_is_an_indirect_object(
    inline_font: bool,
) -> None:
    """Text drawn by a Form XObject uses that form's own resources, and a font dictionary may
    be written inline instead of as an object; neither hides it."""
    data = identity_font_pdf(DENSE, to_unicode=False, in_form=True, inline_font=inline_font)

    assert probe_pdf(data, language="en").scanned_pages == (1,)


def test_a_cjk_collection_needs_no_unicode_map_because_the_specification_defines_one() -> None:
    """ISO 32000 §9.7.5.2 gives Adobe-Japan1, GB1, CNS1 and Korea1 published CID-to-Unicode
    tables, so a composite font in one is mapped without `/ToUnicode`. The rule does not
    second-guess the specification for them."""
    data = identity_font_pdf(DENSE, to_unicode=False, ordering="Japan1")

    assert probe_pdf(data, language="en").pages[0].replacement_ratio == 0.0


def test_a_fonts_own_glyph_names_and_cmap_do_not_stand_in_for_a_unicode_map() -> None:
    """The font program is not an alternative source. `embedded_cmap_pdf` embeds a font with a
    real `cmap` and glyph names, an embedded CMap stream as `/Encoding` and no `/ToUnicode`;
    the backend reads its codes as glyph ids, and the rule agrees."""
    triage = probe_pdf(embedded_cmap_pdf(DENSE), language="en")

    assert triage.pages[0].replacement_ratio >= REPLACEMENT_RATIO_CEILING


def test_a_simple_font_is_never_counted_as_unmapped() -> None:
    triage = probe_pdf(born_digital_pdf(DENSE), language="en")

    assert triage.pages[0].replacement_ratio == 0.0
    assert triage.born_digital


# --------------------------------------------- the published precision and recall ---


def test_a_perfect_triage_publishes_perfect_numbers() -> None:
    probes = (_probe(number=1), _probe(number=2, character_count=0))
    score = score_triage(probes, [False, True])

    assert score.precision == 1.0
    assert score.recall == 1.0


def test_a_page_sent_to_ocr_that_did_not_need_it_is_wasted_spend() -> None:
    """`1 - precision` is money provably wasted — §10.3.3's whole reason for publishing it."""
    probes = (_probe(number=1, character_count=0), _probe(number=2, character_count=0))
    score = score_triage(probes, [True, False])

    assert score.precision == 0.5


def test_a_page_that_needed_ocr_and_did_not_get_it_is_garbage_in_the_index() -> None:
    """`1 - recall` is pages indexed from a broken text layer, with no error anywhere."""
    probes = (_probe(number=1), _probe(number=2))
    score = score_triage(probes, [True, False])

    assert score.recall == 0.0


def test_a_triage_that_spent_nothing_wasted_nothing() -> None:
    """`1.0` rather than a division by zero, and it is the honest reading."""
    score = score_triage((_probe(),), [False])

    assert score.precision == 1.0
    assert score.recall == 1.0


def test_a_misaligned_sample_is_refused_rather_than_truncated() -> None:
    """A score over a misaligned sample is a number that looks like evidence and is not —
    the one thing a published ratio must never be."""
    with pytest.raises(ValueError, match="misaligned"):
        score_triage((_probe(), _probe(number=2)), [True])
