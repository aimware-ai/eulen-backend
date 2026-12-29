"""The audio lane: a lecture recording becoming extracted text (§7.6, §7.7, §18.9 Group C).

**No new vendor, and a cost charged exactly.** §7.6 accepts audio from day one with a
transcription route, and nothing upstream provisions a speech vendor. What already exists is
the model gateway (`MODEL_GATEWAY_BASE_URL`): an OpenAI-compatible endpoint whose SDK is already
a dependency and whose credential is already resolved per request from a reference (§21.1),
with an `/audio/transcriptions` route. So the transcription route is a model name on an account
Eulen already holds — the same reasoning §32.70 applied to diagrams.

**Billed per second of audio, and charged per second of audio** (§18.3, §18.6). The provider
prices a transcription model by input seconds, so the model has a `transcription` entry in
`eulen/accounts/pricing/catalog.toml`, the recording's own duration is cleared against the
cost ceiling before it is sent (`Pipeline.billing_bound`), and the student is charged the
duration the provider reports it billed, rounded up to the second. A transcription whose duration
is not reported is refused rather than served for free.

**A transcription is not a `Purpose`** (§9.4, §32.72). §9.4's enum classifies request-path
model calls; a transcription's ledger line is its own kind (`LineKind.TRANSCRIPTION`), filed
under the attachment action that caused it.

**Configuration is not availability** (§32.44). With no transcription model configured, this
engine reports unavailable, the accepted-type registry stops offering audio, and
`GET /v1/capabilities/attachments` never publishes a type the deployment cannot process —
§7.6's property 1 doing exactly what it exists to do rather than a student discovering it on
a 200 MB upload.

**No pages, no rectangles, and a time where the provider gave one.** Audio has no page 3, and
§10.4's rectangle addressing belongs to the paginated corpus. What a citation to a transcript
carries is the verbatim span, which §10.12's substring check verifies against the chunk exactly as
it does for a web page. A block also says when the recording reaches it, from the segments
`verbose_json` answers with (§16.1). The gateway sends them only where the provider it routed to
does, so a transcript without them is kept without times rather than refused.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
from bisect import bisect_right
from collections.abc import Sequence
from typing import Any, Final

import httpx2

from eulen.inference.client import (
    GATEWAY_DATA_POLICY,
    CredentialReference,
    may_have_been_billed,
    may_retry,
    translate,
)
from eulen.knowledge.ingestion.hardening import RecordingBytes
from eulen.knowledge.ingestion.parsers import (
    BlockKind,
    DocumentParseError,
    ParsedBlock,
    ParsedDocument,
)

logger = logging.getLogger(__name__)

TRANSCRIPTION_ENGINE: Final = "transcription"

TRANSCRIPTION_ATTEMPTS: Final = 3
"""The first send and two retries: what the SDK's own default gave, now counted (§32.110)."""


def _backoff(attempt: int) -> float:
    return min(2.0**attempt, 8.0)


def recording_seconds(data: bytes) -> int:
    """A recording's own duration, rounded up: the most a transcription of it can be billed.

    An MP3 and a WAV are asked for their sound alone and not for their ID3 tag. `mutagen` copies
    the rest of a tag once for each entry in it, so a small file built for it takes hours.

    Raises `DocumentParseError` for a container whose length cannot be read, as the
    pipeline's bound does before anything is billed (`Pipeline.billing_bound`).
    """
    import mutagen
    from mutagen.mp3 import MPEGInfo
    from mutagen.wave import WaveStreamInfo

    recording = RecordingBytes(data)
    info: Any
    try:
        if data.startswith(b"RIFF"):
            info = WaveStreamInfo(recording)
        elif data.startswith((b"OggS", b"fLaC")) or data[4:8] == b"ftyp":
            info = getattr(mutagen.File(recording), "info", None)
        else:
            info = MPEGInfo(recording)
    except mutagen.MutagenError as error:
        raise DocumentParseError("audio", "the recording's duration could not be read") from error
    length = getattr(info, "length", None)
    if not isinstance(length, (int, float)) or length <= 0:
        raise DocumentParseError("audio", "the recording's duration could not be read")
    return math.ceil(length)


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


def _timed(text: str, segments: Sequence[Any] | None) -> tuple[ParsedBlock, ...]:
    """The transcript's blocks, each with the time of the segment its first word is in.

    The provider's segments are found in the transcript in order. Where one is not there, or the
    times run backwards, none of them is believed: a time beside the wrong words sends a student to
    the wrong minute of a lecture.
    """
    body = " ".join(text.split())
    offsets: list[int] = []
    starts: list[float] = []
    cursor = 0
    for segment in segments or ():
        words = " ".join(str(getattr(segment, "text", "")).split())
        if not words:
            continue
        start = getattr(segment, "start", None)
        found = body.find(words, cursor)
        if (
            found < 0
            or not isinstance(start, (int, float))
            or not math.isfinite(start)
            or start < (starts[-1] if starts else 0)
        ):
            offsets, starts = [], []
            break
        offsets.append(found)
        starts.append(start)
        cursor = found + len(words)
    return tuple(
        ParsedBlock(
            text=piece,
            kind=BlockKind.TEXT,
            starts_at_seconds=(
                math.floor(starts[max(bisect_right(offsets, position) - 1, 0)]) if starts else None
            ),
        )
        for position, piece in _placed(body)
    )


