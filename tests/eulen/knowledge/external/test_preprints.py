"""Which sources are preprints (§22.4, §10.7).

The academic rung describes its whole result set as "peer-reviewed or preprint literature",
which is true of the set and of no particular passage in it. `preprints` decides which sources are
a preprint server's deposit; `sources.preprint_disclosure` is what the model is then told, and is
tested with `disclosure_for` in `tests/eulen/knowledge/test_sources.py`.

**Everything here is offline and free**, which is the point of testing the two rungs on their own:
`is_preprint` must answer from an identifier alone, because the reference-manager import path calls
it with nothing but a DOI in hand and because it is the safe answer whenever a registrant cannot be
reached. A test that needed a network to decide a venue would be testing the network.

**The precedence cases are the load-bearing ones.** SSRN files its deposits `journal-article` and
arXiv registers at DataCite as `Text`/`Article`, so a rule that let the record rung decide alone
would strip the preprint label from both of the largest preprint servers. Each is asserted here
with the registrant's real type, not a convenient one. The numbers these rules encode, for anyone
changing them: over the registrants' whole output under each prefix, sixteen of the listed Crossref
prefixes are 100% `posted-content`, Research Square 99.58%, Authorea 99.87%, and SSRN 83.92%
`posted-content` against 16.08% `journal-article` in its own "SSRN Electronic Journal" container.
On a 300-work sample of OpenAlex DOI-bearing preprints the venue rung reached 218/259
registrant-confirmed preprints (84.17%); with the record rung, 259/259. OpenAlex's own type
mistypes 13.7% of that sample and is not ground truth — Cold Spring Harbor *journal* articles
under `10.1101/`, OSF project registrations, AgEcon texts, Nature and APS articles — and both
rungs must leave those with the generic label rather than pick them up.
"""

from __future__ import annotations

import pytest

from eulen.knowledge.external import preprints


@pytest.mark.parametrize(
    "canonical_id",
    [
        "arxiv:2103.01234",
        "doi:10.48550/arxiv.2312.03607",  # arXiv
        "doi:10.2139/ssrn.1234567",  # SSRN
        "doi:10.21203/rs.3.rs-1234567/v1",  # Research Square
        "doi:10.20944/preprints202401.0001.v1",  # Preprints.org
        "doi:10.26434/chemrxiv-2024-abcde",  # ChemRxiv
        "doi:10.31223/x5abcd",  # EarthArXiv
        "doi:10.31219/osf.io/abcde",  # OSF Preprints
        "doi:10.36227/techrxiv.12345678.v1",  # TechRxiv
        "doi:10.1101/2024.03.01.123456",  # bioRxiv / medRxiv, dated
        "doi:10.1101/006098",  # bioRxiv, the first years' six digits (Crossref: posted-content)
        "doi:10.64898/2025.10.01.123456",  # bioRxiv / medRxiv since openRxiv took them over
        "doi:10.31234/osf.io/abcde",  # PsyArXiv
        "doi:10.31235/osf.io/abcde",  # SocArXiv
        "doi:10.35542/osf.io/abcde",  # EdArXiv
        "doi:10.31224/12345",  # engrXiv
        "doi:10.31730/osf.io/abcde",  # AfricArXiv
        "doi:10.31222/osf.io/abcde",  # MetaArXiv
        "doi:10.31228/osf.io/abcde",  # LawArXiv
        "doi:10.31237/osf.io/abcde",  # Center for Open Science
        "doi:10.31221/osf.io/abcde",  # Center for Open Science
        "doi:10.22541/au.171234567.12345678/v1",  # Authorea
    ],
)
def test_a_preprint_servers_deposit_is_a_preprint(canonical_id: str) -> None:
    assert preprints.is_preprint(canonical_id)


@pytest.mark.parametrize(
    "canonical_id",
    [
        "doi:10.1016/j.cell.2024.01.001",
        "doi:10.1038/s41586-024-00001-1",
        # Cold Spring Harbor registers its reviewed journals under the same prefix as bioRxiv
        # and medRxiv; only a deposit's DOI carries its posting date.
        "doi:10.1101/gr.123456.121",
        "doi:10.1101/cshperspect.a001234",
        "doi:10.1101/2024.03",
        # A Cold Spring Harbor book chapter is dotted digits, and neither of the two shapes a
        # deposit has; OpenAlex wrongly types the journal articles above as preprints, Crossref
        # (the registrant) says `journal-article`.
        "doi:10.1101/087969672.42.605",
        "doi:10.1101/gad.13.22.3027",
        "doi:10.1101/12345",
        "doi:10.1101/1234567",
        # Prefixes whose DOIs are mostly not preprints, measured on 2026-10-18: Zenodo 9.5%, the
        # Open Science Framework's project DOIs 71%, Qeios 4.4%, eLife 10.7%, figshare 1.1%.
        "doi:10.5281/zenodo.123456",
        "doi:10.17605/osf.io/abcde",
        "doi:10.32388/abcde",
        "doi:10.7554/elife.12345",
        "doi:10.6084/m9.figshare.123456",
        "openalex:w123456789",
        "pmid:12345678",
        "url:0123abcd",
        # A prefix is matched whole: a longer registrant code that starts with a listed one is
        # a different registrant.
        "doi:10.20944123/x",
        "doi:10.480000/x",
    ],
)
def test_anything_else_is_left_as_it_was(canonical_id: str) -> None:
    assert not preprints.is_preprint(canonical_id)


# --------------------------------------------------------------- record rung, positive


@pytest.mark.parametrize("declared", ["posted-content", "Posted-Content", "  posted-content  "])
def test_an_explicit_crossref_posted_content_is_an_assertion(declared: str) -> None:
    assert preprints.registrant_is_preprint(crossref_type=declared)


