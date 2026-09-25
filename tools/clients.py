"""The network clients the evaluation tools build, built in one place.

Every measurement harness here talks to the same two kinds of endpoint: vendor HTTP APIs
through `httpx2`, and the inference route through the OpenAI-compatible SDK on the
deployment's own base URL and key. Each tool used to construct both inline, which repeated
the route's credentials in a dozen places and left no way to run a tool's network half
against anything but the live vendors.

These two functions are the only place a tool constructs either, so the tests can answer
every request a tool makes from recorded vendor responses (§29.3's transport-level
fixtures) and exercise the harness end to end without a network.
"""

from __future__ import annotations

from typing import Any

import httpx2
from openai import AsyncOpenAI

from config.base import AppSettings


def web(**options: Any) -> httpx2.AsyncClient:
    """An HTTP client for vendor APIs, with the caller's own headers and timeout."""
    return httpx2.AsyncClient(**options)


def model(settings: AppSettings) -> AsyncOpenAI:
    """The inference route's client, on the deployment's configured base URL and key."""
    return AsyncOpenAI(api_key=settings.inference_api_key, base_url=settings.inference_base_url)
