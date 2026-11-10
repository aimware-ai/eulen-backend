"""The simulator's derived capacities agree with the founder-decided production config.

`economics/` sizes its token buckets from per-tier ceilings; `config/base.py` decides
the capacities directly. Those two were **1.95x apart** until the 2026-09-24
reconciliation, when the simulator's assumed ceilings were re-derived from the decided
capacities (`providers.py`) -- before that, the simulator's own generated report showed
Idle at 277/85 credits against production's then-541/166 (the capacities moved again to
123/400 with the 2026-09-27 fixed-dollar credit, and Idle's to 69/225 on 2026-11-07).

`economics/` is a separate package with its own test suite, so nothing else would notice
them drifting apart again. This is the guard, and it lives in the root suite so the
invariant is checked on every run that matters.

The tolerance is 1%, not exact: production stores whole credits while the simulator works
in exact ones, and production's web-search caps are themselves rounded. The residual is
now under 0.3%; the divergence this guards against was 95%.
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
        "plus": (settings.credits_plus_5h, settings.credits_plus_5d),
        "pro": (settings.credits_pro_5h, settings.credits_pro_5d),
        "max": (settings.credits_max_5h, settings.credits_max_5d),
    }
    for name, (five_hour, five_day) in decided.items():
        cap = capacities[name]
        assert cap.bucket_5h_credits == pytest.approx(five_hour, rel=0.01)
        assert cap.bucket_5d_credits == pytest.approx(five_day, rel=0.01)


def test_the_simulator_reproduces_the_decided_web_search_capacities(capacities: Any) -> None:
    settings = load_settings(Environment.TEST)
    decided = {
        "idle": (settings.web_search_credits_idle_5h, settings.web_search_credits_idle_5d),
        "plus": (settings.web_search_credits_plus_5h, settings.web_search_credits_plus_5d),
        "pro": (settings.web_search_credits_pro_5h, settings.web_search_credits_pro_5d),
        "max": (settings.web_search_credits_max_5h, settings.web_search_credits_max_5d),
    }
    for name, (five_hour, five_day) in decided.items():
        cap = capacities[name]
        assert cap.web_search_5h_credits == pytest.approx(five_hour, rel=0.01)
        assert cap.web_search_5d_credits == pytest.approx(five_day, rel=0.01)
