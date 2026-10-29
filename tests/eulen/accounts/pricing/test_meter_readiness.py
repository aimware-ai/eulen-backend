"""The meter and the readiness check (§18.3, §25.5).

**A call is priced by the model that served it.** A provider re-routing to a model Eulen never
priced is charged at the requested model's rate — what the student was offered — and flagged
so the invoice reconciliation can find it (`tools.reconcile_invoice`).

**Nothing runs that cannot be priced.** A configured model the catalog does not price is a
startup failure naming every such model, never a guessed price and never a free call.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from config import Environment, load_settings
from eulen.accounts.pricing.catalog import UnpricedModelError, UnpricedVendorError, default_catalog
from eulen.accounts.pricing.meter import Meter
from eulen.accounts.pricing.readiness import (
    UnpricedConfigurationError,
    configuration_problems,
    meter_for,
    require_priced,
)
from eulen.accounts.pricing.units import charge_credits
from eulen.accounts.pricing.vendors import Vendor

NOW = datetime(2026, 10, 1, tzinfo=UTC)
CHAT = "deepseek-ai/DeepSeek-V4-Flash-0731"

RERANK_PRICED = datetime(2026, 10, 14, tzinfo=UTC)
"""The first instant the catalog prices the reranker — later than `NOW`, which is what makes a
rerank problem here a statement about identity rather than about the date."""


def meter() -> Meter:
    return Meter(default_catalog(), provider="deepinfra", service_tier="standard")


def test_a_call_is_priced_by_the_model_that_served_it() -> None:
    priced = meter().price_call(
        model_requested=CHAT,
        model_served=CHAT,
        at=NOW,
        input_tokens=10_000,
        cached_input_tokens=2_048,
        output_tokens=5_000,
    )
    expected = (
        meter()
        .model_price(CHAT, NOW)
        .cost_usd(input_tokens=10_000, cached_input_tokens=2_048, output_tokens=5_000)
    )

    assert priced.usd == expected
    assert priced.credits == charge_credits(expected)
    assert priced.model_served == CHAT
    assert priced.served_model_priced is True
    assert priced.price_version == meter().model_price(CHAT, NOW).version


def test_a_call_that_names_no_served_model_is_priced_as_requested() -> None:
    priced = meter().price_call(
        model_requested=CHAT,
        model_served=None,
        at=NOW,
        input_tokens=1,
        cached_input_tokens=0,
        output_tokens=1,
    )
    assert priced.model_served == CHAT
    assert priced.served_model_priced is True


def test_an_uncatalogued_substitute_is_priced_as_requested_flagged_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR):
        priced = meter().price_call(
            model_requested=CHAT,
            model_served="a-model-the-provider-swapped-in",
            at=NOW,
            input_tokens=1_000,
            cached_input_tokens=0,
            output_tokens=1_000,
        )

    assert priced.served_model_priced is False
    assert priced.model_served == "a-model-the-provider-swapped-in"
    assert priced.usd == meter().model_price(CHAT, NOW).cost_usd(
        input_tokens=1_000, output_tokens=1_000
    )
    assert [record.levelno for record in caplog.records] == [logging.ERROR]


def test_an_unpriced_request_is_refused_not_guessed() -> None:
    with pytest.raises(UnpricedModelError):
        meter().price_call(
            model_requested="not-in-the-catalog",
            model_served=None,
            at=NOW,
            input_tokens=1,
            cached_input_tokens=0,
            output_tokens=1,
        )


def test_a_vendor_call_is_priced_or_refused() -> None:
    priced = meter().price_vendor(Vendor.AZURE_DOCUMENT_INTELLIGENCE, 3, NOW)

    assert priced.usd == Decimal("0.03")
    assert priced.credits == Decimal(30)
    assert meter().prices_vendor(Vendor.BRAVE, NOW)
    with pytest.raises(UnpricedVendorError):
        meter().price_vendor(Vendor.EXA, 1, NOW)


# ------------------------------------------------------------------ readiness ---


def test_a_deployment_configuring_only_catalogued_models_is_ready() -> None:
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "inference_model": CHAT,
            "embedding_model": "BAAI/bge-m3",
            "visual_embedding_model": "nvidia/llama-nemotron-embed-vl-1b-v2",
            "transcription_model": "openai/whisper-large-v3-turbo",
        }
    )

    assert configuration_problems(settings, default_catalog(), NOW) == []
    require_priced(settings, default_catalog(), NOW)
    assert meter_for(settings, default_catalog()).key(CHAT).service_tier == "standard"


def test_every_unpriced_model_is_named_at_once() -> None:
    settings = load_settings(Environment.TEST).model_copy(
        update={"inference_model": "unpriced-chat", "embedding_model": "unpriced-embedder"}
    )

    with pytest.raises(UnpricedConfigurationError) as refused:
        require_priced(settings, default_catalog(), NOW)

    problems = refused.value.problems
    assert len(problems) == 2
    assert any("INFERENCE_MODEL=unpriced-chat" in problem for problem in problems)
    assert any("EMBEDDING_MODEL=unpriced-embedder" in problem for problem in problems)


def test_a_model_catalogued_as_another_kind_is_refused() -> None:
    """An embedding model configured as the chat model would price its answers at an
    embedding rate with no output price — refused rather than half-priced."""
    settings = load_settings(Environment.TEST).model_copy(update={"inference_model": "BAAI/bge-m3"})

    [problem] = configuration_problems(settings, default_catalog(), NOW)
    assert "catalogued as embedding, not chat" in problem


def test_another_tier_or_provider_is_unpriced() -> None:
    settings = load_settings(Environment.TEST).model_copy(
        update={"inference_model": CHAT, "inference_service_tier": "priority"}
    )
    [problem] = configuration_problems(settings, default_catalog(), NOW)
    assert "priority" in problem


# -------------------------------------------------------------- the rerank route ---


def test_a_billed_reranker_with_no_price_refuses_startup() -> None:
    """The stage would otherwise serve every turn for free, or switch itself off silently."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "retrieval_reranker_model": "totally/unpriced-reranker",
            "retrieval_reranker_base_url": "https://api.deepinfra.com/v1",
        }
    )

    [problem] = configuration_problems(settings, default_catalog(), NOW)

    assert problem == "RETRIEVAL_RERANKER_MODEL=totally/unpriced-reranker (deepinfra, standard)"


