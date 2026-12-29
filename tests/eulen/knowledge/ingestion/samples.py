"""One real file of every type the registry offers, built from nothing but the standard library
and the libraries the product itself ships (`test_decoders.py` pushes each through the pipeline).

Recordings are assembled byte by byte because no encoder is a dependency: what a recording has to
carry for the product is a header a container parser can read a duration from, which is a few
dozen bytes in each of the five containers. That is also all the pipeline reads of one before it
hands the bytes to the provider — the duration bounds its cost (`Pipeline.billing_bound`).
"""

from __future__ import annotations

import io
import struct
import wave

from eulen.knowledge.ingestion.decoders import HEIC_CANARY
from tests.eulen.knowledge.ingestion.conftest import (
    born_digital_pdf,
    docx,
    notebook,
    pptx,
    xlsx,
)

MARKER = "Mitochondria"
"""A word every text-bearing sample contains, so a test can tell a document that was read from
one that merely did not fail."""

LINES = [
    f"{MARKER} are the site of oxidative phosphorylation in eukaryotic cells, and the",
    "cristae of the inner membrane increase the surface area available to the enzymes",
    "of the respiratory chain, which is why a cell with many of them can respire faster.",
]


def wav(seconds: float = 1.0) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as recording:
        recording.setnchannels(1)
        recording.setsampwidth(2)
        recording.setframerate(8000)
        recording.writeframes(bytes(int(2 * 8000 * seconds)))
    return buffer.getvalue()


def mp3(frames: int = 40, *, header: bytes = b"\xff\xfb\x90", size: int = 417) -> bytes:
    """MPEG-1 Layer III, 128 kbit/s, 44.1 kHz, no CRC: a 417-byte frame is 26 ms."""
    return (header + bytes(size - len(header))) * frames


def flac(seconds: int = 2) -> bytes:
    """A FLAC stream whose STREAMINFO block alone states its duration."""
    sample_rate, channels, bits = 8000, 1, 16
    packed = (sample_rate << 44) | ((channels - 1) << 41) | ((bits - 1) << 36)
    body = (
        struct.pack(">HH", 4096, 4096)
        + bytes(6)
        + (packed | (sample_rate * seconds)).to_bytes(8, "big")
        + bytes(16)
    )
    return b"fLaC" + bytes([0x80]) + len(body).to_bytes(3, "big") + body


def _ogg_checksum(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = (crc << 1) ^ 0x04C11DB7 if crc & 0x80000000 else crc << 1
            crc &= 0xFFFFFFFF
    return crc


def _ogg_page(payload: bytes, *, sequence: int, granule: int, flags: int) -> bytes:
    lacing = [255] * (len(payload) // 255) + [len(payload) % 255]
    header = (
        b"OggS"
        + bytes([0, flags])
        + struct.pack("<qIII", granule, 7, sequence, 0)
        + bytes([len(lacing)])
        + bytes(lacing)
    )
    page = header + payload
    return page[:22] + struct.pack("<I", _ogg_checksum(page)) + page[26:]


def opus(seconds: int = 2) -> bytes:
    """An Ogg Opus stream: identification page, comment page, one audio page whose granule
    position is the stream's length."""
    head = b"OpusHead" + bytes([1, 1]) + struct.pack("<HIhB", 312, 48000, 0, 0)
    tags = b"OpusTags" + struct.pack("<I", 6) + b"Eulen!" + struct.pack("<I", 0)
    return (
        _ogg_page(head, sequence=0, granule=0, flags=2)
        + _ogg_page(tags, sequence=1, granule=0, flags=0)
        + _ogg_page(bytes(40), sequence=2, granule=48000 * seconds + 312, flags=4)
    )


def _atom(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", 8 + len(body)) + kind + body


def m4a(
    seconds: int = 2, *, brand: bytes = b"M4A ", tracks: tuple[bytes, ...] = (b"soun",)
) -> bytes:
    """An MP4 audio file: `ftyp`, a `moov` whose movie and media headers state the duration, and
    a `mdat`."""
    timescale = 8000
    duration = struct.pack(">II", timescale, timescale * seconds)
    movie = _atom(b"mvhd", bytes(12) + duration + bytes(80))
    media = _atom(b"mdhd", bytes(12) + duration + bytes(4))
    declared = b"".join(
        _atom(b"trak", _atom(b"mdia", media + _atom(b"hdlr", bytes(8) + kind + bytes(13))))
        for kind in tracks
    )
    return (
        _atom(b"ftyp", brand + bytes(4) + brand + b"mp42isom")
        + _atom(b"moov", movie + declared)
        + _atom(b"mdat", bytes(64))
    )


def jpeg() -> bytes:
    return _picture("JPEG")


def png() -> bytes:
    return _picture("PNG")


def webp() -> bytes:
    return _picture("WEBP")


def _picture(fmt: str) -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (320, 120), (250, 250, 250))
    ImageDraw.Draw(image).rectangle([20, 20, 300, 100], fill=(20, 20, 20))
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def heic() -> bytes:
    return HEIC_CANARY


def csv() -> bytes:
    return f"term,definition\n{MARKER},the site of respiration\nribosome,makes protein\n".encode()


def bibtex() -> bytes:
    return (
        b"@article{krebs1937,\n  title = {Mitochondria and the citric acid cycle},\n"
        b"  author = {Krebs, Hans},\n  year = {1937},\n  journal = {Biochemical Journal}\n}\n"
    )


def ris() -> bytes:
    return (
        b"TY  - JOUR\nAU  - Krebs, Hans\nTI  - Mitochondria and the citric acid cycle\n"
        b"PY  - 1937\nJO  - Biochemical Journal\nER  - \n"
    )


def source() -> bytes:
    return (
        chr(10)
        .join(
            [
                "def respire(cell):",
                f"    # {MARKER} turn glucose into ATP.",
                "    return cell.atp",
                "",
            ]
        )
        .encode()
    )


def sample_for(mime: str) -> bytes:
    """A real file of type `mime`; raises `KeyError` for a type with no sample, which is what
    makes a registry row added without one fail its proof."""
    return _BUILDERS[mime]()


_BUILDERS = {
    "application/pdf": lambda: born_digital_pdf(LINES),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": lambda: docx(
        LINES, heading="Respiration"
    ),
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": lambda: pptx(
        [("Respiration", LINES[0])]
    ),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": lambda: xlsx(
        "Terms", [["term", "definition"], [MARKER, "the site of respiration"]]
    ),
    "text/csv": csv,
    "image/jpeg": jpeg,
    "image/png": png,
    "image/webp": webp,
    "image/heic": heic,
    "audio/mpeg": mp3,
    "audio/mp4": m4a,
    "audio/wav": wav,
    "audio/ogg": opus,
    "audio/flac": flac,
    "text/plain": lambda: " ".join(LINES).encode(),
    "text/markdown": lambda: ("# Respiration\n\n" + " ".join(LINES)).encode(),
    "text/x-source": source,
    "application/x-ipynb+json": lambda: notebook(
        [("markdown", f"# {MARKER}"), ("code", "print('atp')")], output_marker="STORED-OUTPUT"
    ),
    "application/x-bibtex": bibtex,
    "application/x-research-info-systems": ris,
}

__all__ = ["LINES", "MARKER", "sample_for"]
