"""The paid stopping evaluations' shared guards: the registered route and prior-attempt spend."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from config.base import AppSettings
from tools.stop_evidence import prior_spend, require_evaluation_route

REGISTERED = {
    "inference_provider": "deepseek",
    "inference_service_tier": "standard",
    "inference_base_url": "https://api.deepseek.com",
    "model_gateway_provider": "openrouter",
    "model_gateway_base_url": "https://openrouter.ai/api/v1",
}


def test_the_registered_deepseek_and_gateway_routes_may_spend(settings: AppSettings) -> None:
    require_evaluation_route(settings.model_copy(update=REGISTERED))
    # A trailing slash and the explicit default port name the same route.
    require_evaluation_route(
        settings.model_copy(
            update={
                **REGISTERED,
                "inference_base_url": "https://api.deepseek.com:443/",
                "model_gateway_base_url": "https://openrouter.ai:443/api/v1/",
            }
        )
    )


@pytest.mark.parametrize(
    "change",
    [
        {"inference_provider": "together"},
        {"model_gateway_provider": "together"},
        {"inference_service_tier": "priority"},
        {"inference_base_url": None},
        {"model_gateway_base_url": None},
        {"inference_base_url": "http://api.deepseek.com"},
        {"inference_base_url": "https://api.deepseek.com.example"},
        {"inference_base_url": "https://api.deepseek.com:8443"},
        {"inference_base_url": "https://user:secret@api.deepseek.com"},
        {"inference_base_url": "https://api.deepseek.com/beta"},
        {"inference_base_url": "https://api.deepseek.com?tier=priority"},
        {"inference_base_url": "https://api.deepseek.com#fragment"},
        {"model_gateway_base_url": "https://openrouter.ai/api/v2"},
        {"model_gateway_base_url": "https://openrouter.ai.example/api/v1"},
    ],
)
def test_any_other_route_or_tier_cannot_spend_at_the_approved_rates(
    settings: AppSettings, change: dict[str, Any]
) -> None:
    with pytest.raises(ValueError, match="registered DeepSeek and gateway routes"):
        require_evaluation_route(settings.model_copy(update={**REGISTERED, **change}))


def _journal(tmp_path: Path, *events: dict[str, Any]) -> Path:
    path = tmp_path / "attempt.jsonl"
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    return path


def test_a_call_held_twice_needs_reconciliation(tmp_path: Path) -> None:
    intent = {"event": "intent", "id": "a", "bound_usd": "0.1"}
    with pytest.raises(ValueError, match="Duplicate historical call IDs"):
        prior_spend([_journal(tmp_path, intent, intent)])


def test_a_receipt_without_its_hold_cannot_be_counted(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="original intent"):
        prior_spend([_journal(tmp_path, {"event": "priced", "id": "a", "catalogued_usd": "0.1"})])


def test_unpriced_holds_count_in_full_and_priced_ones_at_their_receipt(tmp_path: Path) -> None:
    path = _journal(
        tmp_path,
        {"event": "registration"},
        {"event": "intent", "id": "a", "bound_usd": "0.10"},
        {"event": "intent", "id": "b", "bound_usd": "0.20"},
        {"event": "priced", "id": "b", "catalogued_usd": "0.03"},
    )
    assert prior_spend([path]) == Decimal("0.13")
