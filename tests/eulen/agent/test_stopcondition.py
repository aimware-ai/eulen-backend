"""§12.3's stop condition, and §29.2's "terminates on a saturating corpus and respects
both ceilings; calibrated separately per language" verification — measured on evidence,
calibrated per language (F2 of the agentic-boundary audit).

The scenarios are the same for both languages (`stop_corpus`): that is what "calibrated
separately" has to mean to be checkable — two term units, one set of questions asked of
each.
"""

from __future__ import annotations

import pytest

from eulen.agent.stopcondition import (
    Evidence,
    RunTermStatistics,
    StopWeights,
    new_statistics,
    semantic_coverage,
    unit,
)
from eulen.agent.stopcondition import _terms as terms_of
from eulen.knowledge.text import query_language
from tests.eulen.agent.stop_corpus import AR, CORPORA, EN, Corpus

WEIGHTS = StopWeights(coverage=0.4, consistency=0.3, saturation=0.3, threshold=0.7, min_sources=3)


def _run(corpus: Corpus, *batches: tuple[Evidence, ...]) -> RunTermStatistics:
    statistics = new_statistics(corpus.query, language=corpus.language)
    for batch in batches:
        statistics.observe_batch(batch)
    return statistics


def test_confidence_is_zero_before_any_batch() -> None:
    for corpus in CORPORA:
        statistics = new_statistics(corpus.query, language=corpus.language)
        assert statistics.confidence(WEIGHTS) == 0.0
        assert not statistics.satisfied(WEIGHTS)


@pytest.mark.parametrize("corpus", CORPORA, ids=lambda corpus: corpus.language)
def test_evidence_unrelated_to_the_question_never_satisfies_a_run(corpus: Corpus) -> None:
    """The audit's measurement: two passages about something else scored consistency 1.00,
    because the instructions wrapped around every search result were the run's most
    corroborated vocabulary. Evidence is the passages' own words now, and unrelated words
    corroborate nothing about the question."""
    statistics = _run(corpus, corpus.elsewhere[:2], corpus.elsewhere[2:])

    assert statistics._coverage() == 0.0
    assert statistics._consistency() == 0.0
    assert statistics.confidence(WEIGHTS) < 0.05
    assert not statistics.satisfied(WEIGHTS)


@pytest.mark.parametrize("corpus", CORPORA, ids=lambda corpus: corpus.language)
def test_a_topic_read_until_it_repeats_satisfies_the_run_but_not_before(corpus: Corpus) -> None:
    topic = corpus.topic
    statistics = new_statistics(corpus.query, language=corpus.language)

    statistics.observe_batch(topic[:3])
    assert not statistics.satisfied(WEIGHTS)
    statistics.observe_batch(topic[3:5])
    assert not statistics.satisfied(WEIGHTS)
    statistics.observe_batch(topic[5:])

    assert statistics.satisfied(WEIGHTS)
    assert statistics.confidence(WEIGHTS) >= WEIGHTS.threshold


@pytest.mark.parametrize("corpus", CORPORA, ids=lambda corpus: corpus.language)
def test_a_batch_that_opens_a_new_subtopic_is_not_saturation(corpus: Corpus) -> None:
    """The audit's second measurement: a batch that introduced an entirely new topic read as
    0.80 saturated. New material keeps the new-term rate where it was."""
    statistics = _run(corpus, corpus.topic[:3], corpus.topic[3:5], corpus.adjacent)

    assert statistics._saturation() < 0.35
    assert not statistics.satisfied(WEIGHTS)


@pytest.mark.parametrize("corpus", CORPORA, ids=lambda corpus: corpus.language)
def test_one_source_read_twice_is_not_independent_corroboration(corpus: Corpus) -> None:
    only = corpus.topic[:1]
    statistics = _run(corpus, only, only)

    assert statistics.source_count == 1
    assert statistics._consistency() == 0.0
    assert not statistics.satisfied(WEIGHTS)


@pytest.mark.parametrize("corpus", CORPORA, ids=lambda corpus: corpus.language)
def test_two_passages_of_one_document_are_one_source(corpus: Corpus) -> None:
    split = (
        Evidence("same", corpus.topic[0].text),
        Evidence("same", corpus.topic[1].text),
    )
    statistics = _run(corpus, split)

    assert statistics.source_count == 1
    assert statistics._consistency() == 0.0


