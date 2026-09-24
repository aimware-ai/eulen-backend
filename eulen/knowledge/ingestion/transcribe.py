"""The audio lane: a lecture recording becoming extracted text (§7.6, §7.7, §18.9 Group C).

**No new vendor and no new cost line.** §7.6 accepts audio from day one with a transcription
route, and nothing upstream provisions a speech vendor — §27's manifest names none, §30.2's
managed dependencies list none, and §18.9's register carries no transcription row. What
already exists is an OpenAI-compatible endpoint at `INFERENCE_BASE_URL` whose SDK is already a
dependency and whose credential is already resolved per request from a reference (§21.1). So
the transcription route is a model name on the endpoint Eulen already talks to, which is the
same reasoning §32.70 applied to diagrams: the cheap option is the one that adds no vendor.

**A transcription is not a `Purpose` and does not want to be** (§9.4, §32.72). §9.4's enum is
closed at twelve members classifying *request-path model calls*, every one of which creates a
`generations` row; transcribing an attachment creates none. The spend is already accounted
for: attachment processing is a metered student action drawing ≈21.65 credits from the general
pool (§18.3), and the platform absorbs the difference exactly as it does for the OCR of an
uploaded scan (§18.9 Group C). Adding an enum member would mean an `ALTER TYPE` for values
that can never appear in the column.

**Configuration is not availability** (§32.44). With no transcription model configured, this
engine reports unavailable, the accepted-type registry stops offering audio, and
`GET /v1/capabilities/attachments` never publishes a type the deployment cannot process —
§7.6's property 1 doing exactly what it exists to do rather than a student discovering it on
a 200 MB upload.

**No pages, no rectangles.** Audio has no page 3, and §10.4's rectangle addressing belongs to
the paginated corpus. What a citation to a transcript carries is the verbatim span, which
§10.12's substring check verifies against the chunk exactly as it does for a web page.
"""

from __future__ import annotations

import asyncio
import io
import logging
from typing import Final

import httpx

from eulen.inference.client import CredentialReference
from eulen.knowledge.ingestion.parsers import (
    BlockKind,
    DocumentParseError,
    ParsedBlock,
    ParsedDocument,
)

logger = logging.getLogger(__name__)

TRANSCRIPTION_ENGINE: Final = "transcription"

_SEGMENT_CHARACTERS: Final = 1_200
"""How much transcript goes into one block before it is split.

A transcript arrives as one unbroken string with no paragraphs to split on, and a block that
is the whole recording is a block that ranks against every query equally and cites nothing
precisely. Splitting on sentence boundaries near this length gives the chunker something to
pack, at roughly the size `chunking.py` targets anyway — so the two agree rather than one
undoing the other.
"""

_SENTENCE_ENDINGS: Final = ".!?۔؟\n"
"""Where a transcript may be split.

Includes the Arabic full stop and question mark, because §22.1 makes the two languages equal
and splitting Arabic on Latin punctuation alone would cut it at whatever Latin character
happened to appear.
"""


def _segments(text: str) -> tuple[str, ...]:
    """A transcript split at sentence boundaries near `_SEGMENT_CHARACTERS`.

    Splits at the last sentence ending inside the window rather than at the window's edge:
    §10.12 verifies a quotation as a literal substring of one chunk, and a boundary through
    the middle of a sentence is a sentence no quotation can be proved against.
    """
    body = " ".join(text.split())
    if not body:
        return ()

    pieces: list[str] = []
    start = 0
    while start < len(body):
        end = start + _SEGMENT_CHARACTERS
        if end >= len(body):
            pieces.append(body[start:].strip())
            break
        window = body[start:end]
        cut = max(window.rfind(character) for character in _SENTENCE_ENDINGS)
        # A window with no sentence ending is a speaker who has not paused; splitting at the
        # window's edge is then the only option, and it is better than one unbounded block.
        boundary = start + cut + 1 if cut > 0 else end
        pieces.append(body[start:boundary].strip())
        start = boundary
    return tuple(piece for piece in pieces if piece)


