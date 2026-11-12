"""The network clients the evaluation tools build, built in one place.

Every measurement harness here talks to two kinds of endpoint: vendor HTTP APIs through `httpx2`,
and the model accounts — the chat model's and the gateway's — through the OpenAI-compatible SDK on
the deployment's own base URLs and keys. Each tool used to construct both inline, which repeated the
route's credentials in a dozen places and left no way to run a tool's network half against anything
but the live vendors.

These two functions are the only place a tool constructs either, so the tests can answer
every request a tool makes from recorded vendor responses (§29.3's transport-level
fixtures) and exercise the harness end to end without a network.
"""

from __future__ import annotations

from typing import Any, Final

import httpx2
from openai import AsyncOpenAI

from config.base import AppSettings

EVALUATION_MAX_RETRIES: Final = 6
"""How often an evaluation tool's inference client retries a transient failure.

A turn retries twice (`inference_max_retries`) because a student is waiting. A harness call has
nobody waiting, and a call lost to a transient overload is a judgment the measurement does not
have. The 2026-10-21 English Tier 2 run and the 2026-10-22 Arabic judge validation each lost one
to HTTP 429 `engine_overloaded`, about one call in 600 to 1,600, and the judge validation's
pre-registered audit voids a measurement on a single missing judgment. The SDK backs off from
0.5 s, doubling to 8 s and honouring `retry-after`, so six retries wait about 25 s in all."""


def web(**options: Any) -> httpx2.AsyncClient:
    """An HTTP client for vendor APIs, with the caller's own headers and timeout."""
    return httpx2.AsyncClient(**options)


def model(settings: AppSettings) -> AsyncOpenAI:
    """The chat model's client, on the deployment's configured base URL and key, retrying a
    transient failure `EVALUATION_MAX_RETRIES` times."""
    return AsyncOpenAI(
        api_key=settings.inference_api_key,
        base_url=settings.inference_base_url,
        max_retries=EVALUATION_MAX_RETRIES,
    )


def gateway(settings: AppSettings) -> AsyncOpenAI:
    """The model gateway's client — every model that is not the served chat model, the
    evaluation judges among them — with the same retry policy as `model`."""
    return AsyncOpenAI(
        api_key=settings.model_gateway_api_key,
        base_url=settings.model_gateway_base_url,
        max_retries=EVALUATION_MAX_RETRIES,
    )
