"""§33.1 item 6's two Exa measurements, run over recorded vendor responses.

`exa_websearch_arm` puts Exa on item 7's axis against Brave through item 7's own pipeline;
`exa_jordan_probe` is the exploratory Jordanian-domain probe. What these hold is the harness:
Exa is asked in the shape each docstring states, a failure is a recorded row rather than a
crash, spend is filed at Exa's own reported price, and neither writes a result URL to disk.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.events.activity import Activity
from eulen.knowledge.external.fetch import FetchLadder
from tests.tools.recorded import RecordedWeb, install
from tests.tools.test_websearch_provider import ScriptedRung, _brave
from tools import exa_jordan_probe as jordan
from tools import exa_websearch_arm as arm
from tools.spend import recorder
from tools.websearch_provider import Budget

ARABIC_TEXT = "البناء الضوئي عملية تحول فيها النباتات الطاقة الضوئية إلى طاقة كيميائية. " * 3


async def _no_wait(_seconds: float) -> None:
    """Pacing is real; the test need not sit through it."""


@pytest.fixture
def keyed(settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AppSettings:
    configured = settings.model_copy(
        update={
            "eval_exa_api_key": "exa-recorded",
            "eval_brave_api_key": "brave-recorded",
            "fetch_host_requests_per_minute": 60_000,
            "redis_url": None,
        }
    )
    for module in (arm, jordan):
        monkeypatch.setattr(module, "load_settings", lambda environment: configured)
        monkeypatch.setattr(module, "REPORT", tmp_path / f"{module.__name__}.json")
    monkeypatch.setattr(arm, "RAW", tmp_path / "raw.jsonl")
    monkeypatch.setattr(asyncio, "sleep", _no_wait)
    return configured


class TestExaAgainstBrave:
    def test_both_providers_are_scored_on_item_sevens_axis(
        self, keyed: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        rung = ScriptedRung()

        def ladder(**parts: Any) -> FetchLadder:
            built = FetchLadder(**parts, resolver=lambda host, port: ("93.184.216.34",))
            built._impersonating = rung  # type: ignore[assignment]
            return built

        monkeypatch.setattr(arm, "FetchLadder", ladder)

        def exa(request: httpx2.Request) -> httpx2.Response:
            body = json.loads(request.content)
            assert body["type"] == "fast"
            assert "language" not in body  # Exa's /search has nowhere to put it
            return httpx2.Response(
                200,
                json={
                    "results": [
                        {"url": "https://arabic.example/e", "title": "ar"},
                        {"url": "", "title": "no locator"},
                        {"url": "https://english.example/e"},
                    ]
                },
            )

        web = _brave(RecordedWeb(extra={"api.exa.ai": exa}))
        install(monkeypatch, web)

        assert arm.main(["--limit-queries", "1"]) == 0

        lines = (tmp_path / "raw.jsonl").read_text(encoding="utf-8").splitlines()
        header = json.loads(lines[0])
        assert header["_item"] == "§33.1 item 6, measurement S6"
        rows = [json.loads(line) for line in lines[1:]]
        assert {(row["provider"], row["arm"]) for row in rows} == {
            ("exa", arm.ARM),
            ("brave", arm.ARM),
        }
        assert all(url.startswith("sha256:") for row in rows for url in row["urls"])
        exa_rows = [row for row in rows if row["provider"] == "exa"]
        # The record without a locator is dropped at the client.
        assert {len(row["urls"]) for row in exa_rows} == {2}

        report = json.loads((tmp_path / "tools.exa_websearch_arm.json").read_text("utf-8"))
        assert report["raw_evidence"].endswith("/raw.jsonl")
        assert report["queries"] == 2
        assert report["provider_calls"] == 4
        arabic = report["summary"]["ar"]
        assert arabic["rung_yield"]["exa"] == 1.0
        assert arabic["language_match_at_3"]["exa"] == 0.5
        assert arabic["errors"] == {"exa": 0, "brave": 0}

    def test_both_keys_are_required(
        self, keyed: AppSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        unkeyed = keyed.model_copy(update={"eval_brave_api_key": None})
        monkeypatch.setattr(arm, "load_settings", lambda environment: unkeyed)
        assert arm.main([]) == 2

    def test_an_unmeasured_cell_reports_nothing_rather_than_zero(self) -> None:
        spend = recorder(
            load_settings(Environment.TEST),
            httpx2.AsyncClient(),
            Activity.PAPER_RETRIEVAL_COMPARISON,
        )
        report = arm.build_report(
            {}, [], [], started=datetime.now(UTC), budget=Budget(limit=0), spend=spend
        )
        assert report["summary"]["en"]["rung_yield"]["exa"] is None
        assert report["summary"]["ar"]["language_match_at_3"]["brave"] is None


class TestTheJordanProbe:
    def test_reachability_and_script_are_counted_not_graded(
        self, keyed: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(asyncio, "sleep", _no_wait)
        answered = 0

        def exa(request: httpx2.Request) -> httpx2.Response:
            nonlocal answered
            answered += 1
            body = json.loads(request.content)
            assert body["includeDomains"] == list(jordan.DOMAINS)
            if answered == 1:
                return httpx2.Response(429)
            if answered == 2:
                return httpx2.Response(200, json={"results": [], "costDollars": {"total": 0.005}})
            return httpx2.Response(
                200,
                json={
                    "results": [
                        {"url": "https://ju.edu.jo/a", "title": "t", "text": ARABIC_TEXT},
                        {"url": "https://doaj.org/b", "title": "Short"},
                        {"url": "no-scheme", "text": "English text " * 10},
                    ],
                    "costDollars": {"total": 0.005},
                },
            )

        install(monkeypatch, RecordedWeb(extra={"api.exa.ai": exa}))

        assert asyncio.run(jordan.run()) == 0

        report = json.loads((tmp_path / "tools.exa_jordan_probe.json").read_text("utf-8"))
        assert report["status"].startswith("EXPLORATORY")
        assert report["queries"] == 50
        assert report["errors"] == [{"id": "ar-01", "error": "HTTPStatusError"}]
        assert report["queries_with_at_least_one_result"] == 48
        assert report["results_too_short_to_measure"] == 48
        assert report["arabic_share_of_measurable_results"] == 0.5
        assert report["hosts_seen"] == {"doaj.org": 48, "ju.edu.jo": 48}
        # 49 answered calls at Exa's own price, one of which returned nothing.
        assert report["cost_measured_usd"] == round(49 * 0.005, 4)
        assert report["spend"]["vendor_calls"] == 49

    def test_no_key_is_unrunnable(
        self, keyed: AppSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        unkeyed = keyed.model_copy(update={"eval_exa_api_key": None})
        monkeypatch.setattr(jordan, "load_settings", lambda environment: unkeyed)
        assert asyncio.run(jordan.run()) == 2