def test_the_rerankers_price_comes_from_its_own_route_not_the_inference_provider() -> None:
    """Text models served elsewhere still bill DeepInfra for the rerank, so the route's
    provider prices it — pricing it under the text provider's name finds no entry and turns
    the stage off."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "inference_provider": "a-text-provider",
            "inference_model": CHAT,
            "retrieval_reranker_model": "Qwen/Qwen3-Reranker-0.6B",
            "retrieval_reranker_base_url": "https://api.deepinfra.com/v1",
        }
    )

    problems = configuration_problems(settings, default_catalog(), RERANK_PRICED)

    assert any("INFERENCE_MODEL" in problem for problem in problems)
    assert not any("RETRIEVAL_RERANKER_MODEL" in problem for problem in problems)


def test_a_reranker_on_a_self_hosted_route_is_not_required_to_be_priced() -> None:
    """The documented alternative to the hosted route: no per-token bill, so nothing to price."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "retrieval_reranker_model": "some/self-hosted-reranker",
            "retrieval_reranker_base_url": "http://reranker.internal:8080",
        }
    )

    assert configuration_problems(settings, default_catalog(), NOW) == []


def test_a_reranker_catalogued_as_another_kind_is_refused() -> None:
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "retrieval_reranker_model": "BAAI/bge-m3",
            "retrieval_reranker_base_url": "https://api.deepinfra.com/v1",
        }
    )

    [problem] = configuration_problems(settings, default_catalog(), NOW)

    assert "catalogued as embedding, not reranking" in problem
