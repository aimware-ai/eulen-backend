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
from eulen.accounts.pricing.catalog import (
    ModelKey,
    UnpricedModelError,
    UnpricedVendorError,
    default_catalog,
)
from eulen.accounts.pricing.meter import Meter
from eulen.accounts.pricing.readiness import (
    UnpricedConfigurationError,
    configuration_problems,
    meter_for,
    require_priced,
)
from eulen.accounts.pricing.units import charge_credits
from eulen.accounts.pricing.vendors import Vendor

NOW = datetime(2026, 11, 7, tzinfo=UTC)
CHAT = "deepseek-flash"
GATEWAY = "https://openrouter.ai/api/v1"
EMBEDDER = "qwen/qwen3-embedding-4b"
RERANKER = "cohere/rerank-5-fast"


def meter() -> Meter:
    return Meter(
        default_catalog(),
        provider="deepseek",
        service_tier="standard",
        providers={EMBEDDER: "openrouter"},
    )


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
    # 10,000 uncached at $0.30, 2,048 cached at $0.006 and 5,000 out at $1.20 per million.
    assert priced.usd == Decimal("0.009012288")
    assert priced.credits == Decimal("9.012288")
    assert priced.model_served == CHAT
    assert priced.served_model_priced is True
    assert priced.price_version == meter().model_price(CHAT, NOW).version


def test_each_model_is_keyed_under_the_account_that_bills_it() -> None:
    """The chat model bills through its own lab; the gateway's models through the gateway."""
    assert meter().key(CHAT).provider == "deepseek"
    assert meter().key(EMBEDDER).provider == "openrouter"
    assert meter().provider_for("anything-else") == "deepseek"
    embedded = meter().price_call(
        model_requested=EMBEDDER,
        model_served=EMBEDDER,
        at=NOW,
        input_tokens=1_000_000,
        cached_input_tokens=0,
        output_tokens=0,
    )
    assert embedded.usd == Decimal("0.02")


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


def test_a_model_answered_under_its_upstream_name_is_priced_as_served(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The gateway answers `qwen/qwen3-embedding-4b` as `Qwen/Qwen3-Embedding-4B`
    (`catalog.SERVED_AS`; run 49020994998). That is the model asked for, not a substitute: it is
    priced at its rate, not flagged, and logs nothing."""
    with caplog.at_level(logging.ERROR):
        priced = meter().price_call(
            model_requested=EMBEDDER,
            model_served="Qwen/Qwen3-Embedding-4B",
            at=NOW,
            input_tokens=1_000_000,
            cached_input_tokens=0,
            output_tokens=0,
        )

    assert priced.served_model_priced is True
    assert priced.model_served == "Qwen/Qwen3-Embedding-4B"
    assert priced.usd == Decimal("0.02")
    assert caplog.records == []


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
            "model_gateway_base_url": GATEWAY,
            "embedding_model": EMBEDDER,
            "visual_embedding_model": "cohere/embed-5-fast",
            "transcription_model": "openai/whisper-large-v3-turbo",
            "retrieval_reranker_model": RERANKER,
        }
    )

    assert configuration_problems(settings, default_catalog(), NOW) == []
    require_priced(settings, default_catalog(), NOW)
    deployment = meter_for(settings, default_catalog())
    assert deployment.key(CHAT) == ModelKey("deepseek", CHAT, "standard")
    for model in (EMBEDDER, "cohere/embed-5-fast", "openai/whisper-large-v3-turbo", RERANKER):
        assert deployment.key(model).provider == "openrouter", model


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
    settings = load_settings(Environment.TEST).model_copy(
        update={"inference_model": EMBEDDER, "embedding_model": EMBEDDER}
    )

    [problem] = configuration_problems(settings, default_catalog(), NOW)
    assert "catalogued as embedding, not chat" in problem


def test_another_tier_or_provider_is_unpriced() -> None:
    settings = load_settings(Environment.TEST).model_copy(
        update={"inference_model": CHAT, "inference_service_tier": "priority"}
    )
    [problem] = configuration_problems(settings, default_catalog(), NOW)
    assert "priority" in problem


# -------------------------------------------------------------- the rerank stage ---


def test_a_hosted_reranker_with_no_price_refuses_startup() -> None:
    """The stage would otherwise serve every turn for free, or switch itself off silently."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "model_gateway_base_url": GATEWAY,
            "retrieval_reranker_model": "totally/unpriced-reranker",
        }
    )

    [problem] = configuration_problems(settings, default_catalog(), NOW)

    assert problem == "RETRIEVAL_RERANKER_MODEL=totally/unpriced-reranker (openrouter, standard)"


def test_the_gateways_models_are_priced_under_the_gateway_not_the_chat_provider() -> None:
    """A chat provider with no entry is a problem; the gateway's models, priced under the
    gateway's own name, are not."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "inference_provider": "a-text-provider",
            "inference_model": CHAT,
            "model_gateway_base_url": GATEWAY,
            "embedding_model": EMBEDDER,
            "retrieval_reranker_model": RERANKER,
        }
    )

    problems = configuration_problems(settings, default_catalog(), NOW)

    assert [problem.split("=")[0] for problem in problems] == ["INFERENCE_MODEL"]


def test_a_reranker_with_no_gateway_runs_locally_and_is_not_priced() -> None:
    """The local CPU path: no per-token bill, so nothing to price."""
    settings = load_settings(Environment.TEST).model_copy(
        update={"retrieval_reranker_model": "some/local-cross-encoder"}
    )

    assert configuration_problems(settings, default_catalog(), NOW) == []


def test_a_reranker_catalogued_as_another_kind_is_refused() -> None:
    settings = load_settings(Environment.TEST).model_copy(
        update={"model_gateway_base_url": GATEWAY, "retrieval_reranker_model": EMBEDDER}
    )

    [problem] = configuration_problems(settings, default_catalog(), NOW)

    assert "catalogued as embedding, not reranking" in problem


def test_a_model_nobody_named_is_billed_where_the_catalog_prices_it() -> None:
    """A model missing from `providers` goes to the gateway only where the inference provider
    prices nothing for it and the gateway does; otherwise the inference provider bills it."""
    unnamed = Meter(
        default_catalog(), provider="deepseek", service_tier="standard", gateway="openrouter"
    )
    assert unnamed.provider_for(EMBEDDER) == "openrouter"
    assert unnamed.provider_for(CHAT) == "deepseek"
    assert unnamed.provider_for("a-model-nobody-prices") == "deepseek"
    assert unnamed.model_price(EMBEDDER, NOW).key.provider == "openrouter"
    # Without a gateway named, nothing moves: an unnamed model stays the inference provider's.
    assert (
        Meter(default_catalog(), provider="deepseek", service_tier="standard").provider_for(
            EMBEDDER
        )
        == "deepseek"
    )
