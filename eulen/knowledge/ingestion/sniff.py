"""Magic-byte sniffing and re-validation — the check no parser runs without (§7.6, §21.6).

**The declared MIME type is never trusted.** A client says what it is uploading; this
module works out what it actually uploaded, and the two must agree before anything opens
it. That ordering is the whole control: a parser handed bytes it never agreed to open is
the upload-safety failure §21.6 exists to prevent, and every mitigation the registry
declares runs *after* this, on bytes whose type is settled.

**Sniffed by content, not by extension and not by header.** An extension is a hint from a
filename and a `Content-Type` is a hint from a client; both are attacker-controlled and
neither is consulted here except to be *checked against* what the bytes say.

**Own signature matching rather than `libmagic`.** §27 specifies "`python-magic` (or
equivalent magic-byte sniffing)", and the equivalent is preferred for three reasons that
are properties of this system rather than preferences: `libmagic` is a native library
whose presence differs across the API image, the ingestion image and a developer's
machine, so a security control would be conditionally present; its answer is a broad,
open-ended guess over thousands of formats when what is needed is a closed twenty-row
allowlist; and the signatures it would match are already declared in `registry.py`, so
consulting a second source of truth would let the two disagree.

**The OOXML family is the case that makes content sniffing real.** DOCX, PPTX and XLSX all
begin `PK\\x03\\x04`, so a prefix cannot separate them and the declared type is exactly what
must not be believed. The container is opened for its *member names* — never for its member
contents — and a Word document is the one that carries `word/document.xml`. Nothing is
decompressed to decide what a file is, so a zip bomb is never inflated by the sniffer.

**A text-family row has no signature, and pretending otherwise would be the mistake.**
There is no magic number for a Python file. What is checked is what actually protects the
reader downstream: that the bytes decode as text and carry no NUL or stray control bytes,
so nothing binary reaches something that will treat it as prose.
"""

from __future__ import annotations

import codecs
import io
import unicodedata
import zipfile
from typing import Final

from eulen.knowledge.ingestion.hardening import RecordingBytes
from eulen.knowledge.ingestion.registry import (
    ACCEPTED_TYPES,
    SIGNATURE_BYTES,
    AcceptedType,
    SniffKind,
    by_mime,
    signature_matches,
)

TEXT_SAMPLE_BYTES: Final = 64 * 1024
"""How much of a text-family upload the binary check reads.

The whole file for anything a student writes, and a bounded prefix for the pathological
case. A file that is text for its first 64 KB and binary afterwards is a file whose parser
will produce mojibake rather than execute something — the decode below covers the whole
file, and this bound is only on the control-character scan, which is a shape check.
"""

_ALLOWED_CONTROL: Final = frozenset("\t\n\r\f\v")
"""The control characters that legitimately appear in text.

Everything else in the C0 range, and the NUL byte above all, marks a file that is not
prose. Deliberately narrow: a "text" file carrying `\\x00` is either binary mislabelled or
an attempt to smuggle one past a reader that stops at the first NUL.
"""

_MAX_CONTROL_RATIO: Final = 0.002
"""How many stray control characters a text file may carry before it is not one.

Not zero, because a real `.txt` exported from a legacy system occasionally carries a
`\\x1a` end-of-file marker or a stray `\\x7f`, and rejecting a student's lecture notes over
one byte would be the wrong trade. Small enough that a binary file — which is dense with
them — cannot pass.
"""


class UnrecognisedUploadError(Exception):
    """The bytes are not what the upload claimed, or are not an accepted type at all.

    Raised rather than returned, so no code path holds bytes whose type is unsettled. The
    same reasoning `boundary.BlockedContentError` follows on the retrieval side: a flag
    somebody eventually forgets to read is not a control.
    """

    def __init__(self, declared: str, reason: str) -> None:
        self.declared = declared
        self.reason = reason
        super().__init__(f"An upload declared as {declared!r} was refused: {reason}")


def is_zip(head: bytes) -> bool:
    # A local file header, an empty archive, or a spanned/split marker. All three are
    # legitimate first bytes of a ZIP container, and only the first is the familiar one.
    return head[:2] == b"PK" and head[2:4] in (b"\x03\x04", b"\x05\x06", b"\x07\x08")


