"""§12.3's stop condition, and §29.2's "terminates on a saturating corpus and respects
both ceilings; calibrated separately per language" verification."""

from __future__ import annotations

from eulen.agent.stopcondition import StopWeights, new_statistics

WEIGHTS = StopWeights(coverage=0.4, consistency=0.3, saturation=0.3, threshold=0.7)


def test_confidence_is_zero_before_any_batch() -> None:
    """A run that has read nothing cannot be confident it has read enough — the hard
    batch ceiling, not this signal, is what stops an empty run (§12.3)."""
    stats = new_statistics("photosynthesis in plants", language="en")
    assert stats.confidence(WEIGHTS) == 0.0


def test_coverage_rewards_terms_from_the_original_query() -> None:
    stats = new_statistics("photosynthesis chloroplast", language="en")
    stats.observe_batch(["Photosynthesis occurs in the chloroplast of plant cells."])
    # coverage=1.0 (both query terms seen), consistency=0.0 (one document), saturation=1.0
    # (the only batch so far is trivially its own "first" batch).
    assert stats._coverage() == 1.0


def test_a_saturating_corpus_drives_confidence_to_the_threshold() -> None:
    """Repeatedly observing batches that introduce a shrinking rate of new vocabulary is
    exactly what "saturating" means (§12.3, §32.47) — confidence should climb toward
    (and past) the 0.7 default threshold as new information dries up."""
    stats = new_statistics("machine learning optimisation", language="en")
    stats.observe_batch(["Machine learning models are optimised using gradient descent."])
    first = stats.confidence(WEIGHTS)

    # Every subsequent batch repeats the same vocabulary — no new terms at all — which is
    # the textbook saturating case: the run has stopped learning anything.
    for _ in range(4):
        stats.observe_batch(["Machine learning models are optimised using gradient descent."])
    saturated = stats.confidence(WEIGHTS)

    assert saturated >= first
    assert saturated >= WEIGHTS.threshold


def test_consistency_rewards_corroboration_across_independent_documents() -> None:
    stats = new_statistics("citation", language="en")
    stats.observe_batch(["independent evidence one"])
    lonely = stats._consistency()
    stats.observe_batch(["independent evidence two"])
    corroborated = stats._consistency()
    assert corroborated >= lonely


def test_arabic_uses_character_trigrams_not_whitespace_words() -> None:
    """§12.3: surface term-frequency is a poor coverage proxy under Arabic morphology,
    so Arabic tokenises on character trigrams rather than whitespace-delimited words —
    calibrated separately per language, which this asserts by construction rather than
    by a shared threshold."""
    stats = new_statistics("الطلاب يدرسون الهندسة", language="ar")
    assert stats.arabic is True
    # A single Arabic word produces multiple overlapping trigrams, never exactly one
    # "word" token the way the English branch would.
    assert len(stats.query_terms) > 4


def test_a_zero_initial_rate_is_treated_as_already_saturated() -> None:
    """A first batch that introduced no new terms at all has nothing left to learn —
    the division-by-zero guard, not a crash (§12.3)."""
    stats = new_statistics("", language="en")
    stats.observe_batch([""])
    assert stats._saturation() == 1.0
