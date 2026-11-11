"""Visual document/query embeddings over the model gateway (§10.5, §33.1 item 5).

The gateway's OpenAI-compatible `POST /embeddings` route takes a multimodal input as one
object per input whose `content` is a list of parts — `{"type": "image_url", ...}` and
`{"type": "text", ...}` — and embeds a page image with its own text into one vector
(https://openrouter.ai/docs/api/reference/embeddings). The retrieval role travels as
`input_type`: `search_document` for a page, `search_query` for a student's turn, which is
what the selected model (`cohere/embed-5-fast`) is trained to distinguish. The output size is
requested explicitly as `dimensions`, because the page column holds exactly that many; a
vector of another length is refused where it would be stored, with its call still charged.

Credential resolution, bounded transient retries and caller-owned HTTP clients are unchanged.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final, Protocol, runtime_checkable

import httpx2

from eulen.inference.client import (
    GATEWAY_DATA_POLICY,
    CapabilityState,
    CredentialReference,
    InferenceError,
    ProviderConnectionLostError,
    ProviderError,
    ProviderRejectedRequestError,
    ProviderServerError,
    ProviderTimeoutError,
    WireContractViolationError,
)

logger = logging.getLogger(__name__)

RETRYABLE_STATUSES: Final = frozenset({429, 500, 502, 503, 504})
SERVER_ERROR: Final = 500
"""The first status a provider may still have billed for (§32.110)."""
"""Transient statuses worth a retry — `tools/pixel_retrieval.py:VisualClient.embed`'s own
set, carried forward so production retries under the same policy both experimental runs
measured latency under."""

BACKOFF_BASE_SECONDS: Final = 2.0
"""Exponential backoff base: attempt *n* waits `2**n` seconds, unchanged from the tool
both runs used."""


class EmbedRole(StrEnum):
    """Which side of retrieval one call is on.

    Asymmetric retrieval embedders place a page and a question differently, so the role is
    not a formatting detail but part of what makes the two sides of a query comparable in
    the embedding space. Sent as the gateway's `input_type` (`provider_input_type`).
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
    retried_attempts: int = 0
    """Attempts a `5xx` ended before this one answered, each recorded too (§32.110)."""