class TranscriptionEngine:
    """Audio into text, over the endpoint Eulen already uses (§7.7).

    Synchronous `parse`, like every other `DocumentParser`: the pipeline runs parsers through
    `asyncio.to_thread`, and a transcription that awaited inside a thread would need its own
    loop. The SDK call is made on a private loop for the duration of the request, which is
    what `asyncio.run` inside a worker thread does correctly and what an `async def` on this
    protocol could not express.
    """

    def __init__(
        self,
        *,
        base_url: str | None,
        model: str | None,
        credential: CredentialReference,
        timeout_seconds: float,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """`http_client` is the seam §29.3's recorded fixtures reach this engine through.

        The same one `inference/client.py` records: the only honest way to record a fixture
        for a multipart upload is at the transport, because a stub one layer up would verify
        the stub rather than the bytes. Left unset, the SDK builds and owns its own pool,
        which is what every deployment does.
        """
        self._base_url = base_url
        self._model = model
        self._credential = credential
        self._timeout = timeout_seconds
        self._http_client = http_client

    @property
    def name(self) -> str:
        return TRANSCRIPTION_ENGINE

    def available(self) -> bool:
        """Whether an endpoint and a transcription model are both configured (§32.44).

        Both, because either alone is a half-configuration that would fail on first use — and
        §7.6's registry filter turns this answer into whether audio is offered at all.
        """
        return bool(self._base_url and self._model)

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        """Transcribe `data` into §10.4's schema.

        `language` is passed to the provider as a hint where one is declared. It genuinely
        improves recognition on a bilingual corpus — an Arabic lecture decoded under an
        English prior is the audio equivalent of §10.3.3's third gate firing — and it is a
        hint rather than a filter, so an undeclared language transcribes under the model's own
        detection.
        """
        if not self.available():
            raise DocumentParseError(TRANSCRIPTION_ENGINE, "no transcription model is configured")
        return asyncio.run(self._transcribe(data, language))

    async def _transcribe(self, data: bytes, language: str | None) -> ParsedDocument:
        from openai import AsyncOpenAI, OpenAIError, omit

        client = AsyncOpenAI(
            base_url=self._base_url,
            # The same per-request credential hook the inference client uses (§21.1): the
            # key is resolved on each request from the settings surface and is never a value
            # this object holds.
            api_key=self._resolve,
            timeout=self._timeout,
            http_client=self._http_client,
        )
        stream = io.BytesIO(data)
        # The SDK identifies the format from the filename it is given, and the container was
        # already established by `sniff.py` — so a name is required and is not a claim this
        # module is making about the bytes.
        stream.name = "attachment.audio"
        # The hint is passed only when there is one, through the SDK's own `omit` sentinel
        # rather than as `None`: the parameter accepts a language or nothing at all, and an
        # explicit null would be Eulen asserting an unknown language rather than declining to
        # assert one.
        subtag = (language or "").strip().split("-")[0]
        try:
            response = await client.audio.transcriptions.create(
                model=self._model or "",
                file=stream,
                response_format="text",
                language=subtag if subtag else omit,
            )
        except OpenAIError as error:
            # The provider's own message is discarded rather than propagated: §21.1 retains
            # conversations indefinitely and a provider error can echo a request header.
            raise DocumentParseError(TRANSCRIPTION_ENGINE, type(error).__name__) from error
        finally:
            await client.close()

        # `response_format="text"` selects the overload that returns a bare string, which is
        # what the type checker already knows and why there is no object branch here: a route
        # that answered with JSON instead would be answering a request it was not asked.
        blocks = tuple(
            ParsedBlock(text=segment, kind=BlockKind.TEXT) for segment in _segments(response)
        )
        return ParsedDocument(blocks=blocks, engine=TRANSCRIPTION_ENGINE, born_digital=False)

    async def _resolve(self) -> str:
        return self._credential.resolve()


__all__ = ["TRANSCRIPTION_ENGINE", "TranscriptionEngine"]