@pytest.mark.parametrize(
    "general,specific",
    [
        # Either field alone is an assertion. Zenodo sets only the general one and leaves
        # `resourceType` empty; a depositor may name the specific type alone.
        ("Preprint", None),
        ("PREPRINT", None),
        (None, "Preprint"),
        ("Text", "Preprint"),
        ("Preprint", "Article"),
    ],
)
def test_an_explicit_datacite_preprint_is_an_assertion(
    general: str | None, specific: str | None
) -> None:
    assert preprints.registrant_is_preprint(datacite_general=general, datacite_specific=specific)


# ----------------------------------------------------------- record rung, not an assertion


@pytest.mark.parametrize(
    "crossref_type,general,specific",
    [
        # Silence in every position: a registrant that could not be reached, or holds no
        # record at all. `False` here is "not an assertion", which is what the caller's
        # `is True` test then leaves alone — never a decision that the work is reviewed.
        (None, None, None),
        ("", "", ""),
        ("   ", "   ", None),
        # A registrant is entitled to answer "this is something else", and it does so for
        # the real type codes of SSRN's `journal-article` and arXiv's `Text`/`Article`.
        ("journal-article", None, None),
        ("text", "Text", "Article"),
        ("proceedings-article", "Text", "Conference Paper"),
    ],
)
def test_silence_and_any_other_answer_are_not_an_assertion(
    crossref_type: str | None, general: str | None, specific: str | None
) -> None:
    assert not preprints.registrant_is_preprint(
        crossref_type=crossref_type, datacite_general=general, datacite_specific=specific
    )


def test_an_explicit_assertion_is_not_cancelled_by_the_other_field() -> None:
    """`None` is *unconsulted* and a non-preprint type is *another answer*; neither outvotes.

    The contract is "any explicit assertion decides", never "the fields must agree" — the second
    reading would make a field a registrant left empty into a veto, which is the asymmetry the
    record rung is built on (an explicit preprint type is decisive *for*; its absence is not
    evidence *against*). A DOI is registered at exactly one registrant, so no caller here passes
    both sets at once (`preprint_resolution` asks Crossref first and DataCite only about the
    rest); these are the function's own shapes, asserted so neither reading survives a refactor.
    """
    assert preprints.registrant_is_preprint(
        crossref_type=None, datacite_general=preprints.DATACITE_PREPRINT
    )
    assert preprints.registrant_is_preprint(
        crossref_type=preprints.CROSSREF_POSTED_CONTENT, datacite_general=None
    )
    assert preprints.registrant_is_preprint(
        crossref_type=preprints.CROSSREF_POSTED_CONTENT, datacite_general="Dataset"
    )
    assert preprints.registrant_is_preprint(
        crossref_type="journal-article", datacite_general=preprints.DATACITE_PREPRINT
    )


# ------------------------------------------------------------------------ the precedence


@pytest.mark.parametrize(
    "canonical_id,crossref_type",
    [
        # SSRN files 16.08% of its output `journal-article`, in its own "SSRN Electronic
        # Journal" container. arXiv registers at DataCite as `Text`/`Article`, which arrives
        # here as a non-assertion in every position. Both are still preprints by venue.
        ("doi:10.2139/ssrn.4711723", "journal-article"),
        ("doi:10.48550/arxiv.2312.03607", "text"),
        ("arxiv:2103.01234", "text"),
    ],
)
def test_the_venue_rung_wins_where_the_registrant_says_something_else(
    canonical_id: str, crossref_type: str
) -> None:
    assert preprints.is_preprint(canonical_id)
    assert not preprints.registrant_is_preprint(crossref_type=crossref_type)


def test_the_record_rung_reaches_what_the_venue_rung_cannot() -> None:
    """A Zenodo preprint is named by DataCite alone, and a Zenodo dataset is refused by it.

    `10.5281` is a general repository — 9.5% of its DOIs are preprints — so the prefix cannot
    say which. This is the whole of the gap the record rung closes.
    """
    assert not preprints.is_preprint("doi:10.5281/zenodo.123456")
    assert preprints.registrant_is_preprint(datacite_general="Preprint")
    assert not preprints.registrant_is_preprint(
        datacite_general="Dataset", datacite_specific="Dataset"
    )


def test_copernicus_discussion_papers_are_named_by_the_type_and_not_the_subtype() -> None:
    """`10.5194` is a mixed prefix, and Crossref files these `posted-content`/`other`.

    A rule that waited for a `preprint` subtype would miss every one of them — and the subtype
    is not even among `/works`' 59 selectable fields.
    """
    assert not preprints.is_preprint("doi:10.5194/acp-2019-10")
    assert preprints.registrant_is_preprint(crossref_type=preprints.CROSSREF_POSTED_CONTENT)


def test_the_combined_rule_labels_only_what_one_of_the_two_rungs_asserts() -> None:
    """`is_preprint(id) or registrant_is_preprint(...)` — the precedence, end to end.

    One case per cell of the two-rung table: a venue preprint the registrant files as a journal
    article, a venue preprint the registrant is silent about, a registrant preprint under a mixed
    prefix the venue rung cannot read, and a reviewed work neither rung claims. Only the last
    keeps the generic label.
    """

    def labelled(canonical_id: str, **declared: str | None) -> bool:
        return preprints.is_preprint(canonical_id) or preprints.registrant_is_preprint(**declared)

    assert labelled("doi:10.2139/ssrn.4711723", crossref_type="journal-article")
    assert labelled("doi:10.22541/au.171234567.12345678/v1")
    assert labelled("doi:10.5281/zenodo.123456", datacite_general="Preprint")
    assert not labelled("doi:10.1101/gad.13.22.3027", crossref_type="journal-article")
