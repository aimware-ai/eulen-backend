"""The simulator's derived capacities agree with the founder-decided production config.

`economics/` sizes its token buckets from per-tier ceilings; `config/base.py` decides
the capacities directly. Those two were **1.95x apart** until the 2026-09-22
reconciliation, when the simulator's assumed ceilings were re-derived from the decided
capacities (`providers.py`) -- before that, the simulator's own generated report showed
Idle at 277/85 credits against production's 541/166.

`economics/` is a separate package with its own test suite, so nothing else would notice
them drifting apart again. This is the guard, and it lives in the root suite so the
invariant is checked on every run that matters.

The tolerance is 1%, not exact: production stores whole credits (541) while the simulator
works in exact ones (541.01), and production's web-search caps are themselves rounded
(152.7 against the simulator's 153.05). The residual is now under 0.3%; the divergence
this guards against was 95%.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

import pytest

from config import Environment, load_settings

ECONOMICS = Path(__file__).resolve().parents[2] / "economics"


@pytest.fixture(scope="module")
def capacities() -> Any:
    """The simulator's capacities, from the package as it is committed."""
    sys.path.insert(0, str(ECONOMICS))
    try:
        providers = importlib.import_module("eulen_economics.providers")
        tiers = importlib.import_module("eulen_economics.tiers")
    finally:
        sys.path.pop(0)
    return tiers.all_tier_capacities(providers.default_config())


def test_the_simulator_reproduces_the_decided_general_capacities(capacities: Any) -> None:
    settings = load_settings(Environment.TEST)
    decided = {
        "idle": (settings.credits_idle_5h, settings.credits_idle_5d),
        "mach": (settings.credits_mach_5h, settings.credits_mach_5d),
        "escape": (settings.credits_escape_5h, settings.credits_escape_5d),
    }
    for name, (five_hour, five_day) in decided.items():
        cap = capacities[name]
        assert cap.bucket_5h_credits == pytest.approx(five_hour, rel=0.01)
        assert cap.bucket_5d_credits == pytest.approx(five_day, rel=0.01)


def test_the_simulator_reproduces_the_decided_web_search_capacities(capacities: Any) -> None:
    settings = load_settings(Environment.TEST)
    decided = {
        "idle": (settings.web_search_credits_idle_5h, settings.web_search_credits_idle_5d),
        "mach": (settings.web_search_credits_mach_5h, settings.web_search_credits_mach_5d),
        "escape": (
            settings.web_search_credits_escape_5h,
            settings.web_search_credits_escape_5d,
        ),
    }
    for name, (five_hour, five_day) in decided.items():
        cap = capacities[name]
        assert cap.web_search_5h_credits == pytest.approx(five_hour, rel=0.01)
        assert cap.web_search_5d_credits == pytest.approx(five_day, rel=0.01)