@pytest.mark.parametrize("corpus", CORPORA, ids=lambda corpus: corpus.language)
def test_a_run_is_not_judged_saturated_on_fewer_sources_or_batches_than_it_requires(
    corpus: Corpus,
) -> None:
    lenient = StopWeights(
        coverage=0.4, consistency=0.3, saturation=0.3, threshold=0.0, min_sources=4, min_batches=2
    )
    assert not _run(corpus, corpus.topic[:2], corpus.topic[2:3]).satisfied(lenient)
    assert _run(corpus, corpus.topic[:2], corpus.topic[2:4]).satisfied(lenient)
    assert not _run(corpus, corpus.topic[:5]).satisfied(lenient)


@pytest.mark.parametrize("corpus", CORPORA, ids=lambda corpus: corpus.language)
def test_a_batch_that_could_not_search_is_not_saturation(corpus: Corpus) -> None:
    """Budget exhaustion is no search, not "nothing new": the old statistic read the empty
    batch as a saturated one and stopped the run for being starved."""
    statistics = _run(corpus, corpus.topic[:3])
    before = statistics.confidence(WEIGHTS)

    statistics.observe_batch((), searched=False)
    statistics.observe_batch((), searched=False)

    assert statistics.confidence(WEIGHTS) == before
    assert len(statistics.rates) == 1
    assert not statistics.satisfied(WEIGHTS)


@pytest.mark.parametrize("corpus", CORPORA, ids=lambda corpus: corpus.language)
def test_a_batch_that_searched_and_found_only_what_was_known_is_a_zero_rate(
    corpus: Corpus,
) -> None:
    statistics = _run(corpus, corpus.topic[:3])

    statistics.observe_batch((), searched=True)

    assert statistics.rates[-1] == 0.0
    assert statistics._saturation() == 1.0


@pytest.mark.parametrize("corpus", CORPORA, ids=lambda corpus: corpus.language)
def test_a_run_rebuilt_from_its_stored_batches_is_the_run_it_was(corpus: Corpus) -> None:
    """Resumability's contract with this module: the statistic is a pure function of the
    batches in order, so replaying a checkpoint's evidence restores it exactly."""
    batches = (corpus.topic[:3], corpus.topic[3:5], corpus.adjacent)
    original = _run(corpus, *batches)
    replayed = _run(corpus, *batches)

    assert replayed.rates == original.rates
    assert replayed.seen_terms == original.seen_terms
    assert replayed.source_terms == original.source_terms
    assert replayed.confidence(WEIGHTS) == original.confidence(WEIGHTS)


def test_arabic_terms_are_light_stemmed_words_not_letter_runs() -> None:
    """The unit that replaced character trigrams: a word, not a run of letters. Trigrams were
    measured over-crediting unrelated Arabic text, because Arabic's frequent letter sequences
    recur across words that share no meaning (`tools/stop_calibration.py`)."""
    assert terms_of("أسباب الثورة", arabic=True) == ["اسباب", "ثوره"]


def test_arabic_inflectional_endings_collapse_to_one_term() -> None:
    assert terms_of("المعلمون", arabic=True) == terms_of("معلم", arabic=True)
    assert terms_of("كتابها", arabic=True) == terms_of("كتاب", arabic=True)
    assert terms_of("السؤال", arabic=True) == terms_of("سؤال", arabic=True)


def test_arabic_spelling_variants_and_the_definite_article_do_not_make_new_terms() -> None:
    assert terms_of("الثورة", arabic=True) == terms_of("ثورة", arabic=True)
    assert terms_of("أسباب", arabic=True) == terms_of("اسباب", arabic=True)
    assert terms_of("والثورة", arabic=True) == terms_of("ثورة", arabic=True)


def test_arabic_function_words_and_diacritics_are_not_terms() -> None:
    assert terms_of("على التي هذا", arabic=True) == []
    assert terms_of("ثَوْرَة", arabic=True) == terms_of("ثورة", arabic=True)


def test_english_terms_are_words_without_stopwords() -> None:
    assert terms_of("The causes of the French Revolution", arabic=False) == [
        "causes",
        "french",
        "revolution",
    ]


def test_each_language_is_scored_in_its_own_unit() -> None:
    assert new_statistics(EN.query, language="en").arabic is False
    assert new_statistics(AR.query, language="ar").arabic is True
    # No declared language: the question's own script decides.
    assert new_statistics(AR.query, language=None).arabic is True
    assert new_statistics(EN.query, language=None).arabic is False


@pytest.mark.parametrize(
    "query,preference,expected",
    [
        (EN.query, "ar", "en"),
        (AR.query, "en", "ar"),
        ("mitosis", "ar", "en"),
        ("الخلية", "en", "ar"),
        ("How does the Arabic word الخلية describe a biological cell?", "ar", "en"),
        ("2026", "ar", "ar"),
        ("2026", "en", "en"),
    ],
)
def test_query_language_is_independent_of_interface_preference(
    query: str,
    preference: str,
    expected: str,
) -> None:
    detected = query_language(query, fallback=preference)
    assert detected == expected
    assert new_statistics(query, language=detected).arabic == (expected == "ar")


