"""Which account bills each configured model (§18.3, §10.5).

A deployment holds two provider accounts: the chat model's own lab (`INFERENCE_PROVIDER`) and
the model gateway that serves every other model (`MODEL_GATEWAY_PROVIDER`). The provider half
of a price key — and the spend-fuse account a call counts against — follows the account a
model is reached through, so this module names, once, which models the gateway serves.

**The reranker is billed only where it is hosted.** With no gateway configured, a configured
reranker runs on the request host's own CPU (`rerank.build`), which no account bills per token:
it is then served without metering and without a catalog lookup, because there is no per-call
bill to charge or to refuse.
"""

from __future__ import annotations

from config.base import AppSettings
from eulen.accounts.pricing.catalog import ModelKey


def gateway_models(settings: AppSettings) -> dict[str, str]:
    """Every configured model the gateway bills, mapped to the gateway's provider name.

    Shaped as `Meter`'s `providers` argument. The reranker is included only where it is
    hosted on the gateway (`reranker_key`).
    """
    models = [
        settings.embedding_model,
        settings.visual_embedding_model,
        settings.transcription_model,
    ]
    if reranker_key(settings) is not None:
        models.append(settings.retrieval_reranker_model)
    return {model: settings.model_gateway_provider for model in models if model}


def reranker_key(settings: AppSettings) -> ModelKey | None:
    """The price key a configured reranker bills under, or `None` where nothing is billed.

    `None` covers every case with no per-token bill to reason about: no model configured, or
    no gateway to host it, in which case `rerank.build` runs it locally. The caller then
    neither charges for the stage nor gates it on the catalog — it still runs, and
    `rerank.build` still returns a real stage rather than a branch at each call site.
    """
    model = settings.retrieval_reranker_model
    if not model or not settings.model_gateway_base_url:
        return None
    return ModelKey(settings.model_gateway_provider, model, settings.inference_service_tier)


__all__ = ["gateway_models", "reranker_key"]
