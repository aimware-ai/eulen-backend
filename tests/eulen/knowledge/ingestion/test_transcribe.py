"""The audio lane: §7.6's day-one accepted type, over the endpoint Eulen already uses.

**No new vendor and no new cost line.** Nothing upstream provisions a speech vendor — §27's
manifest names none, §30.2's managed dependencies list none, §18.9's register carries no
transcription row — and what already exists is an OpenAI-compatible endpoint whose SDK is a
dependency and whose credential is already resolved per request from a reference. So the audio
route is a model name on that endpoint, which is the same reasoning §32.70 applied to
diagrams.

**Configuration is not availability** (§32.44). With no transcription model configured this
engine reports unavailable, the accepted-type registry stops offering audio, and
`GET /v1/capabilities/attachments` never publishes a type the deployment cannot process —
rather than a student discovering it after a 200 MB upload.
"""

from __future__ import annotations

import math

import httpx2
import pytest

from eulen.inference.client import CredentialReference
from eulen.knowledge.ingestion.chunking import chunk
from eulen.knowledge.ingestion.parsers import DocumentParseError, ParsedDocument
from eulen.knowledge.ingestion.transcribe import (
    TRANSCRIPTION_ATTEMPTS,
    TRANSCRIPTION_ENGINE,
    TranscriptionEngine,
)

TRANSCRIPT = (
    "Good morning. Today we are covering oxidative phosphorylation. "
    "The electron transport chain establishes a proton gradient across the inner "
    "mitochondrial membrane, and ATP synthase couples its dissipation to the "
    "phosphorylation of ADP. "
)


def _credential() -> CredentialReference:
    return CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: "k" * 32)


def _engine(
    *,
    base_url: str | None = "https://inference.test/v1",
    model: str | None = "whisper-large-v3",
) -> TranscriptionEngine:
    return TranscriptionEngine(
        base_url=base_url,
        model=model,
        credential=_credential(),
        timeout_seconds=5.0,
    )


# --------------------------------------------------------------------- availability ---


def test_no_model_means_the_route_is_not_served() -> None:
    assert not _engine(model=None).available()


def test_no_endpoint_means_the_route_is_not_served() -> None:
    """Both, because either alone is a half-configuration that would fail on first use."""
    assert not _engine(base_url=None).available()


def test_both_configured_means_the_route_is_served() -> None:
    assert _engine().available()


def test_an_unconfigured_engine_refuses_rather_than_calling_anything() -> None:
    """A refusal rather than a crash, so an upload that reached here ends as an honest
    `failed` status naming the reason."""
    with pytest.raises(DocumentParseError, match="no transcription model"):
        _engine(model=None).parse(b"ID3 audio bytes")


def test_the_engine_names_itself_for_the_parse_engine_column() -> None:
    """`corpus_documents.parse_engine` records which engine read a document, and §10.3.4's
    per-engine attribution depends on the name being stable."""
    assert _engine().name == TRANSCRIPTION_ENGINE


# ---------------------------------------------------------------------- the segments ---


def _segments(text: str) -> tuple[str, ...]:
    """How a transcript the provider sent without times is split."""
    from eulen.knowledge.ingestion.transcribe import _timed

    return tuple(block.text for block in _timed(text, None))


def test_a_short_transcript_is_one_segment() -> None:
    assert _segments("A single sentence.") == ("A single sentence.",)


def test_an_empty_transcript_produces_nothing() -> None:
    """A recording with no speech is a real file with nothing quotable, which the pipeline
    reports as `no_content` rather than as a failed parse."""
    assert _segments("   ") == ()


def test_a_long_transcript_is_split_at_sentence_boundaries() -> None:
    """§10.12 verifies a quotation as a literal substring of one chunk, so a boundary through
    the middle of a sentence is a sentence no quotation can be proved against."""
    segments = _segments(TRANSCRIPT * 12)

    assert len(segments) > 1
    assert all(segment.rstrip().endswith((".", "?", "!")) for segment in segments[:-1])


def test_arabic_sentence_endings_are_boundaries_too() -> None:
    """§22.1 makes the two languages equal, and splitting Arabic on Latin punctuation alone
    would cut it wherever a Latin character happened to appear."""
    arabic = "الميتوكوندريا هي موقع الفسفرة التأكسدية۔ " * 60

    segments = _segments(arabic)

    assert len(segments) > 1
    assert all("۔" in segment for segment in segments)


