"""Fast metadata identity checks; real pool collection belongs exclusively in CI."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx2
import pytest

from tools import stop_families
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


def test_metadata_that_is_not_formatversion_2_is_refused() -> None:
    with pytest.raises(ValueError, match="formatversion=2"):
        identities(["Title"], {"query": {"pages": {"1": {}}}})


def test_an_alias_with_two_destinations_is_refused() -> None:
    with pytest.raises(ValueError, match="conflicting identities"):
        identities(
            ["A"],
            {
                "query": {
                    "normalized": [{"from": "A", "to": "B"}],
                    "redirects": [{"from": "A", "to": "C"}],
                    "pages": [],
                }
            },
        )


def test_duplicate_pages_make_an_identity_ambiguous() -> None:
    page = {"title": "A", "pageid": 1, "ns": 0, "pageprops": {"wikibase_item": "Q1"}}
    with pytest.raises(ValueError, match="Duplicate page titles"):
        identities(["A"], {"query": {"pages": [page, page]}})


def _prior(tmp_path: Path, digest: str, *metadata: dict[str, object]) -> Path:
    path = tmp_path / "prior.jsonl"
    events = [{"event": "registration", "pool_sha256": digest}, *metadata]
    path.write_text("\n".join(json.dumps(event) for event in events), encoding="utf-8")
    return path


def _page(title: str, qid: str | None, pageid: int = 1) -> dict[str, object]:
    return {"title": title, "pageid": pageid, "ns": 0, "pageprops": {"wikibase_item": qid}}


def test_prior_metadata_in_an_unregistered_language_is_refused(tmp_path: Path) -> None:
    prior = _prior(
        tmp_path,
        "pool",
        {
            "event": "metadata",
            "language": "fr",
            "status": 200,
            "request": {"titles": "A"},
            "response": {"query": {"pages": [_page("A", "Q1")]}},
        },
    )
    with pytest.raises(ValueError, match="unregistered language"):
        recover_metadata(prior, "pool")


def test_prior_metadata_that_disagrees_with_itself_needs_review(tmp_path: Path) -> None:
    answers = [
        {
            "event": "metadata",
            "language": "en",
            "status": 200,
            "request": {"titles": "A"},
            "response": {"query": {"pages": [_page("A", qid)]}},
        }
        for qid in ("Q1", "Q2")
    ]
    with pytest.raises(ValueError, match="Conflicting historical"):
        recover_metadata(_prior(tmp_path, "pool", *answers), "pool")


# ------------------------------------------------------------------- resolve, end to end ---

SHA = "a" * 40


class _Wikipedia:
    """MediaWiki's page-metadata API for a fixed set of articles. Requests reach it through
    the tool's own request builder, so every batch travels as the production POST does."""

    def __init__(self, subjects: dict[tuple[str, str], str | None]) -> None:
        self.subjects = subjects
        self.batches: list[tuple[str, list[str]]] = []
        self.failures: list[httpx2.Response] = []

    def answer(self, request: httpx2.Request) -> httpx2.Response:
        if self.failures:
            return self.failures.pop(0)
        language = request.url.host.split(".")[0]
        form = parse_qs(request.content.decode("ascii"))
        assert form["formatversion"] == ["2"]
        assert form["redirects"] == ["1"]
        titles = form["titles"][0].split("|")
        self.batches.append((language, titles))
        pages = [
            _page(title, self.subjects[(language, title)], pageid=index + 1)
            for index, title in enumerate(titles)
        ]
        return httpx2.Response(200, json={"batchcomplete": True, "query": {"pages": pages}})


def _pool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rows: list[dict[str, str]]
) -> tuple[Path, str]:
    pool = tmp_path / "questions.jsonl"
    text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    pool.write_text(text, encoding="utf-8")
    digest = hashlib.sha256(pool.read_bytes()).hexdigest()
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["language"]] = counts.get(row["language"], 0) + 1
    record = tmp_path / "record.json"
    record.write_text(json.dumps({"pool_sha256": digest, "questions": counts}), encoding="utf-8")
    monkeypatch.setattr(stop_families, "POOL_RECORD", record)
    return pool, digest


