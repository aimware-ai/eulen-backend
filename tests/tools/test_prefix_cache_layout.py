"""The region-B layout measurement, run against a recorded provider with a real prefix cache.

The recorded route answers the way a prefix cache does: a request is served from cache for
as many leading messages as it shares with the previous request, and nothing more. So the
two layouts' expected ordering is known — putting the one volatile block after the stable
history must be what recovers the cache — and the test holds the tool's arithmetic and its
§32.72 spend filing to that.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2
import pytest

from config.base import AppSettings
from eulen.accounts.pricing.catalog import parse
from tests.conftest import CATALOGUED_CHAT_MODEL
from tests.tools.recorded import RecordedWeb, install
from tools import prefix_cache_layout as layout
from tools import spend

TOKENS_PER_MESSAGE = 1000


class PrefixCache:
    """Cached tokens are the leading messages this request shares with the last one."""

    def __init__(self) -> None:
        self.previous: list[dict[str, str]] = []
        self.bodies: list[dict[str, Any]] = []

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        messages = body["messages"]
        shared = 0
        for mine, theirs in zip(messages, self.previous, strict=False):
            if mine != theirs:
                break
            shared += 1
        self.previous = messages
        return httpx2.Response(
            200,
            json={
                "choices": [{"message": {"content": "."}, "finish_reason": "length"}],
                "usage": {
                    "prompt_tokens": len(messages) * TOKENS_PER_MESSAGE,
                    "completion_tokens": 1,
                    "prompt_tokens_details": {"cached_tokens": shared * TOKENS_PER_MESSAGE},
                },
            },
        )


@pytest.fixture
def configured(settings: AppSettings, monkeypatch: pytest.MonkeyPatch) -> AppSettings:
    routed = settings.model_copy(
        update={
            "inference_base_url": "https://inference.recorded/v1",
            "inference_api_key": "recorded",
            "inference_model": CATALOGUED_CHAT_MODEL,
        }
    )
    monkeypatch.setattr(layout, "load_settings", lambda environment: routed)
    return routed


def test_passages_after_the_history_recover_the_cache(
    configured: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = PrefixCache()
    install(monkeypatch, RecordedWeb(extra={"inference.recorded": cache.respond}))
    out = tmp_path / "nested" / "layout.json"

    assert layout.main(["--turns", "3", "--out", str(out)]) == 0

    result = json.loads(out.read_text(encoding="utf-8"))
    # Every request asks for one output token and no reasoning.
    assert {body["max_tokens"] for body in cache.bodies} == {1}
    assert {body["reasoning_effort"] for body in cache.bodies} == {"none"}
    assert len(cache.bodies) == 6
    # The two layouts are salted apart inside region A.
    first, fourth = cache.bodies[0]["messages"][0], cache.bodies[3]["messages"][0]
    assert first != fourth

    before = result["passages_before_history"]
    after = result["passages_after_history"]
    # Before: the changing block sits at index 2, so only system and snapshot are ever shared.
    assert [row["cached_tokens"] for row in before["by_turn"]] == [0, 2000, 2000]
    # After: the whole grown history is shared, turn on turn.
    assert [row["cached_tokens"] for row in after["by_turn"]] == [0, 2000, 4000]
    assert result["cached_share_after"] > result["cached_share_before"]
    assert result["input_cost_saved_usd"] > 0
    assert 0 < result["input_cost_saved_share"] < 1

    # §32.72: every call filed to the register under the measurement's own activity.
    assert result["spend"]["activity"] == "prefix_cache_measurement"
    assert result["spend"]["calls"] == 6
    assert result["spend"]["cached_input_tokens"] == 10_000
    assert result["spend"]["output_tokens"] == 6


def test_an_unconfigured_provider_is_unrunnable(
    configured: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = configured.model_copy(update={"inference_base_url": None})
    monkeypatch.setattr(layout, "load_settings", lambda environment: bare)
    assert layout.main([]) == 2


FREE_MODEL = """
schema = 1

[[model]]
provider = "deepinfra"
model = "free-model"
service_tier = "standard"
kind = "chat"
effective_from = "2020-01-01T00:00:00Z"
input_per_million = "0"
output_per_million = "0"
source = "the test suite"
evidence = "none: a test price"
"""


def test_a_free_cache_and_no_cost_divide_nothing(
    configured: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model catalogued at zero, with no cached rate: the saving's share has nothing to
    divide by, and is reported as none rather than raising."""
    free = configured.model_copy(update={"inference_model": "free-model"})
    catalog = parse(FREE_MODEL)
    monkeypatch.setattr(layout, "load_settings", lambda environment: free)
    monkeypatch.setattr(layout, "default_catalog", lambda: catalog)
    monkeypatch.setattr(spend, "default_catalog", lambda: catalog)
    install(monkeypatch, RecordedWeb(extra={"inference.recorded": PrefixCache().respond}))

    assert layout.main(["--turns", "1"]) == 0


def test_the_filler_is_distinct_per_seed_and_bounded() -> None:
    assert layout._filler(50, "a") != layout._filler(50, "b")
    assert len(layout._filler(50, "a")) <= 300
