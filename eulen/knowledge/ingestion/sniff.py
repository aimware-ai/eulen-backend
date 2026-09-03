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
so nothing binary reaches something that will treat it as prose. `decode` returns the
decoded text alongside the verdict, because the sniff has already paid for the decode and
`pipeline.py` would otherwise do it twice.
"""

from __future__ import annotations

import io
import unicodedata
import zipfile
from dataclasses import dataclass
from typing import Final

from eulen.knowledge.ingestion.registry import (
    ACCEPTED_TYPES,
    AcceptedType,
    SniffKind,
    by_mime,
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


@dataclass(frozen=True, slots=True)
class Sniffed:
    """What the bytes turned out to be."""

    entry: AcceptedType
    text: str | None = None
    """The decoded content, for a text-family row. `None` for a binary row.

    Carried out of the sniff because the decode has already happened here and repeating it
    in the parser would decode a 25 MB file twice for one answer.
    """


def _is_zip(head: bytes) -> bool:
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


def decode(data: bytes) -> str | None:
    """`data` as text, or `None` if it is not text (§7.6's text-family check).

    UTF-8 strictly first, then UTF-8 with a BOM, then UTF-16 — the three encodings a
    student's editor actually produces — and nothing else. A permissive fallback such as
    latin-1 decodes *every* byte sequence, which would turn this check into a no-op that
    still looked like one.
    """
    for encoding in ("utf-8", "utf-8-sig", "utf-16"):
        try:
            text = data.decode(encoding)
        except (UnicodeDecodeError, UnicodeError):
            continue
        return text if _reads_as_text(text) else None
    return None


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


def sniff(data: bytes, *, declared: str) -> Sniffed:
    """What `data` is, checked against what it was declared to be (§7.6).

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

    text = decode(data) if actual.sniff is SniffKind.TEXT else None
    if actual.sniff is SniffKind.TEXT and text is None:
        raise UnrecognisedUploadError(declared, "the bytes are not text")
    return Sniffed(entry=actual, text=text)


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
    if _is_zip(data[:4]):
        return _zip_member_type(data)

    head = data[:512]
    for entry in ACCEPTED_TYPES:
        if entry.sniff is not SniffKind.MAGIC:
            continue
        if any(signature.matches(head) for signature in entry.signatures):
            return entry

    if expected.sniff is SniffKind.TEXT and decode(data) is not None:
        return expected
    return None


__all__ = ["Sniffed", "UnrecognisedUploadError", "decode", "sniff"]
