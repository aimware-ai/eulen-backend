"""§33.1 item 5's corpus builder: the readings that decide what the experiment is scored on.

**A corpus that is quietly wrong still produces a table, and the table still looks like
evidence.** Every helper here converts something an upstream source published into a label an
arm is scored against — a passage into page numbers, an annotation into a relevance grade, a
query into whether it is used at all. A misreading in any of them does not raise; it moves the
result. So the tests are over the shapes the sources actually publish, and over the two
failures that would silently decide the comparison: a label pointing at the wrong page, and a
query the arms were never meant to be scored on.
"""

from __future__ import annotations

import collections
from dataclasses import asdict
from itertools import product
from typing import Any

from tools.pixel_corpus import (
    HEAD_FLOOR,
    MARGIN,
    Document,
    Query,
    Relevant,
    coverage,
    evidence_of,
    fingerprint,
    locate,
    majority_passage,
    passage_text,
    query_id,
    select_vidore_queries,
    word_keys,
)

SPREAD = [f"lexeme{first}{second}" for first, second in product("abcdef", "ghijk")]
"""Thirty words whose letters are distinct as multisets, so no two share a word key."""


def page(text: str) -> collections.Counter[str]:
    return collections.Counter(word_keys(text))


# ------------------------------------------------------------------- the word keys ---


def test_a_word_reversed_yields_the_same_key() -> None:
    """The whole reason the keys are order-free.

    Chrome's PDF text layer stores Arabic in visual order, so a word comes back reversed.
    Comparing the words themselves would place almost nothing; comparing their sorted letters
    places the same word either way.
    """
    assert word_keys("سنة") == word_keys("ةنس")


def test_a_ligature_split_by_the_text_layer_yields_the_same_key() -> None:
    """`الأول` comes back out of the text layer as `األول` — the same letters, reordered."""
    assert word_keys("الأول") == word_keys("األول")


def test_tashkeel_and_tatweel_do_not_change_a_word() -> None:
    """Vowel marks are in the article and not in the text layer, or the other way about."""
    assert word_keys("مُحَمَّد") == word_keys("محمد")
    assert word_keys("محـــمد") == word_keys("محمد")


def test_the_particles_every_page_shares_are_dropped() -> None:
    """Words under three letters are on every page of every document, so they carry no
    evidence about which page a passage is on — they would only blur the comparison."""
    assert word_keys("في من الكتاب") == word_keys("الكتاب")


def test_coverage_counts_repeats_rather_than_membership() -> None:
    """A passage that says a word three times is not covered by a page that says it once."""
    assert coverage(["aaa", "aaa", "bbb"], collections.Counter({"aaa": 1, "bbb": 1})) == 2 / 3
    assert coverage(["aaa", "aaa", "bbb"], collections.Counter({"aaa": 2, "bbb": 1})) == 1.0


def test_an_empty_window_covers_nothing() -> None:
    assert coverage([], collections.Counter({"aaa": 1})) == 0.0


# ---------------------------------------------------------------- placing a passage ---


def test_a_passage_is_placed_on_the_page_that_holds_it() -> None:
    pages = [page("contents overview chapter"), page(" ".join(SPREAD)), page("index glossary")]

    placed = locate(" ".join(SPREAD), pages)

    assert placed is not None
    assert (placed.first, placed.last) == (1, 1)
    assert placed.head == 1.0


def test_a_passage_running_across_a_page_break_labels_both_pages() -> None:
    """The case the experiment must not get wrong in either direction.

    Labelling only the first page would mark an arm wrong for finding the page the answer
    finishes on; labelling every page of the document would make the metric meaningless.
    """
    pages = [page(" ".join(SPREAD[:15])), page(" ".join(SPREAD[15:]))]

    placed = locate(" ".join(SPREAD), pages)

    assert placed is not None
    assert (placed.first, placed.last) == (0, 1)


def test_a_passage_that_could_be_on_either_of_two_pages_is_refused() -> None:
    """A guess here is a label, and a wrong label is scored as an arm's failure. Refusing
    costs one query; guessing corrupts the measurement."""
    twice = page(" ".join(SPREAD))

    assert locate(" ".join(SPREAD), [twice, twice]) is None


