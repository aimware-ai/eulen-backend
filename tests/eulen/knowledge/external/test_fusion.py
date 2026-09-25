"""Reciprocal rank fusion and the merge of one work reported by several providers (§10.7).

What is held: position within each provider's own list is what scores, an unweighted provider
still contributes, the longest text is what survives a merge, a signal one provider did not
report never overwrites one another did, a retraction is sticky, and a non-finite score is
treated as no contribution.
"""

from __future__ import annotations

from eulen.knowledge.external.credibility import CredibilitySignals
from eulen.knowledge.external.fusion import RRF_K, fuse, score_of
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.models import DocumentKind


def _candidate(
    key: str, text: str = "abstract", *, signals: CredibilitySignals | None = None, url: str = ""
) -> ExternalCandidate:
    return ExternalCandidate(
        canonical_id=key,
        title=key,
        text=text,
        language="en",
        kind=DocumentKind.PAPER,
        url=url,
        signals=signals,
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


def test_a_merge_keeps_the_longest_text_and_every_reported_signal() -> None:
    sparse = _candidate(
        "doi:a",
        "short",
        signals=CredibilitySignals(doi="10.1/a", citation_count=None, year=2021),
        url="https://a.example/one",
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


def test_two_reported_counts_and_years_resolve_to_the_larger_and_the_earlier() -> None:
    left = _candidate("doi:a", "x" * 5, signals=CredibilitySignals(citation_count=3, year=2019))
    right = _candidate("doi:a", "x" * 9, signals=CredibilitySignals(citation_count=9, year=2020))

    [merged] = fuse({"one": (left,), "two": (right,)}, weights={})

    assert merged.signals is not None
    assert (merged.signals.citation_count, merged.signals.year) == (9, 2019)


def test_a_non_finite_score_counts_as_no_contribution() -> None:
    assert score_of(_candidate("doi:a")) == 0.0
    nan = _candidate("doi:b")
    object.__setattr__(nan, "score", float("nan"))
    assert score_of(nan) == 0.0
