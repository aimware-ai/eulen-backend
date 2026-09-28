"""The vision-language document embedder's own route — a second transport beside
`client.py`'s, over the same provider account (§33.1 item 5, §9.1, §9.3).

**A second file, not a method on `InferenceClient`.** `client.py` is built entirely around
the OpenAI-compatible route through the `openai` SDK — chat completions and text
embeddings alike. The confirmed visual model answers on DeepInfra's *native*
`/v1/inference/{model}` route instead, with a request shape (`multimodal_inputs`) the SDK
has no vocabulary for: the OpenAI-compatible embeddings route was tried against this model
and refused the request (`eval/launch/pixel_retrieval.json`'s `model_capability_verified`
— a base64 data URI sent through `/v1/openai/embeddings` tokenises as ~10,241 text tokens
against a 10,240-token context and the model never sees an image). Bolting a second wire
protocol onto a class whose every method assumes the SDK would make `client.py` describe
two providers under one name; this module describes the one route that is genuinely
different, and reuses `client.py`'s credential and error-taxonomy machinery rather than
inventing a second copy of either.

**The request contract is not guessed.** It is exactly what
`eval/launch/pixel_retrieval.json`'s `model_capability_verified.request_contract` recorded
from the provider's own validator, and exactly what both experimental runs
(`eval/pixel/books-v1/report.json`, `eval/pixel/confirmatory-v1/report.json`) sent —
`{"multimodal_inputs": [{"role": "document" | "query", "content": [...]}]}`, `image_url`
for the page, `text` for the page's own extracted text where the confirmed `visual_text`
formulation includes it.

**§9.3's ordering still holds**: capability, then credential, then payload, then network.
Retried on the same transient statuses `tools/pixel_retrieval.py:VisualClient` measured
under (429, 500, 502, 503, 504) with the same exponential backoff, because that retry
behaviour is part of what the confirmatory run's latency numbers actually reflect — not
a new policy invented for production.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final, Protocol, runtime_checkable

import httpx2

from eulen.inference.client import (
    CapabilityState,
    CredentialReference,
    ProviderError,
    ProviderRejectedRequestError,
    ProviderTimeoutError,
    WireContractViolationError,
)

logger = logging.getLogger(__name__)

RETRYABLE_STATUSES: Final = frozenset({429, 500, 502, 503, 504})
"""Transient statuses worth a retry — `tools/pixel_retrieval.py:VisualClient.embed`'s own
set, carried forward so production retries under the same policy both experimental runs
measured latency under."""

BACKOFF_BASE_SECONDS: Final = 2.0
"""Exponential backoff base: attempt *n* waits `2**n` seconds, unchanged from the tool
both runs used."""


class EmbedRole(StrEnum):
    """Which side of the model's chat template one call is on.

    The model's template adds `passage: ` for `document` and `query: ` for `query` by
    role (`eval/launch/pixel_retrieval.json`) — a `user` role gets neither, so the role is
    not a formatting detail but part of what makes the two sides of a query comparable in
    the embedding space.
    """

    DOCUMENT = "document"
    QUERY = "query"


@dataclass(frozen=True, slots=True)
class PageEmbeddingResult:
    """One page's (or query's) embedding, and what it cost.

    `input_tokens` travels with the vector rather than being discarded, because it is the
    number a caller needs to log or (for the ingestion path's bulk cost) to price — see
    `eulen/knowledge/ingest.py:build_page_embedder`.
    """

    vector: tuple[float, ...]
    input_tokens: int


def _image_data_uri(image: bytes, *, long_side: int, jpeg_quality: int) -> str:
    """A rendered page, bounded to what the model can use, as a JPEG data URI.

    Unchanged from `tools/pixel_retrieval.py:jpeg` — the model tiles into at most six
    512-pixel tiles plus a thumbnail, so detail beyond `long_side` is discarded by the
    model itself, and sending it would be bandwidth rather than signal.
    """
    from PIL import Image

    picture = Image.open(io.BytesIO(image)).convert("RGB")
    picture.thumbnail((long_side, long_side))
    buffer = io.BytesIO()
    picture.save(buffer, format="JPEG", quality=jpeg_quality)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _document_message(
    image_uri: str, text: str | None, *, page_text_characters: int
) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "image_url", "image_url": {"url": image_uri}}]
    if text:
        content.append({"type": "text", "text": text[:page_text_characters]})
    return {"role": EmbedRole.DOCUMENT.value, "content": content}


def _query_message(text: str) -> dict[str, Any]:
    return {"role": EmbedRole.QUERY.value, "content": [{"type": "text", "text": text}]}


@runtime_checkable
class VisualEmbedder(Protocol):
    """What `VisualPageSource` asks a visual embedder for — narrow on purpose, matching
    `rerank.py`'s `Reranker` and `sources.py`'s `Source`: a consumer depends on the
    question it needs answered, not on `VisualEmbeddingClient`'s own transport, retry
    policy or connection pool. That is what lets a test substitute a fake without
    reaching for the real HTTP client, and what would let a second transport (a
    self-hosted model, a different provider) implement this interface without
    `VisualPageSource` changing at all.
    """

    @property
    def is_configured(self) -> bool: ...

    async def embed_document(self, *, image: bytes, text: str | None) -> PageEmbeddingResult: ...

    async def embed_query(self, text: str) -> PageEmbeddingResult: ...


@dataclass(slots=True)
class VisualEmbeddingClient:
    """The confirmed vision-language document embedder, over its own native route.

    One instance per process, holding the shared `httpx2.AsyncClient` every other rung's
    HTTP traffic uses where one is supplied — the same seam `InferenceClient` accepts one
    through, for the same reason: §29.3's recorded-fixture testing needs a transport it can
    intercept, and a deployment builds and owns its own connection pool otherwise.
    """

    base_url: str | None
    model: str | None
    credential: CredentialReference
    timeout_seconds: float
    max_retries: int
    image_long_side: int
    jpeg_quality: int
    page_text_characters: int
    http_client: httpx2.AsyncClient | None = None
    _owns_client: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.http_client is None:
            self.http_client = httpx2.AsyncClient(timeout=self.timeout_seconds)
            self._owns_client = True

    def capability(self) -> CapabilityState:
        """Whether a visual embedder is configured at all (§32.44). Costs no I/O.

        Mirrors `InferenceClient.capability`: a `None` model or base URL is the
        `absent` state `VisualPageSource` reads to skip straight to the existing hybrid
        ranking, never a `None`-checked exception every caller must catch.
        """
        return (
            CapabilityState.OK
            if self.base_url is not None and self.model is not None
            else CapabilityState.ABSENT
        )

    @property
    def is_configured(self) -> bool:
        return self.capability() is CapabilityState.OK

    async def embed_document(self, *, image: bytes, text: str | None) -> PageEmbeddingResult:
        """One rendered page, in the confirmed `visual_text` formulation.

        `text` is the page's own extracted text — omitted (not padded with an empty
        string) where a page carries none, exactly as `tools/pixel_retrieval.py`'s
        `visual+text` arm built its document message.
        """
        uri = _image_data_uri(image, long_side=self.image_long_side, jpeg_quality=self.jpeg_quality)
        message = _document_message(uri, text, page_text_characters=self.page_text_characters)
        return await self._embed(message)

    async def embed_query(self, text: str) -> PageEmbeddingResult:
        """The student's turn, embedded in the same space as `embed_document`'s pages."""
        return await self._embed(_query_message(text))

    async def _embed(self, message: dict[str, Any]) -> PageEmbeddingResult:
        if self.base_url is None or self.model is None:
            raise VisualEmbeddingNotConfiguredError
        key = self.credential.resolve()
        assert self.http_client is not None  # narrowed by __post_init__
        route = f"{self.base_url.rstrip('/')}/{self.model}"

        last_status: int | None = None
        last_body = ""
        for attempt in range(1, self.max_retries + 2):
            try:
                response = await self.http_client.post(
                    route,
                    headers={"Authorization": f"Bearer {key}"},
                    json={"multimodal_inputs": [message]},
                )
            except httpx2.TimeoutException as error:
                raise ProviderTimeoutError(
                    "The visual embedder did not answer inside the configured timeout."
                ) from error
            except httpx2.HTTPError as error:
                raise ProviderError(f"The visual embedder call failed: {error}") from error

            if response.status_code == 200:
                body = response.json()
                embeddings = body.get("embeddings")
                if not embeddings or not isinstance(embeddings, list):
                    raise WireContractViolationError(
                        "The visual embedder returned no embedding, so this call cannot "
                        "be used for ranking."
                    )
                reported = body.get("input_tokens")
                if not isinstance(reported, int) or reported < 0:
                    # A billed call whose cost cannot be stated: charging nothing would make it
                    # free by accident, and every caller already degrades on this (§11.6).
                    raise WireContractViolationError(
                        "The visual embedder reported no input token count, so this call "
                        "cannot be charged (§18.9)."
                    )
                return PageEmbeddingResult(
                    vector=tuple(float(value) for value in embeddings[0]),
                    input_tokens=reported,
                )

            last_status, last_body = response.status_code, response.text[:200]
            if response.status_code not in RETRYABLE_STATUSES or attempt == self.max_retries + 1:
                break
            await asyncio.sleep(BACKOFF_BASE_SECONDS**attempt)

        if last_status is not None and last_status < 500 and last_status != 429:
            raise ProviderRejectedRequestError(
                last_status,
                f"The visual embedder rejected the request ({last_status}): {last_body}",
            )
        raise ProviderError(
            f"The visual embedder answered {last_status} after {self.max_retries + 1} "
            f"attempts: {last_body}"
        )

    async def aclose(self) -> None:
        """Release the connection pool this client opened for itself, if any.

        Never closes a shared client it did not open — the same rule `InferenceClient`
        follows for an injected `http_client`, because closing a pool a caller still owns
        would break every other user of it.
        """
        if self._owns_client and self.http_client is not None:
            await self.http_client.aclose()


class VisualEmbeddingNotConfiguredError(ProviderError):
    """A visual-embedding call was attempted with no model configured (§32.44).

    Reachable only where a caller skipped the `capability()` check — every production
    path (`VisualPageSource`, `eulen/knowledge/ingest.py:build_page_embedder`) checks
    first and degrades rather than reaching this."""

    def __init__(self) -> None:
        super().__init__(
            "VISUAL_EMBEDDING_MODEL is not configured, so there is no visual-ranking "
            "endpoint to reach. Set it, or run only the paths that do not need one."
        )


__all__ = [
    "EmbedRole",
    "PageEmbeddingResult",
    "VisualEmbedder",
    "VisualEmbeddingClient",
    "VisualEmbeddingNotConfiguredError",
]