def test_a_passage_whose_end_edits_have_moved_labels_only_its_first_page() -> None:
    """The tail floor is lower than the head's because a revision's small edits accumulate
    towards the end of a long passage. Where they miss it, only the opening page is
    labelled — the closing page is not guessed at from a weak match."""
    words = [f"lexeme{index:03d}" for index in range(60)]
    first_thirty = page(" ".join(words[:30]))

    placed = locate(" ".join(words), [first_thirty])

    assert placed is not None
    assert (placed.first, placed.last) == (0, 0)
    assert placed.tail is None


def test_a_passage_too_short_to_place_is_refused() -> None:
    assert locate("سنة", [page("سنة")]) is None


def test_a_passage_not_in_the_document_at_all_is_refused() -> None:
    assert locate(" ".join(SPREAD), [page("contents overview chapter index glossary")]) is None


def test_the_acceptance_thresholds_are_the_ones_the_builder_documents() -> None:
    """Quoted so a change to them is a visible change to the corpus, not a silent one."""
    assert (HEAD_FLOOR, MARGIN) == (0.6, 0.15)


# ------------------------------------------------------------- reading TyDi's answers ---


def test_one_annotator_is_taken_at_their_word() -> None:
    """TyDi's training questions carry a single annotation."""
    assert majority_passage([3]) == 3


def test_two_of_three_annotators_carry_a_development_question() -> None:
    assert majority_passage([3, 3, 7]) == 3


def test_three_annotators_who_disagree_leave_no_page_to_score() -> None:
    """A question with no agreed passage has no single page an arm can be right about."""
    assert majority_passage([3, 7, 9]) is None


def test_a_question_nobody_could_answer_is_not_a_question() -> None:
    assert majority_passage([-1, -1, -1]) is None
    assert majority_passage([]) is None


def test_a_passage_is_cut_on_byte_offsets_rather_than_characters() -> None:
    """TyDi addresses its passages by UTF-8 byte offset, and Arabic is two bytes a letter.

    Read as character offsets the passage would start in the middle of the article and the
    page it is located on would be the wrong one — a corrupted label that never raises.
    """
    article = "الميتوكوندريا هي موقع الفسفرة"
    start = len("الميتوكوندريا ".encode())

    assert passage_text(article, start, start + len("هي موقع".encode())) == "هي موقع"


# -------------------------------------------------------- selecting ViDoRe's queries ---


def _row(query_id_value: str, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "query_id": query_id_value,
        "query": f"what does {query_id_value} say about tolerances?",
        "language": "english",
        "query_generator": "human",
        "content_type": ["text"],
    }
    row.update(overrides)
    return row


PAGES = {10: ("TO_1-1A-9", 4), 11: ("TO_1-1A-9", 5), 12: ("other_manual", 2)}


def test_only_queries_a_person_wrote_are_kept() -> None:
    """The failure §32.45 rules out.

    A query a model generated from a page's own text is lexical by construction: it decides
    the comparison in favour of the text arm before the experiment is run.
    """
    queries = [_row("q1"), _row("q2", query_generator="sdg")]
    qrels = [{"query_id": "q1", "corpus_id": 10, "score": 1}]

    selected, dropped = select_vidore_queries(
        queries, qrels, PAGES, frozenset({"TO_1-1A-9"}), subset="industrial"
    )

    assert [q.source["query_id"] for q in selected] == ["q1"]
    assert dropped["not_human_written"] == 1


def test_a_query_judged_against_a_document_outside_the_corpus_is_dropped_whole() -> None:
    """Trimming it instead would score the arms against fewer pages than the annotators
    judged relevant, and any arm that found the removed page would be marked wrong for
    being right."""
    queries = [_row("q1")]
    qrels = [
        {"query_id": "q1", "corpus_id": 10, "score": 1},
        {"query_id": "q1", "corpus_id": 12, "score": 2},
    ]

    selected, dropped = select_vidore_queries(
        queries, qrels, PAGES, frozenset({"TO_1-1A-9"}), subset="industrial"
    )

    assert selected == []
    assert dropped["relevance_outside_selection"] == 1


