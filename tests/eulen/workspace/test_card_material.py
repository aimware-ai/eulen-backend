"""Where a card's answer is written (§16.3): found in the material, never taken from the model."""

from __future__ import annotations

import uuid

from eulen.knowledge.passages import Passage
from eulen.workspace.card_material import Material, Piece, retrieved, whole

BOOK = uuid.uuid4()


def _page(number: int, text: str, carried: int = 0) -> Piece:
    return Piece(text=text, carried=carried, page=number, title="Cell biology", document_id=BOOK)


CHAPTER = Material(
    pieces=(
        _page(41, "Mitosis divides one nucleus into two identical nuclei."),
        _page(42, "Meiosis halves the chromosome number. It makes gametes."),
        _page(42, "It makes gametes. Crossing over shuffles alleles.", carried=17),
        _page(43, "Mitosis divides one nucleus into two identical nuclei."),
    )
)


def test_the_page_is_the_one_the_words_are_on() -> None:
    [found] = CHAPTER.evidence(["Meiosis halves the chromosome number"])

    assert found is not None
    assert (found.page, found.title, found.document_id) == (42, "Cell biology", BOOK)
    assert found.quote == "Meiosis halves the chromosome number"


def test_the_overlap_between_two_chunks_is_read_once() -> None:
    assert CHAPTER.text.count("It makes gametes.") == 1
    [found] = CHAPTER.evidence(["gametes. Crossing over shuffles"])
    assert found is not None and found.page == 42


def test_words_that_repeat_are_placed_where_they_first_occur() -> None:
    [found] = CHAPTER.evidence(["Mitosis divides one nucleus"])
    assert found is not None and found.page == 41


def test_the_materials_own_words_are_kept_where_the_copy_differs_in_spacing_and_ligatures() -> None:
    material = whole("The \ufb01rst step, initi-\nation, needs the small subunit.")
    [found] = material.evidence(["The first step, initiation, needs"])
    assert found is not None
    assert found.quote == "The \ufb01rst step, initi-\nation, needs"


def test_arabic_words_are_found_with_their_page() -> None:
    material = Material(pieces=(_page(7, "تنتج الميتوكوندريا معظم طاقة الخلية."),))
    [found] = material.evidence(["الميتوكوندريا معظم طاقة"])
    assert found is not None and found.page == 7


def test_words_that_are_not_there_or_are_too_few_place_nothing() -> None:
    assert CHAPTER.evidence(["Mitosis divides one nucleus into four", "Meiosis", None, ""]) == [
        None,
        None,
        None,
        None,
    ]


def test_a_retrieved_passage_says_which_source_it_is_from() -> None:
    def passage(title: str, text: str, page: int) -> Passage:
        return Passage(
            chunk_id=uuid.uuid4(),
            document_id=uuid.uuid4(),
            document_title=title,
            text=text,
            disclosure="a book",
            score=1.0,
            page=page,
        )

    material = retrieved(
        (
            passage("Statistics", "A p-value is a tail area under the null.", 12),
            passage("Biology", "Ribosomes translate messenger RNA.", 3),
        )
    )
    [found] = material.evidence(["translate messenger RNA"])
    assert found is not None and (found.title, found.page) == ("Biology", 3)