def _serve(monkeypatch: pytest.MonkeyPatch, wikipedia: _Wikipedia) -> list[float]:
    """Route the tool's page-metadata requests to `wikipedia`; record, but skip, its pauses."""
    real = stop_families.request_metadata
    pauses: list[float] = []

    async def through_mock(
        _client: httpx2.AsyncClient, language: str, params: dict[str, str]
    ) -> httpx2.Response:
        transport = httpx2.MockTransport(wikipedia.answer)
        async with httpx2.AsyncClient(transport=transport) as client:
            return await real(client, language, params)

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(stop_families, "request_metadata", through_mock)
    monkeypatch.setattr(asyncio, "sleep", pause)
    return pauses


def _row(identifier: str, language: str, title: str) -> dict[str, str]:
    return {"id": identifier, "language": language, "family_hint": f"wikipedia:{language}:{title}"}


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def test_resolution_batches_every_title_and_keeps_shared_subjects_together(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    english = [f"Article {index:02d}" for index in range(BATCH + 1)]
    rows = [_row(f"en-{index}", "en", title) for index, title in enumerate(english)]
    rows += [_row("ar-0", "ar", "خلية"), _row("ar-1", "ar", "مفقود"), _row("ar-2", "ar", "خلية")]
    pool, digest = _pool(monkeypatch, tmp_path, rows)
    subjects: dict[tuple[str, str], str | None] = {
        ("en", title): f"Q{index + 10}" for index, title in enumerate(english)
    }
    subjects[("en", "Article 00")] = "Q7"  # the same subject as the Arabic article
    subjects[("ar", "خلية")] = "Q7"
    subjects[("ar", "مفقود")] = None
    wikipedia = _Wikipedia(subjects)
    pauses = _serve(monkeypatch, wikipedia)
    destination = tmp_path / "families"

    await stop_families.resolve(pool, destination, SHA)

    # Arabic first, then English in two batches; each distinct title is asked for once.
    assert [(language, len(titles)) for language, titles in wikipedia.batches] == [
        ("ar", 2),
        ("en", BATCH),
        ("en", 1),
    ]
    assert pauses == [1, 1, 1]
    found = {row["id"]: row for row in _lines(destination / "identities.jsonl")}
    assert found["ar-0"]["wikidata_item"] == found["en-0"]["wikidata_item"] == "Q7"
    assert found["ar-2"]["wikidata_item"] == "Q7"
    assert found["ar-1"]["identity_state"] == "unresolved"
    assert all(row["split"] == "unassigned" for row in found.values())
    summary = json.loads((destination / "summary.json").read_text(encoding="utf-8"))
    assert summary["pool_sha256"] == digest
    assert summary["identity_states"] == {"resolved": len(rows) - 1, "unresolved": 1}
    assert summary["distinct_wikidata_subjects"] == BATCH + 1
    assert summary["cross_language_subjects"] == 1
    events = _lines(destination / "metadata.jsonl")
    [registration] = [event for event in events if event["event"] == "registration"]
    assert registration["sha"] == SHA
    assert registration["article_titles"] == {"ar": 2, "en": BATCH + 1}


async def test_a_throttled_batch_waits_as_asked_and_is_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pool, _ = _pool(monkeypatch, tmp_path, [_row("ar-0", "ar", "أ"), _row("en-0", "en", "A")])
    wikipedia = _Wikipedia({("ar", "أ"): "Q1", ("en", "A"): "Q2"})
    wikipedia.failures = [
        httpx2.Response(
            429, headers={"Retry-After": "12"}, json={"error": {"code": "ratelimited"}}
        ),
        httpx2.Response(502, text="<html>bad gateway</html>"),
    ]
    pauses = _serve(monkeypatch, wikipedia)

    await stop_families.resolve(pool, tmp_path / "families", SHA)

    # The source's own Retry-After when it is longer than the backoff; the backoff otherwise.
    assert pauses[:2] == [12, 10]
    events = _lines(tmp_path / "families" / "metadata.jsonl")
    attempts = [event for event in events if event["event"] == "metadata"]
    assert [(event["status"], event["attempt"]) for event in attempts] == [
        (429, 0),
        (502, 1),
        (200, 2),
        (200, 0),
    ]
    assert attempts[1]["response"] is None


async def test_a_batch_that_never_succeeds_stops_with_its_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pool, _ = _pool(monkeypatch, tmp_path, [_row("ar-0", "ar", "أ"), _row("en-0", "en", "A")])
    wikipedia = _Wikipedia({})
    wikipedia.failures = [
        httpx2.Response(200, json={"error": {"code": "maxlag"}}) for _ in range(3)
    ]
    _serve(monkeypatch, wikipedia)
    with pytest.raises(ValueError, match=r"HTTP 200, API code maxlag"):
        await stop_families.resolve(pool, tmp_path / "families", SHA)


async def test_a_cooldown_beyond_a_minute_is_left_for_a_later_collection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pool, _ = _pool(monkeypatch, tmp_path, [_row("ar-0", "ar", "أ"), _row("en-0", "en", "A")])
    wikipedia = _Wikipedia({})
    wikipedia.failures = [httpx2.Response(503, headers={"Retry-After": "120"})]
    _serve(monkeypatch, wikipedia)
    with pytest.raises(ValueError, match="longer cooldown"):
        await stop_families.resolve(pool, tmp_path / "families", SHA)


async def test_prior_answers_are_reused_and_only_the_rest_is_asked_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pool, digest = _pool(
        monkeypatch,
        tmp_path,
        [_row("ar-0", "ar", "أ"), _row("en-0", "en", "A"), _row("en-1", "en", "B")],
    )
    prior = _prior(
        tmp_path,
        digest,
        {
            "event": "metadata",
            "language": "en",
            "status": 200,
            "request": {"titles": "A"},
            "response": {"query": {"pages": [_page("A", "Q5")]}},
        },
        {
            "event": "metadata",
            "language": "ar",
            "status": 200,
            "request": {"titles": "أ"},
            "response": {"query": {"pages": [_page("أ", "Q6")]}},
        },
    )
    wikipedia = _Wikipedia({("en", "B"): "Q8"})
    _serve(monkeypatch, wikipedia)

    await stop_families.resolve(pool, tmp_path / "families", SHA, prior)

    assert wikipedia.batches == [("en", ["B"])]
    events = _lines(tmp_path / "families" / "metadata.jsonl")
    assert len([event for event in events if "reused_from_sha256" in event]) == 2
    found = {
        row["id"]: row["wikidata_item"]
        for row in _lines(tmp_path / "families" / "identities.jsonl")
    }
    assert found == {"ar-0": "Q6", "en-0": "Q5", "en-1": "Q8"}


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([_row("x", "fr", "A")], "unique original IDs"),
        ([_row("x", "en", "A"), _row("x", "ar", "أ")], "unique original IDs"),
        ([{"id": "x", "language": "en", "family_hint": "wikipedia:ar:A"}], "original language"),
        ([_row("x", "en", "A|B")], "Invalid article titles"),
        ([_row("x", "en", " ")], "Invalid article titles"),
    ],
)
async def test_an_invalid_pool_row_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    rows: list[dict[str, str]],
    message: str,
) -> None:
    pool, _ = _pool(monkeypatch, tmp_path, rows)
    wikipedia = _Wikipedia({})
    _serve(monkeypatch, wikipedia)
    with pytest.raises(ValueError, match=message):
        await stop_families.resolve(pool, tmp_path / "families", SHA)
    assert wikipedia.batches == []


