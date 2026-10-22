"""Which price key a secondary route bills under (§18.3, §10.5).

The rerank stage is its own route on its own contract, so its provider comes from the route's
host — never from `INFERENCE_PROVIDER` — and a route that carries no per-token bill returns
no key at all rather than a key nothing can price.
"""

from __future__ import annotations

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.pricing.catalog import ModelKey
from eulen.accounts.pricing.routes import reranker_key

MODEL = "Qwen/Qwen3-Reranker-0.6B"


def _settings(**update: object) -> AppSettings:
    return load_settings(Environment.TEST).model_copy(update=update)


def test_a_hosted_reranker_bills_under_its_routes_provider() -> None:
    settings = _settings(
        inference_provider="a-text-provider",
        retrieval_reranker_model=MODEL,
        retrieval_reranker_base_url="https://api.deepinfra.com/v1",
    )

    assert reranker_key(settings) == ModelKey("deepinfra", MODEL, "standard")


def test_the_tier_is_the_one_every_price_key_uses() -> None:
    settings = _settings(
        inference_service_tier="priority",
        retrieval_reranker_model=MODEL,
        retrieval_reranker_base_url="https://api.deepinfra.com/v1/",
    )

    assert reranker_key(settings) == ModelKey("deepinfra", MODEL, "priority")


def test_nothing_is_billed_without_a_model_or_a_route() -> None:
    assert reranker_key(_settings(retrieval_reranker_base_url="https://api.deepinfra.com")) is None
    assert reranker_key(_settings(retrieval_reranker_model=MODEL)) is None


def test_a_self_hosted_route_is_not_billed() -> None:
    """The documented alternative: a CPU/GPU service of Eulen's own, with no per-token rate
    that applying DeepInfra's prices to would misstate."""
    settings = _settings(
        retrieval_reranker_model=MODEL,
        retrieval_reranker_base_url="http://reranker.internal:8080",
    )

    assert reranker_key(settings) is None