def test_a_page_label_is_the_page_a_reader_counts() -> None:
    """ViDoRe numbers a document's pages from zero and every other part of this corpus — the
    manifest, the renderer, the metric — counts from one. An off-by-one here labels the page
    before the answer."""
    queries = [_row("q1")]
    qrels = [
        {"query_id": "q1", "corpus_id": 10, "score": 1},
        {"query_id": "q1", "corpus_id": 11, "score": 2},
    ]

    selected, _ = select_vidore_queries(
        queries, qrels, PAGES, frozenset({"TO_1-1A-9"}), subset="industrial"
    )

    assert [(r.page, r.grade) for r in selected[0].relevant] == [(5, 1), (6, 2)]


def test_an_unjudged_query_is_not_scored_against_an_empty_answer() -> None:
    selected, dropped = select_vidore_queries(
        [_row("q1")], [], PAGES, frozenset({"TO_1-1A-9"}), subset="industrial"
    )

    assert selected == []
    assert dropped["no_relevant_page"] == 1


def test_a_query_in_another_language_belongs_to_another_half_of_the_corpus() -> None:
    """ViDoRe V3 ships French alongside English; the Arabic half comes from TyDi."""
    selected, _ = select_vidore_queries(
        [_row("q1", language="french")],
        [{"query_id": "q1", "corpus_id": 10, "score": 1}],
        PAGES,
        frozenset({"TO_1-1A-9"}),
        subset="industrial",
    )

    assert selected == []


# ------------------------------------------------------------------- what a query is ---


def test_the_evidence_kinds_are_the_ones_the_split_is_reported_on() -> None:
    """The table/figure versus prose split is where PixelRAG's reported gain lives, so these
    names are what the report groups by."""
    assert evidence_of(["Table", "chart"]) == ("chart", "table")
    assert evidence_of(["text", "n/a (text only)"]) == ("text",)


def test_an_unannotated_query_is_prose_rather_than_nothing() -> None:
    """`()` would drop the query out of both halves of the evidence split."""
    assert evidence_of(None) == ("text",)
    assert evidence_of([]) == ("text",)


def test_a_query_id_is_the_same_for_the_same_query() -> None:
    """The identifier is what the cached rankings and the report join on."""
    assert query_id("tydi-ar", "متى توحدت الإمارات؟") == query_id("tydi-ar", "متى توحدت الإمارات؟")
    assert query_id("tydi-ar", "a") != query_id("tydi-en", "a")


# --------------------------------------------------------------- what was measured ---


def _corpus() -> tuple[list[Document], list[Query]]:
    document = Document(
        id="doc",
        language="en",
        title="Doc",
        kind="book",
        pages=10,
        pdf="pdfs/doc.pdf",
        sha256="a" * 64,
        licence="CC BY 4.0",
    )
    query = Query(
        id="q1",
        language="en",
        text="what is the torque limit?",
        evidence=("table",),
        relevant=(Relevant(document="doc", page=5, grade=2),),
    )
    return [document], [query]


def test_the_fingerprint_is_of_the_corpus_rather_than_of_the_run() -> None:
    """A report names the corpus it was measured on. Two builds of the same documents and
    labels must therefore agree, or a re-run looks like a different corpus."""
    documents, queries = _corpus()
    other_documents, other_queries = _corpus()

    assert fingerprint([asdict(d) for d in documents], [asdict(q) for q in queries]) == fingerprint(
        [asdict(d) for d in other_documents], [asdict(q) for q in other_queries]
    )


def test_a_changed_label_is_a_changed_corpus() -> None:
    """The case the fingerprint exists to catch: same files, different ground truth."""
    documents, queries = _corpus()
    moved = [
        Query(
            id=queries[0].id,
            language=queries[0].language,
            text=queries[0].text,
            evidence=queries[0].evidence,
            relevant=(Relevant(document="doc", page=6, grade=2),),
        )
    ]
    stored = [asdict(d) for d in documents]

    assert fingerprint(stored, [asdict(q) for q in moved]) != fingerprint(
        stored, [asdict(q) for q in queries]
    )
