"""Which price key a secondary route bills under (§18.3, §10.5).

Most of what the product calls is billed through the deployment's inference account, and
`readiness.meter_for` states that account once. Some calls are not: §10.5's rerank stage is
its own route (`RETRIEVAL_RERANKER_BASE_URL`) on its own contract, and the docs for that
setting say plainly that a self-hosted service may serve it with no per-token bill at all.

**The route decides the provider half of the key, never `INFERENCE_PROVIDER`.** A deployment
serving its text models through one provider and reranking on a DeepInfra route is billed by
DeepInfra for the rerank, and pricing it under the text provider's name would either find no
entry — silently switching the stage off — or, worse, find one that describes a contract
Eulen does not hold. The route is the only evidence of who is charging.

The tier half is `INFERENCE_SERVICE_TIER`, which `config.base` defines as the tier every price
key is billed at. `readiness` then checks the whole key, so a tier the reranker route has no
catalogued price for stops the process instead of degrading the stage quietly.
"""

from __future__ import annotations

from typing import Final
from urllib.parse import urlsplit

from config.base import AppSettings
from eulen.accounts.pricing.catalog import ModelKey

BILLED_RERANK_HOSTS: Final[dict[str, str]] = {"api.deepinfra.com": "deepinfra"}
"""Route hostname → the provider whose published rate prices it.

One entry today. A host is added here only when Eulen holds a per-token contract with it; a
route that is not named — a self-hosted CPU or GPU service, which is the documented
alternative — is served without metering and without a catalog lookup, because there is no
per-call bill to charge or to refuse.
"""


def reranker_key(settings: AppSettings) -> ModelKey | None:
    """The price key a configured reranker bills under, or `None` where nothing is billed.

    `None` covers every case with no per-token bill to reason about: no model configured, no
    route configured, or a host absent from `BILLED_RERANK_HOSTS`. The caller then neither
    charges for the stage nor gates it on the catalog — it still runs, and `rerank.build`
    still returns a real stage rather than a branch at each call site.
    """
    model = settings.retrieval_reranker_model
    if not model:
        return None
    host = (urlsplit(settings.retrieval_reranker_base_url or "").hostname or "").rstrip(".")
    provider = BILLED_RERANK_HOSTS.get(host)
    if provider is None:
        return None
    return ModelKey(provider, model, settings.inference_service_tier)


__all__ = ["BILLED_RERANK_HOSTS", "reranker_key"]
