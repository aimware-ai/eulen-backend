"""Decode canaries: a type is offered only if this process can be seen decoding it (§7.6's
first property, §32.44).

**The rule.** The composer never offers a type the backend cannot process (§7.6). Until now that
was answered by *presence*: an importable module, a configured endpoint. Presence is not
ability. A wheel whose native library failed to load imports fine and fails on the first
upload; a Pillow built without WebP reports the type and raises on the file; a PDF stack with
one of its three native libraries missing sanitises, probes and then crashes at the renderer.
Each of those is a type every upload of which fails after the student has waited for it, which is
exactly the state the registry exists to make unreachable.

**So each row can name a canary**, and the row is offered only if the canary passed in this
process: a few hundred bytes of the real format, pushed through the real decoder the pipeline
would use. It runs once per process, on the first question that needs it (the capabilities
endpoint, or a worker's first upload), costs milliseconds, and its result is cached. A failure is
logged once as a warning naming the canary and withdraws every row that names it — the
deployment keeps serving everything else, which is what `for_routes` already does for an absent
engine.

**Embedded where the decoder is the thing under test, generated where it is not.** The HEIC,
JPEG, PNG and WebP samples are bytes (encoded once, reproducibly, from a 16×16 test card) because
the decoder cannot be asked to produce its own input — `pi-heif` has no encoder by design, and a
Pillow that cannot decode WebP may well be unable to encode it. The PDF, workbook and recording
are built in-process from the same libraries the pipeline uses, because there the library's own
writer is the more honest fixture.

**What this does not cover, and what does.** It proves the *decoders*. Docling's layout models
download on first use and cannot be asked from a canary, so DOCX and PPTX are covered by a
declared requirement (`AcceptedType.requires`) and, in CI, by
`tests/eulen/knowledge/ingestion/test_decoders.py`, which pushes a real file of every offered
type through the real pipeline in an environment with every dependency group installed. That test
is the proof that the list is true; this module is what keeps a deployment from publishing a list
its own image cannot honour.
"""

from __future__ import annotations

import base64
import io
import logging
import threading
import wave
from collections.abc import Callable
from typing import Final

logger = logging.getLogger(__name__)

HEIC_CANARY: Final = base64.b64decode(
    "AAAAHGZ0eXBoZWljAAAAAG1pZjFoZWljbWlhZgAAAX1tZXRhAAAAAAAAACFoZGxyAAAAAAAAAABwaWN0AAAA"
    "AAAAAAAAAAAAAAAAACJpbG9jAAAAAERAAAEAAQAAAAABoQABAAAAAAAAAEIAAAAjaWluZgAAAAAAAQAAABVp"
    "bmZlAgAAAAABAABodmMxAAAAAA5waXRtAAAAAAABAAAA/WlwcnAAAADdaXBjbwAAAHZodmNDAQNwAAAAkAAA"
    "AAAAHvAA/P34+AAADwNgAAEAGEABDAH//wNwAAADAJAAAAMAAAMAHroCQGEAAQAqQgEBA3AAAAMAkAAAAwAA"
    "AwAeoCCBBZbq5Ka5uAhoMCAAAAMDIAAAAwAhYgABAAZEAcFzwIkAAAATY29scm5jbHgAAQANAAaAAAAAFGlz"
    "cGUAAAAAAAAAQAAAAEAAAAAoY2xhcAAAAEAAAAABAAAAIAAAAAEAAAAAAAAAAv///+AAAAACAAAAEHBpeGkA"
    "AAAAAwgICAAAABhpcG1hAAAAAAAAAAEAAQWBAgMFhAAAAEptZGF0AAAAPigBr1j5Rpyuxkpf7n+g01CB2pL4"
    "JT0uvi74Zu0QySA8WYP9OUoJickOj41Lpe+FkoQQieYKfDV9FRpFyIH8"
)
"""A 64 × 32 HEIC (a dark block on a light ground), 483 bytes, encoded once with libheif."""

PNG_CANARY: Final = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAMElEQVR4nGP89esXAymAiSTVDGRoYIGzpKSk"
    "8Kh79uwZvZzENKqBCEByKDEOvsQHANpsCP1Qy+2WAAAAAElFTkSuQmCC"
)
JPEG_CANARY: Final = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAMCAgMCAgMDAwMEAwMEBQgFBQQEBQoHBwYIDAoMDAsKCwsNDhIQ"
    "DQ4RDgsLEBYQERMUFRUVDA8XGBYUGBIUFRT/2wBDAQMEBAUEBQkFBQkUDQsNFBQUFBQUFBQUFBQUFBQUFBQU"
    "FBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBT/wAARCAAQABADASIAAhEBAxEB/8QAHwAAAQUBAQEB"
    "AQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKB"
    "kaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1"
    "dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl"
    "5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcF"
    "BAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5"
    "OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0"
    "tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwD1b9vH9vHx"
    "/wDsvfF7SPCvhXSPDeoafeaFDqckusW1xJKJXuLiMgGOeMbcQrxjOSeemD9g79vHx/8AtQ/F7V/CvirSPDen"
    "6fZ6FNqccuj21xHKZUuLeMAmSeQbcTNxjOQOeuT9vH9g7x/+1D8XtI8VeFdX8N6fp9noUOmSRaxc3EcplS4u"
    "JCQI4JBtxMvOc5B46ZP2Dv2DvH/7L3xe1fxV4q1fw3qGn3mhTaZHFo9zcSSiV7i3kBIkgjG3ELc5zkjjrgA/"
    "/9k="
)
WEBP_CANARY: Final = base64.b64decode(
    "UklGRnQAAABXRUJQVlA4IGgAAACQAgCdASoQABAAAMASJaQADrKf6rvAB2oEoJaSAAD+/9h2t5y7n5FfV+dj"
    "FW/zK+GA7QN2fl19s/9Xmuf9X8kpM0ZVkAMyNbPCTj+XX/y9OZda6Bw/qP7vi/ORcjOPbTXp8zHAwKAAAA=="
)
"""A 16 × 16 test card (a dark square on a light ground) in each lossy and lossless format the
registry offers. The JPEG and WebP are lossy, so a decoder is checked for the size and not for
the pixels."""


