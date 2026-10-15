"""Fast metadata identity checks; real pool collection belongs exclusively in CI."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx2
import pytest

from tools.stop_families import BATCH, identities, recover_metadata, request_metadata


def test_recovery_reuses_only_successful_identity_responses(tmp_path: Path) -> None:
    events = [
        {"event": "registration", "pool_sha256": "pool"},
        {
            "event": "metadata",
            "language": "ar",
            "status": 200,
            "request": {"titles": "Title"},
            "response": {
                "query": {
                    "pages": [
                        {
                            "title": "Title",
                            "pageid": 1,
                            "ns": 0,
                            "pageprops": {"wikibase_item": "Q1"},
                        }
                    ]
                }
            },
        },
        {
            "event": "metadata",
            "language": "en",
            "status": 429,
            "request": {"titles": "Other"},
            "response": None,
        },
    ]
    path = tmp_path / "metadata.jsonl"
    path.write_text("\n".join(json.dumps(event) for event in events))
    metadata, found = recover_metadata(path, "pool")
    assert len(metadata) == 2
    assert set(found) == {("ar", "Title")}
    with pytest.raises(ValueError, match="exact question pool"):
        recover_metadata(path, "different")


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


async def test_a_full_batch_of_long_arabic_titles_travels_in_the_body() -> None:
    # Fifty percent-encoded Arabic titles overflowed Wikimedia's URL limit (HTTP 414).
    titles = [f"مقالة طويلة {index}" * 8 for index in range(BATCH)]
    params = {"action": "query", "format": "json", "titles": "|".join(titles)}
    seen: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"query": {"pages": []}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(answer)) as client:
        response = await request_metadata(client, "ar", params)

    [request] = seen
    assert response.status_code == 200
    assert request.method == "POST"
    assert str(request.url) == "https://ar.wikipedia.org/w/api.php"
    form = parse_qs(request.content.decode("ascii"))
    assert form["titles"] == ["|".join(titles)]
    assert form["action"] == ["query"]
