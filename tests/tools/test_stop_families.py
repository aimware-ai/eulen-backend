"""Fast metadata identity checks; real pool collection belongs exclusively in CI."""

from __future__ import annotations

import pytest

from tools.stop_families import identities


def test_normalization_and_redirects_share_the_canonical_cross_language_subject() -> None:
    english = identities(
        ["old_title"],
        {
            "query": {
                "normalized": [{"from": "old_title", "to": "Old title"}],
                "redirects": [{"from": "Old title", "to": "New title"}],
                "pages": [
                    {
                        "title": "New title",
                        "pageid": 7,
                        "ns": 0,
                        "pageprops": {"wikibase_item": "Q937"},
                    }
                ],
            }
        },
    )
    arabic = identities(
        ["عنوان"],
        {
            "query": {
                "pages": [
                    {"title": "عنوان", "pageid": 8, "ns": 0, "pageprops": {"wikibase_item": "Q937"}}
                ],
            }
        },
    )
    assert english["old_title"]["wikidata_item"] == arabic["عنوان"]["wikidata_item"] == "Q937"


@pytest.mark.parametrize("qid", [None, "Q0", "Q-1", "not-an-item", True])
def test_missing_or_invalid_subjects_remain_unresolved(qid: object) -> None:
    result = identities(
        ["Title"],
        {
            "query": {
                "pages": [
                    {
                        "title": "Title",
                        "pageid": 7,
                        "ns": 0,
                        "pageprops": {"wikibase_item": qid},
                    }
                ]
            }
        },
    )
    assert result["Title"]["identity_state"] == "unresolved"
    assert result["Title"]["wikidata_item"] is None


@pytest.mark.parametrize("condition", ["missing", "invalid"])
def test_nonexistent_pages_cannot_contribute_an_identity(condition: str) -> None:
    result = identities(
        ["Title"],
        {
            "query": {
                "pages": [
                    {
                        "title": "Title",
                        "pageid": 7,
                        "ns": 0,
                        condition: True,
                        "pageprops": {"wikibase_item": "Q937"},
                    }
                ]
            }
        },
    )
    assert result["Title"]["identity_state"] == "unresolved"


def test_omitted_articles_are_not_silently_excluded() -> None:
    with pytest.raises(ValueError, match="Every requested article"):
        identities(["Title"], {"query": {"pages": []}})


def test_redirect_cycles_cannot_validate_a_family() -> None:
    with pytest.raises(ValueError, match="Cyclic"):
        identities(
            ["A"],
            {
                "query": {
                    "redirects": [{"from": "A", "to": "B"}, {"from": "B", "to": "A"}],
                    "pages": [],
                }
            },
        )


def test_partial_metadata_cannot_validate_the_pool() -> None:
    with pytest.raises(ValueError, match="Incomplete"):
        identities(["Title"], {"continue": {}, "query": {"pages": []}})