def _image(data: bytes, size: tuple[int, int]) -> Callable[[], None]:
    def check() -> None:
        from eulen.knowledge.ingestion.render import single_image

        image = single_image(data)
        if (image.width, image.height) != size:
            raise AssertionError(f"decoded to {image.width}x{image.height}, expected {size}")

    return check


def _pdf_bytes() -> bytes:
    """A one-page PDF with a real text layer, built the way the test fixtures build one."""
    newline = bytes([10])
    text = (
        b"BT /F1 14 Tf 72 700 Td (Decoder canary page with a text layer, long enough for the "
        b"branch to read.) Tj 0 -20 Td (A second line keeps the page well above the "
        b"characters-per-page floor.) Tj ET"
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length "
        + str(len(text)).encode()
        + b" >>"
        + newline
        + b"stream"
        + newline
        + text
        + newline
        + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4" + newline)
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj".encode() + newline + body + newline + b"endobj" + newline
    xref = len(out)
    out += f"xref{chr(10)}0 {len(objects) + 1}{chr(10)}".encode() + b"0000000000 65535 f " + newline
    for offset in offsets:
        out += f"{offset:010d} 00000 n ".encode() + newline
    out += (
        f"trailer{chr(10)}<< /Size {len(objects) + 1} /Root 1 0 R >>{chr(10)}"
        f"startxref{chr(10)}{xref}{chr(10)}%%EOF{chr(10)}"
    ).encode()
    return bytes(out)


def _pdf() -> None:
    """The three native libraries a PDF touches, in the order the pipeline touches them:
    `pypdf` (sanitise), `docling-parse` (the born-digital probe), `pypdfium2` (render)."""
    from eulen.knowledge.ingestion import branch
    from eulen.knowledge.ingestion.hardening import sanitise_pdf
    from eulen.knowledge.ingestion.render import render_pages

    hardened = sanitise_pdf(_pdf_bytes())
    triage = branch.probe_pdf(hardened)
    if triage.page_count != 1 or not triage.born_digital:
        raise AssertionError("the probe did not read the canary's text layer")
    if len(render_pages(hardened)) != 1:
        raise AssertionError("the renderer produced no page")


def _spreadsheet() -> None:
    """A workbook written and read back by the parser the route uses, with the XML-bomb guard
    (`defusedxml`) that route depends on present."""
    import defusedxml  # noqa: F401
    import openpyxl

    from eulen.knowledge.ingestion.plain import SpreadsheetParser

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(["term", "definition"])
    sheet.append(["mitosis", "cell division"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    document = SpreadsheetParser().parse(buffer.getvalue())
    if "mitosis" not in document.text:
        raise AssertionError("the workbook's cells were not read back")


def _audio() -> None:
    """A recording's duration, which is what the transcription's cost bound is sized from."""
    import mutagen

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as recording:
        recording.setnchannels(1)
        recording.setsampwidth(2)
        recording.setframerate(8000)
        recording.writeframes(bytes(2 * 800))
    found = mutagen.File(io.BytesIO(buffer.getvalue()))
    length = getattr(getattr(found, "info", None), "length", None)
    if not isinstance(length, (int, float)) or length <= 0:
        raise AssertionError("the recording's duration could not be read")


CANARIES: Final[dict[str, Callable[[], None]]] = {
    "png": _image(PNG_CANARY, (16, 16)),
    "jpeg": _image(JPEG_CANARY, (16, 16)),
    "webp": _image(WEBP_CANARY, (16, 16)),
    "heic": _image(HEIC_CANARY, (64, 32)),
    "pdf": _pdf,
    "spreadsheet": _spreadsheet,
    "audio": _audio,
}
"""Every canary a registry row may name. A row naming one that is not here fails at import."""

_RESULTS: dict[str, bool] = {}
_LOCK = threading.Lock()


def passes(name: str) -> bool:
    """Whether canary `name` has decoded its sample in this process — run once, then cached.

    Never raises: a canary that fails *is* the answer, logged once with its reason.
    """
    with _LOCK:
        if name in _RESULTS:
            return _RESULTS[name]
        try:
            CANARIES[name]()
        except Exception:
            logger.warning(
                "A decoder check failed; the file types that depend on it are not offered",
                extra={"decoder_canary": name},
                exc_info=True,
            )
            _RESULTS[name] = False
        else:
            _RESULTS[name] = True
        return _RESULTS[name]


def reset() -> None:
    """Forget every result, so the next question runs its canary again (tests)."""
    with _LOCK:
        _RESULTS.clear()


__all__ = [
    "CANARIES",
    "HEIC_CANARY",
    "JPEG_CANARY",
    "PNG_CANARY",
    "WEBP_CANARY",
    "passes",
    "reset",
]