SEMANTIC = StopWeights(
    coverage=0.4,
    consistency=0.3,
    saturation=0.3,
    threshold=0.5,
    min_sources=1,
    min_batches=1,
    semantic=True,
)


def test_semantic_coverage_is_the_mean_of_a_runs_best_sources() -> None:
    assert semantic_coverage((1.0, 0.0), ((1.0, 0.0), (0.0, 1.0), (1.0, 0.0)), 3) == pytest.approx(
        2 / 3
    )
    # A partially measured source set cannot earn semantic coverage.
    assert semantic_coverage((1.0, 0.0), ((0.0, 1.0),), 3) == 0.0
    assert semantic_coverage((), ((1.0,),), 1) == 0.0
    assert semantic_coverage((1.0, 0.0), (), 1) == 0.0
    assert semantic_coverage((1.0, 0.0), ((1.0, 0.0),), 3) == 0.0
    assert semantic_coverage((1.0, 0.0), ((-1.0, 0.0),), 1) == 0.0


@pytest.mark.parametrize("bad", [(), (0.0,), (float("nan"),), (float("inf"),)])
def test_invalid_vectors_cannot_become_stopping_evidence(bad: tuple[float, ...]) -> None:
    with pytest.raises(ValueError):
        unit(bad)


@pytest.mark.parametrize("missing", [None, float("nan"), float("inf"), -0.1, 1.1])
def test_failed_semantic_measurement_invalidates_the_previous_score(missing: float | None) -> None:
    statistics = new_statistics("mitosis", language="en")
    evidence = (Evidence(source="a", text="mitosis mitosis"),)
    statistics.observe_batch(evidence, coverage=1.0)
    statistics.observe_batch(evidence, coverage=1.0)
    assert statistics.satisfied(SEMANTIC)

    statistics.observe_batch(evidence, coverage=missing)

    assert statistics.semantic_coverage is None
    assert not statistics.satisfied(SEMANTIC)


def test_source_counts_alone_cannot_manufacture_lexical_agreement() -> None:
    statistics = new_statistics("AI", language="en")
    evidence = tuple(
        Evidence(source=str(index), text="artificial intelligence machine learning")
        for index in range(3)
    )
    statistics.observe_batch(evidence, coverage=1.0)
    statistics.observe_batch(evidence, coverage=1.0)

    assert statistics.components()[1] == 0.0
    # The genuinely measured semantic signal can still provide a useful early stop.
    assert statistics.satisfied(SEMANTIC)


def test_a_supplied_coverage_replaces_the_lexical_one() -> None:
    statistics = new_statistics("a question about mitosis", language="en")
    statistics.observe_batch((Evidence(source="a", text="unrelated words entirely"),))
    assert statistics.components()[0] == 0.0
    statistics.observe_batch(
        (Evidence(source="b", text="unrelated words entirely"),), coverage=0.75
    )
    assert statistics.components()[0] == 0.75


def test_a_semantic_calibration_refuses_to_stop_a_run_it_cannot_measure() -> None:
    """The fallback: no coverage means no stop, because the threshold was calibrated for the
    coverage term and not for the term statistics it would otherwise fall back to."""
    measured = new_statistics("a question about mitosis", language="en")
    unmeasured = new_statistics("a question about mitosis", language="en")
    for statistics in (measured, unmeasured):
        statistics.observe_batch((Evidence(source="a", text="mitosis mitosis mitosis"),))
    unmeasured.observe_batch((Evidence(source="b", text="mitosis mitosis mitosis"),))
    assert not unmeasured.satisfied(SEMANTIC)
    measured.observe_batch((Evidence(source="b", text="mitosis mitosis mitosis"),), coverage=1.0)
    assert measured.satisfied(SEMANTIC)


def test_a_supplied_coverage_is_the_coverage_term_whoever_asked_for_it() -> None:
    """The caller decides whether the coverage is semantic; `semantic` weights then add the one
    thing on top of it — that a run which never supplied one is never judged satisfied."""
    statistics = new_statistics("mitosis", language="en")
    statistics.observe_batch((Evidence(source="a", text="mitosis mitosis"),), coverage=0.9)
    assert statistics.components()[0] == 0.9
    assert (
        statistics.confidence(
            StopWeights(coverage=0.4, consistency=0.3, saturation=0.3, threshold=0.5, min_sources=1)
        )
        >= 0.4 * 0.9
    )
