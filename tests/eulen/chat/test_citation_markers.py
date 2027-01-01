"""`MessageResponse.citation_markers`: each marker in an answer, tied to its verified rows.

The rows are built here exactly as the writers number them (`MessageCitation.ordinal`): a chat
turn writes a span once, a Deep Research report and a task's result write one row per citation.
What every test pins is the one property a client relies on — a marker names the source its own
number and quotation name, or it is not listed at all.
"""

from __future__ import annotations

import uuid

from eulen.chat.service import CitedMarker, CitedPassage, citation_markers
from eulen.knowledge import citations

MESSAGE_ID = uuid.UUID("22222222-2222-5222-8222-222222222222")


def row(quote: str, ordinal: int) -> CitedPassage:
    return CitedPassage(
        id=uuid.uuid4(),
        message_id=MESSAGE_ID,
        quote=quote,
        document_id=uuid.uuid4(),
        document_title="Introduction to Cell Biology",
        page=None,
        bbox=None,
        char_start=0,
        char_end=len(quote),
        ordinal=ordinal,
    )


def rows(*quotes: str) -> tuple[CitedPassage, ...]:
    return tuple(row(quote, ordinal) for ordinal, quote in enumerate(quotes))


def javascript_slice(content: str, marker: CitedMarker) -> str:
    """`content.slice(start, end)` as JavaScript computes it, over UTF-16 code units."""
    encoded = content.encode("utf-16-le")
    return encoded[marker.start * 2 : marker.end * 2].decode("utf-16-le")


def test_a_single_marker_is_its_bracket_and_names_its_row() -> None:
    content = 'It says "separates the chromosomes" [1] plainly.'
    cited = rows("separates the chromosomes")

    (marker,) = citation_markers(content, cited)

    assert content[marker.start : marker.end] == "[1]"
    assert marker.citation_ids == (cited[0].id,)


def test_page_and_page_range_markers_cover_the_whole_bracket() -> None:
    content = 'First "two identical sets" [1, p. 14]; then "in two nuclei" [2, pp. 14–15].'
    cited = rows("two identical sets", "in two nuclei")

    found = citation_markers(content, cited)

    assert [content[marker.start : marker.end] for marker in found] == [
        "[1, p. 14]",
        "[2, pp. 14–15]",
    ]
    assert [marker.citation_ids for marker in found] == [(cited[0].id,), (cited[1].id,)]


def test_an_arabic_marker_with_the_arabic_comma_and_page_prefix() -> None:
    content = "يقول النص «تفصل بها الخلية الكروموسومات» [1، ص 14] بوضوح."
    cited = rows("تفصل بها الخلية الكروموسومات")

    (marker,) = citation_markers(content, cited)

    assert content[marker.start : marker.end] == "[1، ص 14]"
    assert marker.citation_ids == (cited[0].id,)


def test_a_run_is_one_marker_naming_each_source_in_its_order() -> None:
    content = 'All three agree: "cell division" [1]–[3].'
    cited = rows("cell division", "cell division", "cell division")

    (marker,) = citation_markers(content, cited)

    assert content[marker.start : marker.end] == "[1]–[3]"
    assert marker.citation_ids == tuple(source.id for source in cited)


def test_the_same_quotation_cited_twice_to_one_passage_shares_its_one_row() -> None:
    """A chat turn writes a span once (`turn._span`), so the second marker has no row of its
    own and must name the first one's, not the next row in the list."""
    content = '"identical sets" [1] then "two nuclei" [1] and again "identical sets" [1].'
    cited = rows("identical sets", "two nuclei")

    found = citation_markers(content, cited)

    assert [marker.citation_ids for marker in found] == [
        (cited[0].id,),
        (cited[1].id,),
        (cited[0].id,),
    ]


def test_a_report_that_wrote_every_repeat_names_each_markers_own_row() -> None:
    """Deep Research writes one row per citation, repeats included."""
    content = '"identical sets" [1] then "identical sets" [1] and "identical sets" [2].'
    cited = rows("identical sets", "identical sets", "identical sets")

    found = citation_markers(content, cited)

    assert [marker.citation_ids for marker in found] == [(source.id,) for source in cited]


def test_the_same_quotation_cited_to_two_passages_names_two_sources() -> None:
    content = '"cell division" [2] is defined, and "cell division" [1] is too; "cell division" [2].'
    cited = rows("cell division", "cell division")

    found = citation_markers(content, cited)

    assert [marker.citation_ids for marker in found] == [
        (cited[0].id,),
        (cited[1].id,),
        (cited[0].id,),
    ]


def test_an_answer_released_uncited_has_no_markers() -> None:
    assert citation_markers("It says separates the chromosomes plainly.", ()) == ()
    # Its markers are gone, and so are its verified rows; text that still reads as one
    # resolves nothing without them.
    assert citation_markers('It says "separates the chromosomes" [1].', ()) == ()


def test_rows_that_do_not_line_up_resolve_nothing() -> None:
    content = '"identical sets" [1] and "two nuclei" [2].'

    assert citation_markers(content, rows("two nuclei", "identical sets")) == ()
    assert citation_markers(content, rows("identical sets")) == ()
    assert citation_markers(content, rows("identical sets", "two nuclei", "extra")) == ()


def test_rows_written_before_ordinal_existed_resolve_nothing() -> None:
    """Every such row is numbered 0, so their order among themselves is arbitrary."""
    content = '"cell division" [1] and "cell division" [2].'
    cited = (row("cell division", 0), row("cell division", 0))

    assert citation_markers(content, cited) == ()


def test_offsets_are_utf16_code_units_after_an_astral_character() -> None:
    content = '🧬 It says 😀 "separates the chromosomes" [1, p. 41] and "two nuclei" [1].'
    cited = rows("separates the chromosomes", "two nuclei")

    found = citation_markers(content, cited)

    assert [javascript_slice(content, marker) for marker in found] == ["[1, p. 41]", "[1]"]
    assert found[0].start == content.index("[1, p. 41]") + 2


def test_a_citation_inside_code_has_no_row_and_no_marker() -> None:
    """The rows are what the writers number, so the citation after the code has the second."""
    content = '"identical sets" [1], in code `"cell division" [1]`, then "two nuclei" [1].'
    cited = rows(*(citation.quote for citation in citations.extract(content)))

    found = citation_markers(content, cited)

    assert [source.quote for source in cited] == ["identical sets", "two nuclei"]
    assert [marker.citation_ids for marker in found] == [(source.id,) for source in cited]
    assert [marker.start for marker in found] == [content.index("[1]"), content.rindex("[1]")]


def test_a_reference_list_label_is_not_a_marker() -> None:
    content = (
        'It says "separates the chromosomes" [1, p. 41].\n\nReferences\n'
        '[1] "Introduction to cell biology," p. 41.'
    )
    cited = rows("separates the chromosomes")

    (marker,) = citation_markers(content, cited)

    assert content[marker.start : marker.end] == "[1, p. 41]"
