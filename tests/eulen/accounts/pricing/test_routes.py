"""Which account bills each configured model (§18.3, §10.5).

The chat model bills through its own lab and every other model through the model gateway, so
the provider half of a gateway model's price key is the gateway's — and a reranker with no
gateway to host it runs locally, billed by nobody.
"""

from __future__ import annotations

from typing import Any

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.pricing.catalog import ModelKey
from eulen.accounts.pricing.routes import gateway_models, reranker_key

GATEWAY = "https://openrouter.ai/api/v1"
RERANKER = "cohere/rerank-5-fast"


def _settings(**updates: Any) -> AppSettings:
    return load_settings(Environment.TEST).model_copy(update=updates)


def test_a_hosted_reranker_bills_under_the_gateway_and_the_deployment_tier() -> None:
    settings = _settings(
        inference_provider="a-text-provider",
        model_gateway_base_url=GATEWAY,
        retrieval_reranker_model=RERANKER,
        inference_service_tier="priority",
    )

    assert reranker_key(settings) == ModelKey("openrouter", RERANKER, "priority")


def test_a_reranker_with_no_model_or_no_gateway_is_not_billed() -> None:
    assert reranker_key(_settings(model_gateway_base_url=GATEWAY)) is None
    assert reranker_key(_settings(retrieval_reranker_model=RERANKER)) is None


def test_the_gateway_bills_every_configured_model_but_the_chat_model() -> None:
    settings = _settings(
        inference_model="deepseek-flash",
        model_gateway_base_url=GATEWAY,
        embedding_model="qwen/qwen3-embedding-4b",
        visual_embedding_model="cohere/embed-5-fast",
        transcription_model="openai/whisper-large-v3-turbo",
        retrieval_reranker_model=RERANKER,
    )

    assert gateway_models(settings) == {
        "qwen/qwen3-embedding-4b": "openrouter",
        "cohere/embed-5-fast": "openrouter",
        "openai/whisper-large-v3-turbo": "openrouter",
        RERANKER: "openrouter",
    }


def test_a_local_reranker_is_not_a_gateway_model() -> None:
    settings = _settings(
        embedding_model="qwen/qwen3-embedding-4b", retrieval_reranker_model=RERANKER
    )

    assert gateway_models(settings) == {"qwen/qwen3-embedding-4b": "openrouter"}