async def test_a_pool_other_than_the_collected_one_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pool, _ = _pool(monkeypatch, tmp_path, [_row("en-0", "en", "A"), _row("ar-0", "ar", "أ")])
    pool.write_text(pool.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="collected human question pool"):
        await stop_families.resolve(pool, tmp_path / "families", SHA)


async def test_a_pool_whose_counts_differ_from_its_collection_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = [_row("en-0", "en", "A"), _row("ar-0", "ar", "أ")]
    pool, digest = _pool(monkeypatch, tmp_path, rows)
    stop_families.POOL_RECORD.write_text(
        json.dumps({"pool_sha256": digest, "questions": {"en": 2, "ar": 1}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="every original question"):
        await stop_families.resolve(pool, tmp_path / "families", SHA)


async def test_resolution_without_its_commit_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="scoped GitHub Actions"):
        await stop_families.resolve(tmp_path / "pool.jsonl", tmp_path / "families", "")


def test_the_command_line_passes_the_commit_and_prior_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[object, ...]] = []

    async def record(*args: object) -> None:
        seen.append(args)

    monkeypatch.setattr(stop_families, "resolve", record)
    monkeypatch.setattr(
        "sys.argv",
        [
            "stop_families",
            "--pool",
            "p.jsonl",
            "--out",
            "o",
            "--prior-metadata",
            "m.jsonl",
            "--sha",
            SHA,
        ],
    )
    stop_families.main()
    assert seen == [(Path("p.jsonl"), Path("o"), SHA, Path("m.jsonl"))]
