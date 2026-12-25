"""The shipping turn path, for the harnesses that drive it, with only the provider recorded.

`thinking_effort`, `layout_ab`, `gold_answers` and `economics_calibration measure` exist
to put real turns through `TurnRunner` — classification, descent,
assembly, streaming, metering, settlement — on a scratch database. Tested here the same way
`tests/eulen/chat/conftest.py` tests a route: the database, Redis, admission, metering and
the runner are the real ones, and the one thing replaced is the inference client, whose
provider answers in-process in its own wire shape (§29.3). What these prove is the harness
and its wiring, never a model's behaviour.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any, Final

import httpx2
import pytest

from config.base import AppSettings
from eulen.accounts.reasoning import reasoning_levels
from eulen.inference import runtime as inference_runtime
from eulen.inference.client import CredentialReference, InferenceClient
from eulen.knowledge.external.pacing import KNOWN_VENDORS
from tests.eulen.inference.conftest import API_KEY, MODEL

BASE_URL = "https://inference.recorded/v1"


def harness_settings(api_settings: AppSettings) -> AppSettings:
    """The suite's real Postgres and Redis, a configured route, and no outbound vendor."""
    return api_settings.model_copy(
        update={
            "inference_base_url": BASE_URL,
            "inference_model": MODEL,
            "inference_api_key": API_KEY,
            "disabled_retrieval_providers": tuple(sorted(KNOWN_VENDORS)),
            "embedding_model": None,
        }
    )


def recorded_route(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx2.Request], httpx2.Response]
) -> None:
    """Every inference client the process builds answers from `handler`.

    The production builder's own `http_client` seam is accepted and replaced: whatever pool a
    caller hands in, the recorded provider is the one that answers.
    """

    def build(
        settings: AppSettings,
        *,
        max_output_tokens: Mapping[str, int] | None = None,
        http_client: httpx2.AsyncClient | None = None,
    ) -> InferenceClient:
        return InferenceClient(
            base_url=settings.inference_base_url,
            model=settings.inference_model,
            credential=CredentialReference(
                entry_point=inference_runtime.CREDENTIAL_ENTRY_POINT,
                read=lambda: settings.inference_api_key,
            ),
            timeout_seconds=10.0,
            max_retries=0,
            attachment_byte_budget=settings.inference_attachment_byte_budget,
            max_output_tokens=(
                max_output_tokens
                if max_output_tokens is not None
                else inference_runtime.output_caps(settings)
            ),
            context_window_tokens=settings.inference_context_window_tokens,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
            levels=reasoning_levels(settings),
        )

    monkeypatch.setattr(inference_runtime, "build_inference_client", build)
    monkeypatch.setattr(inference_runtime, "build_gateway_client", build)


ANSWER = "Photosynthesis converts light energy into chemical energy [1]."


class Provider:
    """The route, answering each call by the purpose the client declared on it.

    The router's structured call gets a real `RoutingDecision`, so a turn descends and
    grounds exactly as `needs_retrieval` says; a streamed generation gets an answer with the
    provider's own usage frames; an embedding gets a vector at the dimension this product's
    columns hold; every other call (title, memory, a corrective regeneration) gets a plain
    completion. Every request is kept, so a test can read what went out.

    **`remembered` is the judge's answer**, and `None` is the answer a measurement without an
    embedding model wants: the prose completion is not a `MemoryJudgements`, so nothing is
    remembered, nothing is enqueued to embed, and the turns measured are the ones a
    deployment with no embedder sends.
    """

    def __init__(
        self,
        *,
        needs_retrieval: bool = True,
        failing: frozenset[str] = frozenset(),
        remembered: str | None = None,
    ):
        from eulen.knowledge.routing import RoutingDecision

        self.routing = RoutingDecision(needs_retrieval=needs_retrieval, detected_language="en")
        self.failing = failing
        self.remembered = remembered
        self.requests: list[httpx2.Request] = []

    def purposes(self) -> list[str]:
        return [request.headers.get("X-Eulen-Purpose", "") for request in self.requests]

    def bodies(self, purpose: str) -> list[dict[str, Any]]:
        return [
            json.loads(request.content)
            for request in self.requests
            if request.headers.get("X-Eulen-Purpose") == purpose
        ]

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        from tests.eulen.inference.conftest import (
            chunk_payload,
            completion_payload,
            stream_response,
            usage_payload,
        )

        self.requests.append(request)
        purpose = request.headers.get("X-Eulen-Purpose", "")
        if purpose in self.failing:
            return httpx2.Response(503, json={"error": "unavailable"})
        body: dict[str, Any] = json.loads(request.content)
        if request.url.path.endswith("/embeddings"):
            return httpx2.Response(200, json=_embedding_payload(len(body.get("input") or ())))
        if body.get("stream"):
            return stream_response(
                [
                    chunk_payload(delta={"content": ANSWER}),
                    chunk_payload(delta={}, finish_reason="stop"),
                    chunk_payload(usage=usage_payload(prompt_tokens=400, completion_tokens=20)),
                ]
            )
        if purpose == "router":
            return httpx2.Response(
                200, json=completion_payload(content=self.routing.model_dump_json())
            )
        if purpose == "memory_lifecycle" and self.remembered is not None:
            from eulen.memory.lifecycle import MemoryAction
            from eulen.memory.models import MemoryCategory

            return httpx2.Response(
                200,
                json=completion_payload(
                    content=json.dumps(
                        {
                            "operations": [
                                {
                                    "action": MemoryAction.ADD.value,
                                    "content": self.remembered,
                                    "category": MemoryCategory.PROFILE_FACT.value,
                                }
                            ]
                        }
                    )
                ),
            )
        return httpx2.Response(200, json=completion_payload(content=ANSWER))


EMBEDDING_PROMPT_TOKENS: Final = 64
"""A short fact's token count, as the provider would report it — non-zero, because a `usage`
block of zero would let a measurement pass while charging nothing."""


def _embedding_payload(inputs: int) -> dict[str, Any]:
    """The provider's embedding shape, at the dimension this product's columns hold (§32.14).

    The `usage` block is carried because an embedding without one is a contract violation
    (`InferenceClient.embed`) — it could not be charged (§18.9).
    """
    from eulen.knowledge.models import EMBEDDING_DIMENSIONS

    vector = [1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1)
    tokens = EMBEDDING_PROMPT_TOKENS * inputs
    return {
        "object": "list",
        "data": [
            {"object": "embedding", "index": index, "embedding": vector} for index in range(inputs)
        ],
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
    }
