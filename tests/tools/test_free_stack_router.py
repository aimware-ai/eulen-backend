"""The router, measured through the path production runs it on (C4).

`tools.free_stack_router` puts each query through `TurnRunner.prepare` and then the router's
`classify` inside a `MeteredInference.turn` — real Postgres, real Redis, real admission and
metering, with only the inference provider answering from a recording (`product_path.py`). What
these tests hold it to is the claim the tuning campaign could not make: that the call the router's
decisions come from is the shipping call — region A in front, the instruction appended, the schema
in `response_format`, the internal reasoning rung, charged to a real turn.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from config.base import AppSettings
from eulen.inference import structured
from eulen.knowledge import routing
from eulen.services import skills
from tests.tools.product_path import Provider, harness_settings, recorded_route
from tools import free_stack_data as data
from tools import free_stack_router as router
from tools.free_stack_v2 import load_decisions


@pytest.fixture
def settings(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AppSettings:
    configured = harness_settings(api_settings)
    monkeypatch.setattr(router, "load_settings", lambda environment: configured)
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    monkeypatch.setattr(data, "SCRATCH", tmp_path / "v2" / "scratch")
    return configured


def decided() -> list[dict[str, Any]]:
    return [
        e
        for e in data.load_events(data.router_path(data.Split.HELD_OUT))
        if e["kind"] == "decision"
    ]


def provider(**overrides: object) -> Provider:
    supplied = Provider(needs_retrieval=True)
    supplied.routing = routing.RoutingDecision(
        needs_retrieval=True,
        detected_language="ar",
        retrieval_terms=["photosynthesis", "chlorophyll"],
        retrieval_phrases=["light reactions"],
        scope_hint="plant biology",
    ).model_copy(update=overrides)
    return supplied


def test_each_query_is_classified_by_the_shipping_call_and_its_decision_recorded(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    supplied = provider()
    recorded_route(monkeypatch, supplied.respond)

    assert router.main(["--split", "heldout", "--limit-queries", "1", "--network", "test"]) == 0

    events = decided()
    assert [e["query_id"] for e in events] == ["ho-en-001", "ho-ar-001"]
    english = events[0]
    assert english["decision"]["retrieval_terms"] == ["photosynthesis", "chlorophyll"]
    assert english["decision"]["retrieval_phrases"] == ["light reactions"]
    assert english["decision"]["scope_hint"] == "plant biology"
    assert english["degraded"] is False
    assert english["escalation"] is True
    assert english["model"] == settings.inference_model
    assert english["path"].endswith("Router.classify")
    assert isinstance(english["latency_ms"], int) and english["latency_ms"] >= 0


def test_the_call_carries_region_a_the_appended_instruction_and_the_router_purpose(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the ad hoc measurement lacked: the system prompt in front, and the router's own
    instruction — not a prompt of the harness's — as the trailing message."""
    supplied = provider()
    recorded_route(monkeypatch, supplied.respond)

    router.main(["--split", "heldout", "--limit-queries", "1", "--network", "test"])

    bodies = supplied.bodies("router")
    assert len(bodies) == 2
    for body in bodies:
        roles = [message["role"] for message in body["messages"]]
        assert roles[0] == "system"
        assert roles[-1] == "user"
        # The instruction is the last message but one: JSON-object mode appends the schema.
        trailing = body["messages"][-2]["content"]
        assert body["messages"][-1]["content"].startswith(
            structured.SCHEMA_INSTRUCTION.split("{schema}")[0]
        )
        assert routing.ROUTING_INSTRUCTION in trailing
        assert routing.ESCALATION_CLAUSE in trailing
        # The skill choice rides last (§15.5), as on every turn the router classifies.
        assert trailing.endswith(f"{skills.CHAT_MENU}\n\n{skills.selection_clause(chat=True)}")
        assert "response_format" in body
    assert set(supplied.purposes()) == {"router"}


def test_the_cost_is_the_metered_calls_own(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded_route(monkeypatch, provider().respond)

    router.main(["--split", "heldout", "--limit-queries", "1", "--network", "test"])

    for event in decided():
        (call,) = event["usage"]
        assert call["purpose"] == "router"
        assert call["input_tokens"] > 0 and call["output_tokens"] > 0
        assert call["attribution"] == "student"
        assert call["cause"] is None
        assert float(event["credits_all_calls"]) >= 0


def test_a_classifier_outage_is_recorded_as_the_fallback_not_as_a_decision(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The router degrades rather than failing a turn: grounding needed, nothing narrowed. A
    campaign that read that as a classification would credit the router with a language and terms
    it never produced."""
    recorded_route(monkeypatch, Provider(failing=frozenset({"router"})).respond)

    assert router.main(["--split", "heldout", "--limit-queries", "1", "--network", "test"]) == 0

    for event in decided():
        assert event["degraded"] is True
        assert event["decision"]["retrieval_terms"] == []
        assert event["decision"]["needs_retrieval"] is True
        # The failed call's prompt, filed as an estimate; a failed call writes nothing (§32.109).
        assert all(line["output_tokens"] == 0 for line in event["usage"])


def test_a_resumed_run_asks_only_the_queries_it_has_not_decided(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    supplied = provider()
    recorded_route(monkeypatch, supplied.respond)
    router.main(["--split", "heldout", "--limit-queries", "1", "--network", "test"])
    asked = len(supplied.bodies("router"))

    router.main(["--split", "heldout", "--limit-queries", "1", "--network", "test", "--resume"])
    assert len(supplied.bodies("router")) == asked

    router.main(["--split", "heldout", "--limit-queries", "2", "--network", "test", "--resume"])
    assert len(supplied.bodies("router")) == asked + 2
    assert len(decided()) == 4


def test_the_run_pins_the_instruction_it_asked_with(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded_route(monkeypatch, provider().respond)

    router.main(["--split", "heldout", "--limit-queries", "1", "--network", "test"])

    (header,) = [e for e in data.load_events(data.runs_path()) if e["stage"] == "router"]
    assert header["inputs"]["router_instruction"] != header["inputs"]["escalation_clause"]
    assert len(header["inputs"]["queries"]) == 64
    assert header["network"] == "test"


def test_what_is_recorded_is_what_the_campaign_then_asks_retrieval(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded_route(monkeypatch, provider().respond)
    router.main(["--split", "heldout", "--limit-queries", "1", "--network", "test"])

    decisions = load_decisions(data.Split.HELD_OUT)

    assert decisions["ho-ar-001"].asked_language == "ar"
    assert decisions["ho-ar-001"].translated == ("light reactions", "photosynthesis", "chlorophyll")
    assert decisions["ho-ar-001"].hint == "plant biology"
    json.dumps(decisions["ho-en-001"].terms)  # plain data, not a model object


def test_no_route_or_no_database_is_unrunnable(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    for broken in ({"inference_base_url": None}, {"database_url": None}):
        unusable = settings.model_copy(update=broken)
        monkeypatch.setattr(router, "load_settings", lambda environment, s=unusable: s)

        assert router.main(["--split", "heldout", "--limit-queries", "1"]) == 2