def _placed(body: str) -> tuple[tuple[int, str], ...]:
    """`body` in pieces near `_SEGMENT_CHARACTERS`, each with where it begins.

    Splits at the last sentence ending inside the window rather than at the window's edge:
    §10.12 verifies a quotation as a literal substring of one chunk, and a boundary through
    the middle of a sentence is a sentence no quotation can be proved against.
    """
    pieces: list[tuple[int, str]] = []
    start = 0
    while start < len(body):
        end = start + _SEGMENT_CHARACTERS
        if end >= len(body):
            pieces.append((start, body[start:]))
            break
        window = body[start:end]
        cut = max(window.rfind(character) for character in _SENTENCE_ENDINGS)
        # A window with no sentence ending is a speaker who has not paused; splitting at the
        # window's edge is then the only option, and it is better than one unbounded block.
        boundary = start + cut + 1 if cut > 0 else end
        pieces.append((start, body[start:boundary]))
        start = boundary
    return tuple(
        (start + len(piece) - len(piece.lstrip()), piece.strip())
        for start, piece in pieces
        if piece.strip()
    )


class TranscriptionEngine:
    """Audio into text, over the model gateway (§7.7).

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
        http_client: httpx2.AsyncClient | None = None,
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
        from openai import AsyncOpenAI, OpenAIError

        client = AsyncOpenAI(
            base_url=self._base_url,
            # The same per-request credential hook the inference client uses (§21.1): the
            # key is resolved on each request from the settings surface and is never a value
            # this object holds.
            api_key=self._resolve,
            timeout=self._timeout,
            http_client=self._http_client,
            # Retried here rather than in the SDK, so each attempt a `5xx` ends is counted:
            # it may be on the invoice, and is recorded at its upper bound (§32.110).
            max_retries=0,
        )
        # The hint is passed only when there is one, through the SDK's own `omit` sentinel
        # rather than as `None`: the parameter accepts a language or nothing at all, and an
        # explicit null would be Eulen asserting an unknown language rather than declining to
        # assert one.
        subtag = (language or "").strip().split("-")[0]
        unconfirmed = 0
        try:
            for attempt in range(TRANSCRIPTION_ATTEMPTS):
                try:
                    response = await self._send(client, data, subtag)
                    break
                except (OpenAIError, ValueError) as error:
                    if may_have_been_billed(translate(error)):
                        unconfirmed += 1
                    if attempt + 1 < TRANSCRIPTION_ATTEMPTS and may_retry(error):
                        await asyncio.sleep(_backoff(attempt))
                        continue
                    # The provider's own message is discarded rather than propagated: §21.1
                    # retains conversations indefinitely and a provider error can echo a
                    # request header. What the failed attempts may have cost travels with it.
                    raise DocumentParseError(
                        TRANSCRIPTION_ENGINE,
                        type(error).__name__,
                        estimated_units=unconfirmed * recording_seconds(data) if unconfirmed else 0,
                    ) from error
        finally:
            await client.close()

        # A transcription whose duration is not reported cannot be charged, and a billed call
        # nobody can charge for is exactly what §18.3 refuses (`eulen.accounts.pricing`):
        # refused as a parse failure, which releases the student's action, rather than served
        # for free. It may still have been billed, so it is on the record as an estimate.
        duration = getattr(response, "duration", None)
        if not isinstance(duration, (int, float)) or duration < 0:
            raise DocumentParseError(
                TRANSCRIPTION_ENGINE,
                "the provider reported no billable duration",
                estimated_units=(unconfirmed + 1) * recording_seconds(data),
            )
        return ParsedDocument(
            blocks=_timed(response.text, getattr(response, "segments", None)),
            engine=TRANSCRIPTION_ENGINE,
            born_digital=False,
            billed_audio_seconds=math.ceil(duration),
            billed_model=self._model,
            # A retried attempt sent the same recording, so the answer's duration estimates it.
            estimated_audio_seconds=unconfirmed * math.ceil(duration),
        )

    async def _send(self, client: Any, data: bytes, subtag: str) -> Any:
        from openai import omit

        stream = io.BytesIO(data)
        # The SDK identifies the format from the filename it is given, and the container was
        # already established by `sniff.py` — so a name is required and is not a claim this
        # module is making about the bytes.
        stream.name = "attachment.audio"
        return await client.audio.transcriptions.create(
            model=self._model or "",
            file=stream,
            # `verbose_json` rather than `text`, because only it reports the segments' times and
            # the duration the provider bills on — the gateway documents it as `duration` in
            # seconds, present under `verbose_json` (`eval/launch/openrouter_pricing.json`).
            response_format="verbose_json",
            language=subtag if subtag else omit,
            # One field holding JSON: this is a form, and the route validates the policy in
            # that shape and ignores the SDK's bracketed one (`probe/42825727336`).
            extra_body={"provider": json.dumps(dict(GATEWAY_DATA_POLICY))},
        )

    async def _resolve(self) -> str:
        return self._credential.resolve()


__all__ = ["TRANSCRIPTION_ENGINE", "TranscriptionEngine", "recording_seconds"]
