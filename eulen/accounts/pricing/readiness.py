"""The application refuses to run anything it cannot price (§18.3, §25.5).

A metered product that starts with an unpriced model does one of two things, and both are
wrong: it charges a student a guessed price, or it serves them for free and leaves the cost
unrecorded. So pricing is a startup condition rather than a runtime lookup that can fail
mid-turn: every model the configuration names must have a catalogued price for the provider
and tier that bills it, or the process refuses to start and says which. The provider is the
account the model is reached through — the chat model's own lab, or the gateway for every other
model (`eulen.accounts.pricing.routes`); a hosted reranker with no price is refused here too,
because the stage would otherwise serve every turn for free or switch itself off without
anything saying so.

Vendors are different, and deliberately so. An unpriced *vendor* does not stop the product —
its capability reports `absent` (§32.44) and the student is served without it, which is the
honest degradation every optional rung already has. A model, by contrast, is the product.
"""

from __future__ import annotations

from datetime import datetime

from config.base import AppSettings
from eulen.accounts.pricing.catalog import ModelKind, PriceCatalog, UnpricedModelError
from eulen.accounts.pricing.meter import Meter
from eulen.accounts.pricing.routes import gateway_models, reranker_key


class UnpricedConfigurationError(RuntimeError):
    """A configured model has no catalogued price. Names every one, not the first."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = tuple(problems)
        super().__init__(
            "Configured models without a catalogued price in eulen/accounts/pricing/catalog.toml: "
            + "; ".join(problems)
        )


def meter_for(settings: AppSettings, catalog: PriceCatalog) -> Meter:
    """The deployment's meter: its two accounts and its tier over `catalog`."""
    return Meter(
        catalog,
        provider=settings.inference_provider,
        service_tier=settings.inference_service_tier,
        providers=gateway_models(settings),
        gateway=settings.model_gateway_provider,
    )


def configuration_problems(settings: AppSettings, catalog: PriceCatalog, at: datetime) -> list[str]:
    """Every configured model that `catalog` cannot price at `at`, as readable lines."""
    meter = meter_for(settings, catalog)
    expected: list[tuple[str, str | None, ModelKind]] = [
        ("INFERENCE_MODEL", settings.inference_model, ModelKind.CHAT),
        ("EMBEDDING_MODEL", settings.embedding_model, ModelKind.EMBEDDING),
        ("VISUAL_EMBEDDING_MODEL", settings.visual_embedding_model, ModelKind.EMBEDDING),
        ("TRANSCRIPTION_MODEL", settings.transcription_model, ModelKind.TRANSCRIPTION),
    ]
    problems: list[str] = []
    for variable, model, kind in expected:
        if model is None:
            continue
        try:
            price = meter.model_price(model, at)
        except UnpricedModelError:
            problems.append(
                f"{variable}={model} ({meter.provider_for(model)}, "
                f"{settings.inference_service_tier})"
            )
            continue
        if price.kind is not kind:
            problems.append(
                f"{variable}={model} is catalogued as {price.kind.value}, not {kind.value}"
            )
    reranker = reranker_key(settings)
    if reranker is not None:
        # Hosted on the gateway, so its key names the gateway's provider
        # (`eulen.accounts.pricing.routes`).
        try:
            priced = catalog.model_price(reranker, at)
        except UnpricedModelError:
            problems.append(
                f"RETRIEVAL_RERANKER_MODEL={reranker.model} "
                f"({reranker.provider}, {reranker.service_tier})"
            )
        else:
            if priced.kind is not ModelKind.RERANKING:
                problems.append(
                    f"RETRIEVAL_RERANKER_MODEL={reranker.model} is catalogued as "
                    f"{priced.kind.value}, not reranking"
                )
    return problems


def require_priced(settings: AppSettings, catalog: PriceCatalog, at: datetime) -> None:
    """Raise `UnpricedConfigurationError` where any configured model is unpriced."""
    problems = configuration_problems(settings, catalog, at)
    if problems:
        raise UnpricedConfigurationError(problems)


__all__ = [
    "UnpricedConfigurationError",
    "configuration_problems",
    "meter_for",
    "require_priced",
]
