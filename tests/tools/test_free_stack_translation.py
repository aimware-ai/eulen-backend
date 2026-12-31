"""§10.7's Arabic translation arm, run end to end over recorded provider and model responses.

`terms` asks the router's own instruction for English retrieval terms, `arm` asks the
English-reachable providers in those terms beside the campaign's recorded Arabic OpenAlex half,
`grade` grades only what the canonical grade file does not already hold, and `report` pairs the
arm against the campaign. Reproduction of the committed report is
`test_free_stack_reproduction.py`'s.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from config.base import AppSettings
from tests.tools.recorded import (
    CROSSREF_ITEM,
    CROSSREF_RETRACTED,
    RecordedModel,
    RecordedWeb,
    install,
)
from tools import free_stack_translation as translation
from tools.spend import DevelopmentSpend, recorder

TERMS = {
    "detected_language": "ar",
    "retrieval_terms": ["photosynthesis", " ", "chlorophyll", *[f"t{i}" for i in range(10)]],
    "retrieval_phrases": ["light reaction", "calvin cycle", "c4 plants", "stomata", "extra"],
}


async def _no_sleep(_seconds: float) -> None:
    """The backoff is real; waiting it out would only slow the test down."""


def _spend(settings: AppSettings) -> DevelopmentSpend:
    import httpx2

    from eulen.accounts.events.activity import Activity

    return recorder(settings, httpx2.AsyncClient(), Activity.PAPER_RETRIEVAL_COMPARISON)


def _grades_for(body: dict[str, Any]) -> str:
    import re

    prompt = body["messages"][0]["content"]
    shown = sorted({int(index) for index in re.findall(r"^\[(\d+)\]", prompt, re.M)})
    return json.dumps({"grades": [{"i": i, "g": 2} for i in shown]})


class TestAskingForTerms:
    async def test_terms_and_phrases_are_capped_and_cleaned(self, settings: AppSettings) -> None:
        model = RecordedModel(answer=lambda body: "Here: " + json.dumps(TERMS))
        spend = _spend(settings)

        asked = await translation.ask_terms(
            model.client(), settings, {"id": "ar-01", "text": "ما هو التمثيل الضوئي؟"}, spend
        )

        assert asked.attempts == 1
        assert asked.terms == ["photosynthesis", "chlorophyll", *[f"t{i}" for i in range(6)]]
        assert asked.phrases == ["light reaction", "calvin cycle", "c4 plants", "stomata"]
        assert asked.detected_language == "ar"
        # The router's own instruction is what the model was shown, with the question after it.
        prompt = model.requests[0]["messages"][0]["content"]
        assert prompt.rstrip().endswith("ما هو التمثيل الضوئي؟")
        assert spend.calls == 1

    async def test_every_answered_attempt_is_billed_even_when_it_does_not_parse(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        replies = iter(["no json at all", "{not: json}"])
        model = RecordedModel(answer=lambda body: next(replies), failures=1)
        spend = _spend(settings)

        asked = await translation.ask_terms(
            model.client(), settings, {"id": "ar-02", "text": "سؤال"}, spend
        )

        assert asked.attempts == 3
        assert asked.terms == []
        assert asked.detected_language is None
        assert asked.raw == "{not: json}"
        # The outage was never answered, so it is not billed; both replies were.
        assert spend.calls == 2

    async def test_a_non_string_language_is_not_reported(self, settings: AppSettings) -> None:
        model = RecordedModel(answer=lambda body: json.dumps({"detected_language": 7}))
        asked = await translation.ask_terms(
            model.client(), settings, {"id": "ar-03", "text": "سؤال"}, _spend(settings)
        )
        assert asked.attempts == 1
        assert asked.detected_language is None
        assert (asked.terms, asked.phrases) == ([], [])


class TestTheArm:
    def test_terms_then_arm_then_grade_then_report(
        self,
        settings: AppSettings,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        keyed = settings.model_copy(update={"springer_nature_api_key": "springer-recorded"})
        monkeypatch.setattr(translation, "load_settings", lambda: keyed)
        monkeypatch.setattr(translation, "RATES", dict.fromkeys(translation.RATES, 0.0))
        for name in ("TERMS_PATH", "RAW_PATH", "LAUNCH_PATH"):
            monkeypatch.setattr(translation, name, tmp_path / f"{name.lower()}.json")
        grades = tmp_path / "grades.jsonl"
        # The canonical grade file already holds the campaign's grades; the arm appends to it.
        grades.write_bytes(translation.GRADES_PATH.read_bytes())
        monkeypatch.setattr(translation, "GRADES_PATH", grades)

        def broken_doaj(request: Any) -> Any:
            import httpx2

            raise httpx2.ConnectError("down")

        def crossref_with_a_retraction(request: Any) -> Any:
            import httpx2

            items = [CROSSREF_RETRACTED, CROSSREF_ITEM]
            return httpx2.Response(200, json={"message": {"items": items}})

        web = RecordedWeb(
            extra={"doaj.org": broken_doaj, "api.crossref.org": crossref_with_a_retraction}
        )
        terms_model = RecordedModel(answer=lambda body: json.dumps(TERMS))
        install(monkeypatch, web, terms_model)

        assert translation.main(["terms"]) == 0

        stored = json.loads(translation.TERMS_PATH.read_text(encoding="utf-8"))
        assert stored["queries"] == stored["recovered"] == 50
        assert stored["spend"]["calls"] == 50

        assert translation.main(["arm"]) == 0

        lines = translation.RAW_PATH.read_text(encoding="utf-8").splitlines()
        assert json.loads(lines[0])["_set"] == "free-stack-translated-raw-v1"
        rows = [json.loads(line) for line in lines[1:]]
        assert len(rows) == 50
        first = rows[0]
        assert first["arm"] == "translated"
        # The Arabic translated plan: DOAJ and Crossref asked live, OpenAlex from the record.
        assert first["failures"] == {"doaj": "ProviderError"}
        assert {r.url.host for r in web.requests} == {"doaj.org", "api.crossref.org"}
        assert "openalex" in first["per_provider"]
        assert first["translated_terms"][:4] == TERMS["retrieval_phrases"][:4]
        # The English providers were asked in the router's terms, not in Arabic.
        crossref = next(r for r in web.requests if r.url.host == "api.crossref.org")
        assert "photosynthesis" in str(crossref.url)

        before = len(grades.read_text(encoding="utf-8").splitlines())
        grade_model = RecordedModel(answer=_grades_for)
        install(monkeypatch, web, grade_model)
        assert translation.main(["grade"]) == 0
        added = grades.read_text(encoding="utf-8").splitlines()[before:]
        assert added
        assert {json.loads(line)["grade"] for line in added} == {2}

        asked = len(grade_model.requests)
        assert translation.main(["grade"]) == 0
        assert len(grade_model.requests) == asked

        assert translation.main(["report"]) == 0
        report = json.loads(translation.LAUNCH_PATH.read_text(encoding="utf-8"))
        assert report["queries"] == 50
        assert report["provider_failures"] == {"doaj": 50}
        assert set(report["provider_positions_and_relevant"]) >= {"openalex", "crossref"}