def _image_data_uri(image: bytes, *, long_side: int, jpeg_quality: int) -> str:
    """A rendered page, bounded to what the model can use, as a JPEG data URI.

    Unchanged from `tools/pixel_retrieval.py:jpeg` — the model tiles into at most six
    512-pixel tiles plus a thumbnail, so detail beyond `long_side` is discarded by the
    model itself, and sending it would be bandwidth rather than signal.

    A blocking function, and called as one: `embed_document` runs it through
    `asyncio.to_thread`, because a page's decode, thumbnail and re-encode is CPU work that
    the event loop must not be serving.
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


SERVED_AS: Final[Mapping[str, frozenset[str]]] = {
    "cohere/embed-5-fast": frozenset({"embed-v5.0-fast"}),
    "qwen/qwen3-embedding-4b": frozenset({"Qwen/Qwen3-Embedding-4B"}),
}
"""What the gateway answers a request for each embedder with: the upstream's own name for it
(`eval/stop/validation/evidence/visual-42772203815-1.jsonl`), not the slug that was asked for."""


def served_by(requested: str, answered: object) -> bool:
    """Whether the model named in an answer is the one asked for, under either of its names.

    Vectors from another model live in another space, and ranking against them would be noise
    that looks like a ranking, so an answer from any other model is refused.
    """
    return answered == requested or answered in SERVED_AS.get(requested, frozenset())


def provider_input_type(role: str) -> str:
    """A retrieval role as the gateway's `input_type` names it: `search_document` for a page,
    `search_query` for a question. Shared with `tools/pixel_retrieval.py` so evaluation and
    production send the same request."""
    return "search_document" if role == EmbedRole.DOCUMENT.value else "search_query"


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
    """The configured vision-language document embedder and its gateway transport.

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
    dimensions: int
    """The output size requested from the gateway: the page column's width
    (`knowledge.models.VISUAL_EMBEDDING_DIMENSIONS`). A vector of any other length is refused
    where it would be stored (`knowledge.corpus.storable_embedding`), which still charges the
    call the provider billed."""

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

        **The image preparation runs in a worker thread.** Decoding the PNG, thumbnailing
        it and re-encoding it as JPEG measured 95.7 ms per page
        (`docs/evaluations/tessera/EVALUATION.md` E4), and the ingestion path calls this eight
        pages at a time
        (`visual_embedding_ingest_concurrency`): on the event loop that would block every
        other request in the process for a page's encode, once per page. The work is pure
        CPU over bytes the caller owns and holds no shared state, so a thread is what it is
        for.
        """
        uri = await asyncio.to_thread(
            _image_data_uri, image, long_side=self.image_long_side, jpeg_quality=self.jpeg_quality
        )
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
        route = f"{self.base_url.rstrip('/')}/embeddings"
        payload = {
            "model": self.model,
            "input": [{"content": message["content"]}],
            "input_type": provider_input_type(message["role"]),
            "encoding_format": "float",
            "dimensions": self.dimensions,
            "provider": dict(GATEWAY_DATA_POLICY),
        }

        last_status: int | None = None
        last_body = ""
        retried = 0
        for attempt in range(1, self.max_retries + 2):
            try:
                response = await self.http_client.post(
                    route,
                    headers={"Authorization": f"Bearer {key}"},
                    json=payload,
                    timeout=self.timeout_seconds,
                )
            except httpx2.TimeoutException as error:
                timed_out = ProviderTimeoutError(
                    "The visual embedder did not answer inside the configured timeout."
                )
                timed_out.retried_attempts = retried
                raise timed_out from error
            except (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout) as error:
                unreached = ProviderError(f"The visual embedder could not be reached: {error}")
                unreached.retried_attempts = retried
                raise unreached from error
            except httpx2.HTTPError as error:
                lost = ProviderConnectionLostError(f"The visual embedder call failed: {error}")
                lost.retried_attempts = retried
                raise lost from error

            if response.status_code == 200:
                body = response.json()
                if not isinstance(body, dict):
                    raise WireContractViolationError("The visual embedding response is invalid.")
                data = body.get("data")
                if (
                    not served_by(self.model, body.get("model"))
                    or not isinstance(data, list)
                    or len(data) != 1
                    or not isinstance(data[0], dict)
                    or type(data[0].get("index")) is not int
                    or data[0].get("index") != 0
                ):
                    raise WireContractViolationError("The visual embedding response is invalid.")
                embeddings: Any = [data[0].get("embedding")]
                usage = body.get("usage")
                reported = usage.get("prompt_tokens") if isinstance(usage, dict) else None
                if (
                    not isinstance(embeddings, list)
                    or len(embeddings) != 1
                    or not isinstance(embeddings[0], list)
                    or not embeddings[0]
                ):
                    raise WireContractViolationError(
                        "The visual embedder returned no embedding, so this call cannot "
                        "be used for ranking."
                    )
                if type(reported) is not int or reported < 0:
                    # A billed call whose cost cannot be stated: charging nothing would make it
                    # free by accident, and every caller already degrades on this (§11.6).
                    raise WireContractViolationError(
                        "The visual embedder reported no input token count, so this call "
                        "cannot be charged (§18.9)."
                    )
                if any(
                    type(value) not in (int, float) or not math.isfinite(value)
                    for value in embeddings[0]
                ) or not any(embeddings[0]):
                    raise WireContractViolationError(
                        "The visual embedder returned an invalid vector."
                    )
                return PageEmbeddingResult(
                    vector=tuple(float(value) for value in embeddings[0]),
                    input_tokens=reported,
                    retried_attempts=retried,
                )

            last_status, last_body = response.status_code, response.text[:200]
            if response.status_code not in RETRYABLE_STATUSES or attempt == self.max_retries + 1:
                break
            if response.status_code >= SERVER_ERROR:
                retried += 1
            await asyncio.sleep(BACKOFF_BASE_SECONDS**attempt)

        failure: InferenceError
        if last_status is not None and last_status < SERVER_ERROR and last_status != 429:
            failure = ProviderRejectedRequestError(
                last_status,
                f"The visual embedder rejected the request ({last_status}): {last_body}",
            )
        elif last_status is not None and last_status >= SERVER_ERROR:
            failure = ProviderServerError(
                f"The visual embedder answered {last_status} after {self.max_retries + 1} "
                f"attempts: {last_body}"
            )
        else:
            failure = ProviderError(
                f"The visual embedder answered {last_status} after {self.max_retries + 1} "
                f"attempts: {last_body}"
            )
        failure.retried_attempts = retried
        raise failure

    @property
    def max_attempts(self) -> int:
        """The most times one embedding may be sent: the first attempt and every retry."""
        return self.max_retries + 1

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
    "provider_input_type",
]
