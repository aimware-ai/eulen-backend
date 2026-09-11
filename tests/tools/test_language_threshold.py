"""§33.1 item 8's threshold sweep — the arithmetic that decides the published threshold.

**The live DOAJ sample is exercised against a transport, not the network**: what is asserted
is the request it makes and how it scores what comes back. Everything else runs for real —
the sweep over the committed gold set, offline, exactly as `--doaj-pages 0` runs it.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx2
from pytest import MonkeyPatch

from eulen.knowledge.evaluation import gold as gold_set
from tools import language_threshold as lt


def _record(identifier: str, language: str, text: str) -> lt.Record:
    return lt.Record(identifier=identifier, language=language, text=text)


ARABIC = "نص عربي كامل عن الموضوع"
ENGLISH = "an entirely English abstract"
MIXED = "نص عربي with an English co-title"


class TestSweep:
    def test_an_english_record_admitted_as_arabic_is_a_false_positive(self) -> None:
        """The failure §10.7.1 documents upstream: English text carrying an Arabic flag."""
        records = (_record("e", "en", ENGLISH),)

        at_zero = lt.sweep(records)[0]

        assert at_zero.threshold == 0.0
        assert at_zero.false_positives == 1

    def test_a_genuine_arabic_record_dropped_is_a_false_negative(self) -> None:
        records = (_record("a", "ar", MIXED),)

        at_one = lt.sweep(records)[-1]

        assert at_one.threshold == 1.0
        assert at_one.false_negatives == 1

    def test_the_two_error_kinds_are_counted_separately(self) -> None:
        """§33.1 item 8 asks for one to be suppressed without the other appearing, so a
        single accuracy figure could hide exactly the trade it is asking about."""
        records = (_record("a", "ar", ARABIC), _record("e", "en", ENGLISH))

        outcome = lt.sweep(records)[50]

        assert outcome.false_positives == 0
        assert outcome.false_negatives == 0
        assert outcome.errors == 0


class TestCleanInterval:
    def test_separable_classes_yield_an_interval(self) -> None:
        records = (_record("a", "ar", ARABIC), _record("e", "en", ENGLISH))

        interval = lt.clean_interval(lt.sweep(records))

        assert interval is not None
        low, high = interval
        assert low > 0.0
        assert high == 1.0

    def test_inseparable_classes_yield_none(self) -> None:
        """An impostor scoring as high as a genuine record leaves no threshold with zero
        error, and that is a finding about the detector rather than a value to pick."""
        records = (_record("a", "ar", MIXED), _record("e", "en", ARABIC))

        assert lt.clean_interval(lt.sweep(records)) is None


def _doaj(pages: dict[int, list[dict[str, Any]]], seen: list[httpx2.Request]) -> httpx2.AsyncClient:
    """A DOAJ search endpoint answering from `pages`, recording what it was asked."""

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(
            200, json={"results": pages.get(int(request.url.params["page"]), [])}
        )

    return httpx2.AsyncClient(transport=httpx2.MockTransport(respond))


def _article(title: str, abstract: str | None) -> dict[str, Any]:
    return {"bibjson": {"title": title, "abstract": abstract}}


class TestDoajSample:
    async def test_it_asks_for_arabic_journals_page_by_page(self) -> None:
        seen: list[httpx2.Request] = []
        async with _doaj({}, seen) as client:
            await lt.doaj_sample(client, pages=2, page_size=7)

        assert [request.url.params["page"] for request in seen] == ["1", "2"]
        assert all(request.url.params["pageSize"] == "7" for request in seen)
        assert all(lt.DOAJ_ARABIC_JOURNALS in request.url.path for request in seen)

    async def test_each_record_is_scored_on_its_title_and_abstract(self) -> None:
        seen: list[httpx2.Request] = []
        pages = {
            1: [_article(ARABIC, None), _article("", ""), _article(ENGLISH, "abstract")],
            2: [_article("عنوان", ENGLISH)],
        }
        async with _doaj(pages, seen) as client:
            sample = await lt.doaj_sample(client, pages=2, page_size=50)

        # The empty record is skipped rather than scored as zero.
        assert sample["sampled"] == 3
        assert sample["ratios"][0] == 1.0
        assert sample["ratios"][1] == 0.0
        assert 0.0 < sample["ratios"][2] < 1.0


class TestReport:
    def test_the_doaj_block_counts_what_the_threshold_would_reject(self) -> None:
        records = (_record("a", "ar", ARABIC), _record("e", "en", ENGLISH))
        outcomes = lt.sweep(records)
        doaj = {"sampled": 4, "ratios": [1.0, 0.9, 0.1, 0.0]}

        payload = lt._report(records, outcomes, lt.clean_interval(outcomes), 0.25, doaj)

        block = payload["doaj_live_sample"]
        assert block["sampled"] == 4
        assert block["not_arabic_at_configured_threshold"] == 2
        assert block["share_not_arabic"] == 0.5

    def test_an_empty_live_sample_adds_no_block(self) -> None:
        records = (_record("a", "ar", ARABIC), _record("e", "en", ENGLISH))
        outcomes = lt.sweep(records)

        payload = lt._report(records, outcomes, None, 0.25, {"sampled": 0, "ratios": []})

        assert "doaj_live_sample" not in payload
        assert payload["clean_interval"] is None


def test_the_committed_gold_set_runs_offline_and_separates(tmp_path: Path) -> None:
    """`--doaj-pages 0` is the path CI can take: the whole sweep over the real gold set, with
    nothing on the network — and it must still separate the two classes at 0.25."""
    out = tmp_path / "threshold.json"

    status = lt.main(["--doaj-pages", "0", "--out", str(out)])

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert status == lt.EXIT_OK
    assert payload["corpus"]["arabic"] > 0
    assert payload["corpus"]["other"] > 0
    assert payload["at_configured_threshold"]["errors"] == 0
    assert "doaj_live_sample" not in payload


def test_a_live_sample_reaches_the_report(monkeypatch: MonkeyPatch) -> None:
    """The wiring between `--doaj-pages` and the report — the fetch itself is covered above."""
    asked: list[tuple[int, int]] = []

    async def sample(client: httpx2.AsyncClient, *, pages: int, page_size: int) -> dict[str, Any]:
        asked.append((pages, page_size))
        return {"sampled": 2, "ratios": [1.0, 0.0]}

    monkeypatch.setattr(lt, "doaj_sample", sample)

    status, payload = asyncio.run(
        lt.run(gold_set.default_directory(lt.REPOSITORY_ROOT), doaj_pages=3, page_size=9)
    )

    assert status == lt.EXIT_OK
    assert asked == [(3, 9)]
    assert payload["doaj_live_sample"]["not_arabic_at_configured_threshold"] == 1


def test_an_empty_gold_directory_is_unrunnable(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(lt, "corpus_records", lambda directory: ())

    status, payload = asyncio.run(lt.run(tmp_path, doaj_pages=0, page_size=50))

    assert status == lt.EXIT_UNRUNNABLE
    assert "No gold documents" in payload["error"]


def test_the_doaj_query_uses_the_iso_code_the_api_actually_matches() -> None:
    """**A regression test for a query that returned nothing and looked like data.**
    `bibjson.journal.language:Arabic` is accepted by DOAJ and returns zero results, so the
    live sample silently vanished from the report; the field holds ISO codes."""
    assert lt.DOAJ_ARABIC_JOURNALS == "bibjson.journal.language:AR"