def _zip_member_type(data: bytes) -> AcceptedType | None:
    """Which OOXML row this container is, from its part layout alone."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = frozenset(archive.namelist())
    except (zipfile.BadZipFile, OSError):
        return None
    for entry in ACCEPTED_TYPES:
        if entry.sniff is SniffKind.ZIP_MEMBER and entry.zip_member in names:
            return entry
    return None


def _is_recording(data: bytes) -> bool:
    """Whether an MP4 container holds sound and no picture, by the tracks it declares."""
    from mutagen.mp4._atom import AtomError, Atoms

    stream = RecordingBytes(data)
    try:
        tracks = Atoms(stream)[b"moov"].findall(b"trak")
        kinds = {track[b"mdia", b"hdlr"].read(stream)[1][8:12] for track in tracks}
    except (AtomError, KeyError, OverflowError, RecursionError):
        return False
    return b"soun" in kinds and b"vide" not in kinds


def decode(data: bytes) -> str | None:
    """`data` as text, or `None` if it is not text (§7.6's text-family check).

    UTF-8, with or without a byte order mark, and UTF-16 behind one — what a student's
    editor actually produces — and nothing else. A permissive fallback such as latin-1
    decodes *every* byte sequence, which would turn this check into a no-op that still looked
    like one, and UTF-16 without its mark reads half of all older encodings as Chinese.
    """
    marked = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    try:
        text = data.decode("utf-16" if marked else "utf-8-sig")
    except UnicodeDecodeError:
        return None
    return text if _reads_as_text(text) else None


def _reads_as_text(text: str) -> bool:
    sample = text[:TEXT_SAMPLE_BYTES]
    if not sample:
        # An empty file decodes as text and contains nothing to ingest. It is not a
        # sniff failure — it is an accepted type with no content — and the pipeline
        # reports it as such rather than this function calling it binary.
        return True
    stray = sum(
        1
        for character in sample
        if unicodedata.category(character) == "Cc" and character not in _ALLOWED_CONTROL
    )
    return "\x00" not in sample and stray / len(sample) <= _MAX_CONTROL_RATIO


def sniff(data: bytes, *, declared: str) -> AcceptedType:
    """The row `data` belongs to, checked against what it was declared to be (§7.6).

    Two failures, and they are one code to a client and two facts in a log: bytes that
    match no accepted row at all, and bytes that match a row other than the declared one.
    Neither is reported differently to the caller — a prober learns nothing from which
    refusal they got (§21.2) — and both stop the pipeline before a parser is chosen.

    **Order matters.** The container check runs before the prefix scan, because an OOXML
    file's prefix is a ZIP header and no registry row claims one; running the prefix scan
    first would find nothing and report a valid DOCX as unrecognised.
    """
    expected = by_mime(declared)
    if expected is None:
        raise UnrecognisedUploadError(declared, "no accepted type carries that MIME type")

    actual = _identify(data, expected)
    if actual is None:
        raise UnrecognisedUploadError(declared, "the bytes match no accepted type")
    if actual.mime != expected.mime:
        raise UnrecognisedUploadError(
            declared, "the bytes are not of the declared type"
        )  # Deliberately not naming what they are: see §21.2.
    return actual


def _identify(data: bytes, expected: AcceptedType) -> AcceptedType | None:
    """The row these bytes belong to, or `None`.

    **The text family is resolved against the expectation rather than searched**, and that
    is not a shortcut. Every text row has the identical signature — none — so a search
    would have to return the first of them and would report a `.py` file as `text/plain`
    for no reason other than declaration order. What separates a Markdown file from a
    BibTeX file is the *name the client gave it*, which is a hint the registry accepts for
    routing and never for safety: both rows carry the same sniff, the same mitigations and
    the same cap, so believing the hint grants nothing.
    """
    if is_zip(data[:4]):
        return _zip_member_type(data)

    head = data[:SIGNATURE_BYTES]
    for entry in ACCEPTED_TYPES:
        if entry.sniff is not SniffKind.MAGIC:
            continue
        if signature_matches(entry, head):
            return entry
    # Recorders other than Apple's write a brand that any MP4 may carry, video included.
    if head[4:8] == b"ftyp" and _is_recording(data):
        return by_mime("audio/mp4")

    if expected.sniff is SniffKind.TEXT and decode(data) is not None:
        return expected
    return None


__all__ = ["UnrecognisedUploadError", "decode", "is_zip", "sniff"]
