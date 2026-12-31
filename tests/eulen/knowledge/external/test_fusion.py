"""Reciprocal rank fusion and the merge of one work reported by several providers (§10.7).

What is held: position within each provider's own list is what scores, an unweighted provider
still contributes, the longest text is what survives a merge, a signal one provider did not
report never overwrites one another did, and a retraction is sticky.
"""

from __future__ import annotations

import pytest

from eulen.knowledge.external.credibility import CredibilitySignals
from eulen.knowledge.external.fusion import RRF_K, fuse, merge
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.models import DocumentKind


def _candidate(
    key: str,
    text: str = "abstract",
    *,
    signals: CredibilitySignals | None = None,
    url: str = "",
    registrant_preprint: bool | None = None,
) -> ExternalCandidate:
    return ExternalCandidate(
        canonical_id=key,
        title=key,
        text=text,
        language="en",
        kind=DocumentKind.PAPER,
        url=url,
        signals=signals,
        registrant_preprint=registrant_preprint,
    )


def test_nothing_ranked_is_nothing_fused() -> None:
    assert fuse({}, weights={}) == ()


def test_agreement_across_providers_outranks_a_single_first_place() -> None:
    fused = fuse(
        {
            "openalex": (_candidate("doi:a"), _candidate("doi:b")),
            "crossref": (_candidate("doi:b"),),
            "unweighted": (_candidate("doi:c"),),
        },
        weights={"openalex": 1.0, "crossref": 1.0},
    )

    assert [candidate.canonical_id for candidate in fused] == ["doi:b", "doi:a", "doi:c"]
    assert fused[0].score == 1.0 / (RRF_K + 1) + 1.0 / RRF_K
    # A provider nobody weighted still contributes, at 1.0.
    assert fused[2].score == 1.0 / RRF_K


def test_a_providers_own_repeat_scores_once_and_holds_no_position() -> None:
    """A provider that returns one work twice has made one claim about it, not two.

    Both halves matter and they are one rule: the repeat must not be counted as a second
    contribution (that is the provider corroborating itself, which the cross-provider sum exists
    to distinguish from agreement), and it must not occupy a position either — every work ranked
    below it was scored one place worse than its own list placed it, so one duplicate row
    demoted the rest of that provider's page. The fused result is therefore identical to the
    same list with the repeat removed, which is asserted rather than described.
    """
    repeated = fuse(
        {"openalex": (_candidate("doi:a"), _candidate("doi:a"), _candidate("doi:b"))},
        weights={},
    )
    distinct = fuse({"openalex": (_candidate("doi:a"), _candidate("doi:b"))}, weights={})

    assert [candidate.canonical_id for candidate in repeated] == ["doi:a", "doi:b"]
    assert [candidate.score for candidate in repeated] == [
        candidate.score for candidate in distinct
    ]


def test_a_repeat_within_one_list_still_merges_what_it_reported() -> None:
    """Only the score contribution is dropped, never the content.

    The same work reaches one list twice with two renderings often enough — a provider's own
    record and a variant of it — and the rule that the longest text survives is what keeps the
    span a student may be shown. De-duplicating the list before the merge would have thrown it
    away, which is why the two are separate loops in `fuse`.
    """
    short = _candidate("doi:a", "short", url="https://a.example/one")
    long = _candidate("doi:a", "a much longer abstract")

    [merged] = fuse({"openalex": (short, long)}, weights={})

    assert merged.text == "a much longer abstract"
    assert merged.url == "https://a.example/one"
    assert merged.score == 1.0 / RRF_K


def test_repeats_do_not_change_what_agreement_across_providers_is_worth() -> None:
    """The fix is about one provider's list, and must leave the cross-provider sum alone.

    Three providers returning one work is three independent systems agreeing and scores three
    times; one provider returning it three times is one system and scores once. Those are the two
    facts the fused score has to keep apart, and they are asserted together so that a change
    flattening either is a failure rather than a preference.
    """
    [agreed] = fuse(
        {
            "one": (_candidate("doi:a"),),
            "two": (_candidate("doi:a"),),
            "three": (_candidate("doi:a"),),
        },
        weights={},
    )
    [alone] = fuse({"one": (_candidate("doi:a"),) * 3}, weights={})

    assert agreed.score == 3.0 / RRF_K
    assert alone.score == 1.0 / RRF_K


def test_a_merge_keeps_the_longest_text_and_every_reported_signal() -> None:
    sparse = _candidate(
        "doi:a",
        "short",
        signals=CredibilitySignals(doi="10.1/a", citation_count=None, year=2021),
        url="https://a.example/one",
        registrant_preprint=True,
    )
    rich = _candidate(
        "doi:a",
        "a much longer abstract",
        signals=CredibilitySignals(
            doi=None, in_doaj=True, retracted=True, citation_count=7, year=None
        ),
    )
    unsignalled = _candidate("doi:a", "mid length text")

    [merged] = fuse(
        {"one": (sparse,), "two": (rich,), "three": (unsignalled,)},
        weights={},
    )

    assert merged.text == "a much longer abstract"
    assert merged.url == "https://a.example/one"
    assert merged.signals is not None
    assert (merged.signals.doi, merged.signals.in_doaj) == ("10.1/a", True)
    assert (merged.signals.citation_count, merged.signals.year) == (7, 2021)
    assert merged.signals.retracted is True
    assert merged.registrant_preprint is True


def test_a_merge_keeps_both_identifiers_where_two_providers_differ() -> None:
    """Either may be the only name a flag, or a later provider, knows the paper by."""
    merged = merge(
        _candidate(
            "doi:10.1/x", signals=CredibilitySignals(doi="10.1/x", external_ids={"pmid": "31"})
        ),
        _candidate(
            "doi:10.1/x", signals=CredibilitySignals(doi="10.1/x", external_ids={"pmid": "32"})
        ),
    )

    assert merged.signals is not None
    assert {*merged.signals.keys} == {"doi:10.1/x", "pmid:31", "pmid:32"}


@pytest.mark.parametrize("flagged_text", ["short", "much longer"])
def test_a_merge_keeps_the_identifier_that_was_flagged_as_the_works_own(flagged_text: str) -> None:
    """The sweep asks OpenAlex about that one (`CredibilityStore.oldest_retractions`)."""

    def told(identifier: str, text: str, *, retracted: bool) -> ExternalCandidate:
        ids = {"pmid": "31", "openalex": identifier}
        signals = CredibilitySignals(external_ids=ids, retracted=retracted)
        return _candidate("pmid:31", text, signals=signals)

    merged = merge(told("W1", flagged_text, retracted=True), told("W2", "longer", retracted=False))

    assert merged.signals is not None
    assert merged.signals.external_ids["openalex"] == "W1"


def test_two_reported_counts_and_years_resolve_to_the_larger_and_the_earlier() -> None:
    left = _candidate("doi:a", "x" * 5, signals=CredibilitySignals(citation_count=3, year=2019))
    right = _candidate("doi:a", "x" * 9, signals=CredibilitySignals(citation_count=9, year=2020))

    [merged] = fuse({"one": (left,), "two": (right,)}, weights={})

    assert merged.signals is not None
    assert (merged.signals.citation_count, merged.signals.year) == (9, 2019)