def test_a_speaker_who_never_pauses_is_still_bounded() -> None:
    """A window with no sentence ending is a speaker who has not paused; splitting at the
    window's edge is then the only option, and it beats one unbounded block."""
    unbroken = "word " * 2000

    segments = _segments(unbroken)

    assert len(segments) > 1
    assert all(len(segment) <= 1_400 for segment in segments)


# ------------------------------------------------------------------- the transcription ---


DURATION = 61.2
"""Seconds of audio the recorded provider reports having transcribed."""


def test_the_billed_duration_is_read_from_the_provider_and_rounded_up() -> None:
    """§18.9: a transcription is charged per second the provider billed, so the engine asks
    for the shape that reports them and keeps the figure, rounded up to the second."""
    seen: dict[str, str] = {}
    document = _transcribing(TRANSCRIPT, seen=seen).parse(b"ID3 audio bytes", language="en")

    assert "verbose_json" in seen["body"]
    assert document.billed_audio_seconds == 62
    assert document.billed_model == "whisper-large-v3"


def _spoken(*segments: tuple[float, str], text: str | None = None) -> ParsedDocument:
    """What the engine makes of a `verbose_json` answer with these segments."""
    body = {
        "task": "transcribe",
        "text": " ".join(words for _, words in segments) if text is None else text,
        "duration": DURATION,
        "segments": [
            {"id": index, "start": start, "end": start + 4.0, "text": f" {words}"}
            for index, (start, words) in enumerate(segments)
        ],
    }
    return _transcribing(TRANSCRIPT, handler=lambda _: httpx2.Response(200, json=body)).parse(
        _recording(), language="en"
    )


def test_each_part_of_a_transcript_says_when_it_is_reached() -> None:
    sentence = "The electron transport chain builds a gradient across the membrane."
    parsed = _spoken(*((index * 5.9, sentence) for index in range(40)))

    starts = [block.starts_at_seconds for block in parsed.blocks]
    assert len(starts) > 1
    # Each part opens with a sentence, and each sentence takes its text and a space.
    offsets = [0]
    for block in parsed.blocks[:-1]:
        offsets.append(offsets[-1] + len(block.text) + 1)
    assert starts == [math.floor(offset // (len(sentence) + 1) * 5.9) for offset in offsets]
    # The times reach the chunks a citation names.
    reached = [piece.starts_at_seconds for piece in chunk(parsed, language="en")]
    assert reached[0] == 0
    assert None not in reached


@pytest.mark.parametrize(
    "answered",
    [
        ((0.0, "Good morning."), (3.0, "Something else.")),
        ((9.0, "Good morning."), (3.0, "Cells.")),
        (),
    ],
)
def test_times_that_do_not_fit_the_words_are_not_used(
    answered: tuple[tuple[float, str], ...],
) -> None:
    """A time beside the wrong words would open a lecture at the wrong minute."""
    parsed = _spoken(*answered, text="Good morning. Cells.")

    assert [(block.text, block.starts_at_seconds) for block in parsed.blocks] == [
        ("Good morning. Cells.", None)
    ]


def test_a_transcript_with_no_billable_duration_is_refused() -> None:
    """A transcription nobody can charge for is refused as a parse failure, which releases
    the student's hold, rather than served for free."""

    def no_duration(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"task": "transcribe", "text": TRANSCRIPT})

    with pytest.raises(DocumentParseError, match="billable duration") as refused:
        _transcribing(TRANSCRIPT, handler=no_duration).parse(_recording(), language="en")

    # Billed or not, the record cannot tell, so it holds the recording's length (§32.110).
    assert refused.value.estimated_units == 2


def test_a_transcript_becomes_unpaginated_blocks() -> None:
    """Audio has no page 3, and §10.4's rectangle addressing belongs to the paginated
    corpus. What a citation to a transcript carries is the verbatim span."""
    document = _transcribing(TRANSCRIPT).parse(b"ID3 audio bytes", language="en")

    assert document.engine == TRANSCRIPTION_ENGINE
    assert not document.born_digital
    assert document.pages == ()
    assert document.blocks
    assert all(block.page is None and block.bbox is None for block in document.blocks)
    assert "electron transport chain" in document.text


def test_the_declared_language_is_passed_as_a_hint() -> None:
    """An Arabic lecture decoded under an English prior is the audio equivalent of §10.3.3's
    third gate firing. A hint rather than a filter: an undeclared language transcribes under
    the model's own detection."""
    seen: dict[str, str] = {}
    engine = _transcribing(TRANSCRIPT, seen=seen)

    engine.parse(b"ID3 audio bytes", language="ar-JO")

    assert 'name="language"' in seen["body"]
    assert "\r\n\r\nar\r\n" in seen["body"]


def test_no_declared_language_sends_no_hint() -> None:
    """An explicit null would be Eulen asserting an unknown language rather than declining to
    assert one."""
    seen: dict[str, str] = {}

    _transcribing(TRANSCRIPT, seen=seen).parse(b"ID3 audio bytes")

    assert 'name="language"' not in seen["body"]


def test_no_provider_may_keep_a_students_recording() -> None:
    """§32.109: sent as one JSON field, the only form the audio route validates."""
    seen: dict[str, str] = {}
    _transcribing(TRANSCRIPT, seen=seen).parse(b"ID3 audio bytes", language=None)

    assert 'name="provider"' in seen["body"]
    assert '{"data_collection": "deny"}' in seen["body"]


def test_a_provider_failure_never_carries_its_own_message() -> None:
    """§21.1: conversations are retained indefinitely and a provider error can echo a request
    header, so what propagates is the exception's type rather than its text."""

    def refuse(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"error": {"message": "invalid api key sk-secret-value"}})

    with pytest.raises(DocumentParseError) as failure:
        _transcribing(TRANSCRIPT, handler=refuse).parse(b"ID3 audio bytes")

    assert "sk-secret-value" not in str(failure.value)
    assert failure.value.estimated_units == 0, "a refusal ran nothing"


