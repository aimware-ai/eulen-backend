"""Predictions read from measured calls, separated from the limits calls carry (§32.108)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from config import Environment, load_settings
from eulen.accounts.pricing.bounds import OUTPUT_TOLERANCE, output_bound
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice, default_catalog
from eulen.accounts.pricing.holds import (
    CALL_SHAPES_DIRECTORY,
    CalibrationError,
    CallShapes,
    HoldPolicy,
    call_shapes_for,
    parse_call_shapes,
)

SERVED = ModelKey(provider="deepseek", model="deepseek-flash", service_tier="standard")


def price() -> ModelPrice:
    return default_catalog().model_price(SERVED, datetime(2026, 11, 8, tzinfo=UTC))


def policy() -> HoldPolicy:
    return HoldPolicy(load_settings(Environment.TEST))


def document(**overrides: Any) -> dict[str, Any]:
    return {
        "schema": 1,
        "provider": "p",
        "model": "m",
        "service_tier": "standard",
        "measured_on": "2026-11-08",
        "evidence": ["somewhere"],
        "output_tokens": {"chat": {"high": [10, 20, 30]}},
        "input_tokens": {},
        **overrides,
    }


def test_a_record_parses_into_tokens() -> None:
    shapes = parse_call_shapes(document())

    assert isinstance(shapes, CallShapes)
    assert shapes.output_tokens["chat"]["high"] == (10, 20, 30)


@pytest.mark.parametrize(
    "broken",
    [
        {"schema": 99},
        {"measured_on": None},
        {"evidence": "not a list"},
        {"output_tokens": []},
        {"output_tokens": {"chat": []}},
        {"output_tokens": {"chat": {"high": []}}},
        {"output_tokens": {"chat": {"high": [-1]}}},
    ],
)
def test_a_malformed_record_is_refused(broken: dict[str, Any]) -> None:
    with pytest.raises(CalibrationError):
        parse_call_shapes(document(**broken))


def test_a_committed_record_exists_for_the_served_model() -> None:
    assert any(CALL_SHAPES_DIRECTORY.rglob("*.json"))
    assert call_shapes_for(SERVED) is not None


@pytest.mark.parametrize(
    ("purpose", "level"),
    [
        ("chat", "none"),
        ("chat", "low"),
        ("chat", "high"),
        ("chat", "max"),
        ("router", "low"),
        ("memory_lifecycle", "low"),
        ("title", "low"),
        ("deep_research_plan", "high"),
        ("deep_research_synthesis", "high"),
        ("council_take", "high"),
        ("council_review", "high"),
        ("council_synthesis", "high"),
    ],
)
def test_what_was_measured_is_predicted_far_below_its_cap(purpose: str, level: str) -> None:
    predicted = policy().predicted_output(price(), purpose, level, cap=96_000)

    assert 0 < predicted < 96_000 / 2


def test_a_whole_measured_session_is_predicted_at_its_own_percentile() -> None:
    """24 Council sessions were measured at `high`, fewer than the 66 at which the held quantile
    stops being the costliest, so the hold is the costliest of them, and it is well below what
    adding each call's own held quantile comes to."""
    session = policy().predicted_session(price(), "council:4", "high")

    assert session is not None
    assert Decimal("0.2") < session < Decimal("0.26")


def test_a_session_measured_at_nothing_like_this_is_not_predicted() -> None:
    assert policy().predicted_session(price(), "council:5", "high") is None


def test_every_level_a_student_can_choose_has_measured_council_sessions() -> None:
    """The level is the student's own default, so no level may fall back to a sum of calls."""
    for level in ("none", "low", "high", "max"):
        assert policy().predicted_session(price(), "council:4", level) is not None


def test_a_record_with_no_sessions_still_loads() -> None:
    assert parse_call_shapes(document()).sessions == {}


@pytest.mark.parametrize(
    "broken",
    [
        {"sessions": []},
        {"sessions": {"council:4": []}},
        {"sessions": {"council:4": {"high": []}}},
        {"sessions": {"council:4": {"high": [[1, 2]]}}},
    ],
)
def test_a_malformed_session_is_refused(broken: dict[str, Any]) -> None:
    with pytest.raises(CalibrationError):
        parse_call_shapes(document(**broken))


def test_a_prediction_never_exceeds_what_the_call_may_write() -> None:
    assert policy().predicted_output(price(), "chat", "high", cap=500) == 500


def test_an_unmeasured_purpose_is_predicted_from_a_chat_answer_at_its_level() -> None:
    answer = policy().predicted_output(price(), "chat", "max", cap=96_000)

    assert (
        policy().predicted_output(price(), "a_purpose_never_measured", "max", cap=96_000) == answer
    )


def test_a_model_with_no_record_is_predicted_at_its_cap() -> None:
    unknown = dataclasses.replace(price(), key=ModelKey("nobody", "nothing", "standard"))

    assert policy().predicted_output(unknown, "chat", "high", cap=96_000) == 96_000


def test_a_reports_size_is_predicted_from_measured_syntheses() -> None:
    predicted = policy().predicted_input(price(), "deep_research_synthesis", "high")

    assert predicted is not None
    assert predicted < 262_144 / 4
    assert policy().predicted_input(price(), "chat", "high") is None


def test_the_ceiling_allows_for_a_route_writing_past_its_cap() -> None:
    """17,007 output tokens were reported against a cap of 16,000 (§18.5)."""
    assert Decimal(17_007) / Decimal(16_000) <= OUTPUT_TOLERANCE
    assert output_bound(16_000) >= 17_007