def _recording(seconds: int = 2) -> bytes:
    """A real recording of silence, so its length can be read."""
    import io
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(8_000)
        output.writeframes(b"\0\0" * (seconds * 8_000))
    return buffer.getvalue()


def test_an_attempt_a_server_error_ended_is_estimated_beside_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§32.110: retried here rather than in the SDK, so each attempt a `5xx` ends is counted."""
    monkeypatch.setattr("eulen.knowledge.ingestion.transcribe._backoff", lambda _: 0.0)
    replies = [
        httpx2.Response(503, json={"error": "down"}),
        httpx2.Response(200, json={"task": "transcribe", "text": TRANSCRIPT, "duration": DURATION}),
    ]

    parsed = _transcribing(TRANSCRIPT, handler=lambda _: replies.pop(0)).parse(_recording())

    assert parsed.billed_audio_seconds == math.ceil(DURATION)
    assert parsed.estimated_audio_seconds == math.ceil(DURATION)


def test_every_attempt_a_server_error_ended_is_estimated_at_the_recordings_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("eulen.knowledge.ingestion.transcribe._backoff", lambda _: 0.0)
    sent: list[int] = []

    def down(_request: httpx2.Request) -> httpx2.Response:
        sent.append(1)
        return httpx2.Response(503, json={"error": "down"})

    with pytest.raises(DocumentParseError) as failure:
        _transcribing(TRANSCRIPT, handler=down).parse(_recording(seconds=3))

    assert len(sent) == TRANSCRIPTION_ATTEMPTS
    assert failure.value.estimated_units == TRANSCRIPTION_ATTEMPTS * 3


def test_an_answer_cut_off_part_way_is_estimated_at_the_recordings_length() -> None:
    """It may have been billed (§32.110), so it is counted, and it is not sent again."""
    sent: list[int] = []

    def cut_off(_request: httpx2.Request) -> httpx2.Response:
        sent.append(1)
        return httpx2.Response(
            200, content=b'{"text": "Good mor', headers={"content-type": "application/json"}
        )

    with pytest.raises(DocumentParseError) as failure:
        _transcribing(TRANSCRIPT, handler=cut_off).parse(_recording(seconds=3))

    assert len(sent) == 1
    assert failure.value.estimated_units == 3


def _transcribing(
    transcript: str,
    *,
    seen: dict[str, str] | None = None,
    handler: object = None,
) -> TranscriptionEngine:
    """An engine whose SDK transport answers in the provider's own shape.

    The transport rather than the engine is what is stubbed, so the credential hook, the
    multipart assembly and the response handling are all the real code — which is what §29.3
    means by exercising a provider against a recorded fixture.
    """

    def answer(request: httpx2.Request) -> httpx2.Response:
        if seen is not None:
            seen["url"] = str(request.url)
            seen["body"] = request.content.decode("utf-8", errors="replace")
        # `verbose_json`, the shape the engine asks for because only it reports the billed
        # duration (`eval/launch/price_catalog_evidence.json`).
        return httpx2.Response(
            200, json={"task": "transcribe", "text": transcript, "duration": DURATION}
        )

    respond = handler if handler is not None else answer
    return TranscriptionEngine(
        base_url="https://inference.test/v1",
        model="whisper-large-v3",
        credential=_credential(),
        timeout_seconds=5.0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),  # type: ignore[arg-type]
    )
