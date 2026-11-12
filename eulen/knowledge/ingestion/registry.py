"""The accepted-type registry: one declarative module, and the two properties it enforces
by construction (§7.6, §7.7, §21.6).

**Every accepted type is one row here, and a row names five things** — the MIME type, the
signature its bytes must match, the ingestion route, the size cap, and the risk mitigations
applied. §7.6 requires exactly that, in exactly one place, because an allowlist spread
across an upload handler, a parser dispatch and a client's hardcoded list is three
allowlists that drift.

**Property 1: the composer never offers a type the backend cannot process.**
`GET /v1/capabilities/attachments` serves this registry, filtered by whether the engine its
route needs is actually available (§32.44) — so there is no "try uploading it anyway"
rejection state to design (`EULEN_UX_BLUEPRINT.md` §6.4). A client that never read the
endpoint still gets a typed refusal, but a client that did cannot construct one.

**Property 2: the declared MIME type is never trusted.** `sniff.py` re-derives the type
from the bytes and compares it against the row before any parser touches them. That is the
one check standing between an upload handler and a parser being handed something it never
agreed to open, and it runs on the worker after the object lands rather than on the API
before it — because with a presigned upload the API never sees the bytes at all.

**Size caps are per file, and there is no aggregate.** **[DECIDED — founder, 2026-08-21]**
25 MB for documents, images, spreadsheets and slides; 200 MB for audio. §7.6 drops the
per-conversation cap because credit metering already bounds volume more tightly — at ≈84
credits per attachment against Idle's 950-credit five-day window, roughly eleven
attachments per five days, whatever a storage limit said. A second mechanism enforcing a
looser bound than the first is a number to defend and a UI state to design for no
additional protection.

**Video is excluded** (§7.6), so the 200 MB cap applies to audio alone and no route table
in this package carries a video row.

**Three entries here are real build work rather than rows**, and each carries the
mitigation that makes it safe:

1. **Code files** are the one accepted type whose *content* is executable elsewhere. They
   are read as text and never executed, interpreted, or written to a path — true of every
   accepted type, and stated as a mitigation for this one because here it is the
   load-bearing property rather than an incidental one.
2. **`.ipynb` is JSON carrying both source and stored outputs**, and an output can be a
   base64 image blob or arbitrary HTML. It is parsed as structured JSON with outputs
   stripped, never read as raw text.
3. **PDFs are structurally sanitised** with `pypdf` — `/OpenAction`, `/AA`, embedded files
   and JavaScript removed — before any parser or OCR engine sees them.

**Archives get no category shortcut in either direction** (§7.6). There is no archive row:
a container type would face the same two tests as any other type, and none has earned one.
The OOXML formats are ZIP containers and are the visible exception that proves the rule —
they are accepted as themselves, sniffed by their OPC part layout rather than waved through
because a ZIP header is familiar.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from importlib.util import find_spec
from typing import Final

from eulen.knowledge.ingestion import decoders

MEGABYTE: Final = 1024 * 1024

DOCUMENT_MAX_BYTES: Final = 25 * MEGABYTE
"""§7.6's per-file cap for documents, images, spreadsheets and slides."""

AUDIO_MAX_BYTES: Final = 200 * MEGABYTE
"""§7.6's per-file cap for audio, and the only place the 200 MB figure applies.

`AIMWARE_CONCEPT.md` §4.7.6 states 200 MB for the largest accepted upload; §7.6's
exclusion of video is what makes audio the type that reaches it.

The previous provider published no limit for its Whisper route, so one was measured there
(2026-10-06, `eval/launch/whisper_limits.json`): every container this registry accepts, and a
single 209,715,200-byte upload, were transcribed, bounded by the call's own timeout at about 29
times real time — 1,200 s since 2026-11-05 (`inference_request_timeout_seconds`, roughly 9.6
hours of audio), 600 s when the probe ran. **Transcription now goes through the model gateway,
whose route has not been measured against this figure**: the gateway serves the model from more
than one upstream (`eval/launch/openrouter_pricing.json`), and a 200 MB upload is unproven there
until it is probed.
"""


class IngestionRoute(StrEnum):
    """§7.7's route table, as the eight routes it actually contains.

    A route is *how extracted content is produced*, not which engine produces it: the
    engine is configuration resolved in `runtime.py`, and §10.3.4's bake-off changes that
    value without touching this enum.

    **`PAGED` is one route and not two**, and that is the point at which §10.3.2's branch
    is *not* a registry decision. A born-digital PDF and a scan share a MIME type and a
    magic-byte signature; nothing an upload handler can see tells them apart. The branch is
    taken inside the pipeline, from the text layer the file turns out to carry, which is
    the only place the answer exists.
    """

    PAGED = "paged"
    """PDF. Structural parse where a usable text layer exists; OCR where it does not
    (§10.3.2, §10.3.3)."""

    STRUCTURAL = "structural"
    """DOCX and PPTX — direct structural parse, no OCR spend (§7.7).

    Lecture slides need real text and diagram extraction rather than a title-slide OCR,
    which is why PPTX is here rather than in `IMAGE` (§7.6).
    """

    SPREADSHEET = "spreadsheet"
    """XLSX and CSV — typed structured parse, shared with the Writer spreadsheet import
    path (§16.2)."""

    IMAGE = "image"
    """JPEG, PNG, WebP, HEIC — OCR/VLM, typeset or handwritten (§7.6, §7.7).

    **Handwriting is not a separate route**, because it is not a separate *file*: a
    photograph of lecture notes and a photograph of a printed page are the same bytes with
    the same signature. §7.6 makes handwriting a distinct **engine capability**, declared
    by the engine and asserted by §10.3.4's acceptance gate — which is why `parsers.py`'s
    `OcrEngine` publishes `handles_handwriting` and the bake-off scores it.
    """

    AUDIO = "audio"
    """Lecture recordings — transcription (§7.7)."""

    TEXT = "text"
    """Plain text, Markdown and code — direct read as text (§7.6)."""

    NOTEBOOK = "notebook"
    """`.ipynb` — parsed as JSON with every stored output discarded (§7.6).

    **Its own route, and that is how the mitigation is enforced.** A notebook shares the text
    family's sniff and its cap, and the first build gave it the text route with a parser flag
    nothing ever set — so stored outputs, base64 blobs and attacker-authored HTML reached the
    model as though a student had typed them. A route resolves to exactly one parser, so a row
    on this route cannot be read by anything but the one that strips.
    """

    CITATION = "citation"
    """`.bib` and `.ris` — citation parse, shared with reference-manager import (§16.1)."""


class Mitigation(StrEnum):
    """What is done to an upload of this type before its content can reach a model.

    Declared per row rather than applied by a chain of `if` statements at the parse site,
    so "what protects us from a malicious DOCX" is answered by reading one table rather
    than by tracing a call graph. `pipeline.py` applies exactly what the row names.
    """

    MAGIC_BYTE_REVALIDATION = "magic_byte_revalidation"
    """Universal (§7.6). Listed on every row rather than assumed, because a row that did
    not carry it would be a type somebody had decided to trust."""

    PDF_STRUCTURAL_SANITISATION = "pdf_structural_sanitisation"
    """`/OpenAction`, `/AA`, embedded files and JavaScript stripped with `pypdf`, and
    encryption removed from a PDF that opens with an empty user password (§7.6). One that
    needs a password to open is refused — the upload contract carries none to supply."""

    NOTEBOOK_OUTPUTS_STRIPPED = "notebook_outputs_stripped"
    """`.ipynb` parsed as JSON with `outputs` and `execution_count` discarded, so no stored
    base64 blob or embedded HTML reaches the model (§7.6)."""

    READ_AS_TEXT_NEVER_EXECUTED = "read_as_text_never_executed"
    """Source files are read as text and never executed, interpreted, or written to a path
    (§7.6). True of every type; named here because for this one it is the load-bearing
    property."""

    FORMULAS_NOT_EVALUATED = "formulas_not_evaluated"
    """A spreadsheet is read for its cached values and its formulas are never evaluated —
    the same posture as the row above, expressed for the one other type that carries
    something a program could be tempted to run."""


MITIGATION_ROUTES: Final[dict[Mitigation, IngestionRoute]] = {
    Mitigation.PDF_STRUCTURAL_SANITISATION: IngestionRoute.PAGED,
    Mitigation.NOTEBOOK_OUTPUTS_STRIPPED: IngestionRoute.NOTEBOOK,
    Mitigation.FORMULAS_NOT_EVALUATED: IngestionRoute.SPREADSHEET,
}
"""Which route applies each mitigation that is not a property of every route.

**A mitigation a row declares must be one its route actually performs, and the reverse.** The
registry is the single place "what protects us from this type" is answered by reading a table,
which is only true if the table cannot say a row is protected by something its route does not
do. `.ipynb` declared output-stripping for the whole life of the first build while sharing the
text route, whose parser stripped nothing; this binds each of the three route-specific
mitigations to the one route that implements it, so a row cannot claim it from anywhere else
and a route cannot serve a row that omits it. Checked at import, like every other row rule."""


@dataclass(frozen=True, slots=True)
class Signature:
    """One byte prefix a file of this type must carry, at a fixed offset.

    An offset rather than a bare prefix because two accepted families do not start with
    their marker: an ISO-BMFF container (HEIC, M4A) puts `ftyp` at byte 4, and a RIFF
    container (WAV, WebP) puts its form type at byte 8.
    """

    prefix: bytes
    offset: int = 0

    def matches(self, head: bytes) -> bool:
        return head[self.offset : self.offset + len(self.prefix)] == self.prefix


def signature_matches(entry: AcceptedType, head: bytes) -> bool:
    """Whether `head` carries one of the row's signatures and all of its required ones."""
    return any(signature.matches(head) for signature in entry.signatures) and all(
        signature.matches(head) for signature in entry.all_of
    )


class SniffKind(StrEnum):
    """How a row's bytes are checked (§7.6's magic-byte re-validation).

    Three kinds, because three families of accepted type answer "what are you" in three
    genuinely different ways, and pretending otherwise would mean either rejecting valid
    files or accepting anything that decoded.
    """

    MAGIC = "magic"
    """One of the row's `signatures` must match the head of the file."""

    ZIP_MEMBER = "zip_member"
    """A ZIP container whose member list carries `zip_member`.

    The OOXML formats — DOCX, PPTX, XLSX — all begin `PK\\x03\\x04`, so a prefix cannot
    tell them apart and a declared MIME type is exactly what §7.6 refuses to trust. The
    part layout can: only a Word document carries `word/document.xml`. The container is
    opened for its *name list*, never for its contents, so nothing is decompressed to
    decide what a file is.
    """

    TEXT = "text"
    """No signature exists, and the check is that the bytes are text.

    Plain text, Markdown, CSV, source files, `.bib` and `.ris` carry no header — there is
    no magic number for a Python file, and inventing one would mean rejecting valid
    uploads. The strongest honest check is the one that actually protects the parser: the
    bytes decode under a declared encoding and carry no NUL or stray control bytes, so
    nothing binary reaches a reader that will treat it as prose.
    """


@dataclass(frozen=True, slots=True)
class AcceptedType:
    """One row of §7.6's launch allowlist."""

    mime: str
    """The type as the registry names it. What `attachments.mime` stores after sniffing —
    never what the client declared."""

    extensions: tuple[str, ...]
    """Lowercase, dot-prefixed. Published so a composer's file picker can filter, and used
    for nothing else: an extension is a hint from a filename and decides no route."""

    route: IngestionRoute
    sniff: SniffKind
    signatures: tuple[Signature, ...] = ()
    """Alternatives: one of these must match."""

    all_of: tuple[Signature, ...] = ()
    """Conjuncts: every one of these must match as well. A RIFF container is only WebP — or
    only WAV — if its container marker *and* its form type both say so."""

    zip_member: str | None = None
    max_bytes: int = DOCUMENT_MAX_BYTES
    mitigations: tuple[Mitigation, ...] = ()
    requires: tuple[str, ...] = ()
    """The importable modules this row's bytes cannot be decoded without.

    A row can share a route with others and still need something they do not: HEIC is an image
    like any other until the decoder is absent, and a row offered without it is a type every
    upload of which fails after the student has waited (§7.6's property 1, §32.44).
    """

    canary: str | None = None
    """The name of the decode check (`decoders.CANARIES`) that must have passed in this process
    for the row to be offered. Presence of a module is not ability to decode: the canary pushes
    a few hundred bytes of the real format through the real decoder."""

    def decodable(self) -> bool:
        """Whether this deployment can be seen decoding the row (`decoders.py`)."""
        if any(find_spec(module) is None for module in self.requires):
            return False
        return self.canary is None or decoders.passes(self.canary)

    def __post_init__(self) -> None:
        if self.sniff is SniffKind.MAGIC and not self.signatures:
            raise RegistryError(f"{self.mime} is sniffed by magic bytes and declares none.")
        if self.sniff is SniffKind.ZIP_MEMBER and not self.zip_member:
            raise RegistryError(f"{self.mime} is sniffed by ZIP member and names none.")
        if self.canary is not None and self.canary not in decoders.CANARIES:
            raise RegistryError(f"{self.mime} names a decode check that does not exist.")
        if Mitigation.MAGIC_BYTE_REVALIDATION not in self.mitigations:
            raise RegistryError(
                f"{self.mime} does not declare magic-byte re-validation, which §7.6 "
                "applies to every accepted type without exception."
            )
        for mitigation, route in MITIGATION_ROUTES.items():
            declared = mitigation in self.mitigations
            if declared != (self.route is route):
                raise RegistryError(
                    f"{self.mime} {'declares' if declared else 'omits'} "
                    f"{mitigation.value} but is on the {self.route.value} route, "
                    f"and only the {route.value} route applies it."
                )


class RegistryError(ValueError):
    """A registry row that contradicts itself.

    Raised at import, so a malformed row fails the process that loads it rather than the
    upload that meets it.
    """


_UNIVERSAL: Final = (Mitigation.MAGIC_BYTE_REVALIDATION,)

ACCEPTED_TYPES: Final[tuple[AcceptedType, ...]] = (
    AcceptedType(
        mime="application/pdf",
        extensions=(".pdf",),
        route=IngestionRoute.PAGED,
        sniff=SniffKind.MAGIC,
        signatures=(Signature(b"%PDF-"),),
        mitigations=(*_UNIVERSAL, Mitigation.PDF_STRUCTURAL_SANITISATION),
        requires=("pypdf", "docling_parse", "pypdfium2"),
        canary="pdf",
    ),
    AcceptedType(
        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        extensions=(".docx",),
        route=IngestionRoute.STRUCTURAL,
        sniff=SniffKind.ZIP_MEMBER,
        zip_member="word/document.xml",
        mitigations=_UNIVERSAL,
        requires=("docling", "docx"),
    ),
    AcceptedType(
        mime="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        extensions=(".pptx",),
        route=IngestionRoute.STRUCTURAL,
        sniff=SniffKind.ZIP_MEMBER,
        zip_member="ppt/presentation.xml",
        mitigations=_UNIVERSAL,
        requires=("docling", "pptx"),
    ),
    AcceptedType(
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        extensions=(".xlsx",),
        route=IngestionRoute.SPREADSHEET,
        sniff=SniffKind.ZIP_MEMBER,
        zip_member="xl/workbook.xml",
        mitigations=(*_UNIVERSAL, Mitigation.FORMULAS_NOT_EVALUATED),
        requires=("openpyxl", "defusedxml"),
        canary="spreadsheet",
    ),
    AcceptedType(
        mime="text/csv",
        extensions=(".csv", ".tsv"),
        route=IngestionRoute.SPREADSHEET,
        sniff=SniffKind.TEXT,
        mitigations=(*_UNIVERSAL, Mitigation.FORMULAS_NOT_EVALUATED),
        requires=("openpyxl",),
    ),
    AcceptedType(
        mime="image/jpeg",
        extensions=(".jpg", ".jpeg"),
        route=IngestionRoute.IMAGE,
        sniff=SniffKind.MAGIC,
        signatures=(Signature(b"\xff\xd8\xff"),),
        mitigations=_UNIVERSAL,
        requires=("PIL",),
        canary="jpeg",
    ),
    AcceptedType(
        mime="image/png",
        extensions=(".png",),
        route=IngestionRoute.IMAGE,
        sniff=SniffKind.MAGIC,
        signatures=(Signature(b"\x89PNG\r\n\x1a\n"),),
        mitigations=_UNIVERSAL,
        requires=("PIL",),
        canary="png",
    ),
    AcceptedType(
        mime="image/webp",
        extensions=(".webp",),
        route=IngestionRoute.IMAGE,
        sniff=SniffKind.MAGIC,
        # Two prefixes, both required: a RIFF container is only WebP if its form type says
        # so, and matching `RIFF` alone would accept a WAV file as an image.
        signatures=(Signature(b"WEBP", offset=8),),
        all_of=(Signature(b"RIFF"),),
        mitigations=_UNIVERSAL,
        requires=("PIL",),
        canary="webp",
    ),
    AcceptedType(
        mime="image/heic",
        extensions=(".heic", ".heif"),
        route=IngestionRoute.IMAGE,
        sniff=SniffKind.MAGIC,
        # The four brands a phone camera actually writes. `mif1`/`msf1` are the generic
        # HEIF brands iOS emits for a still and a burst; `heic`/`heix` are the HEVC ones.
        signatures=(
            Signature(b"ftypheic", offset=4),
            Signature(b"ftypheix", offset=4),
            Signature(b"ftypmif1", offset=4),
            Signature(b"ftypmsf1", offset=4),
        ),
        mitigations=_UNIVERSAL,
        # Pillow decodes none of the HEIF family on its own; `pi-heif` is its decode-only
        # plugin (no encoder, and so none of the GPL encoder `pillow-heif` bundles).
        requires=("PIL", "pi_heif"),
        canary="heic",
    ),
    AcceptedType(
        mime="audio/mpeg",
        extensions=(".mp3",),
        route=IngestionRoute.AUDIO,
        sniff=SniffKind.MAGIC,
        # An ID3 tag, or a bare MPEG frame header for a file written without one. The four
        # second bytes are the layer-III variants with and without CRC at both MPEG
        # versions, which is what a recorder actually produces.
        signatures=(
            Signature(b"ID3"),
            Signature(b"\xff\xfb"),
            Signature(b"\xff\xf3"),
            Signature(b"\xff\xf2"),
            Signature(b"\xff\xe3"),
        ),
        max_bytes=AUDIO_MAX_BYTES,
        mitigations=_UNIVERSAL,
        requires=("mutagen",),
        canary="audio",
    ),
    AcceptedType(
        mime="audio/mp4",
        extensions=(".m4a", ".mp4a"),
        route=IngestionRoute.AUDIO,
        sniff=SniffKind.MAGIC,
        signatures=(Signature(b"ftypM4A", offset=4),),
        max_bytes=AUDIO_MAX_BYTES,
        mitigations=_UNIVERSAL,
        requires=("mutagen",),
        canary="audio",
    ),
    AcceptedType(
        mime="audio/wav",
        extensions=(".wav",),
        route=IngestionRoute.AUDIO,
        sniff=SniffKind.MAGIC,
        signatures=(Signature(b"WAVE", offset=8),),
        all_of=(Signature(b"RIFF"),),
        max_bytes=AUDIO_MAX_BYTES,
        mitigations=_UNIVERSAL,
        requires=("mutagen",),
        canary="audio",
    ),
    AcceptedType(
        mime="audio/ogg",
        extensions=(".ogg", ".oga", ".opus"),
        route=IngestionRoute.AUDIO,
        sniff=SniffKind.MAGIC,
        signatures=(Signature(b"OggS"),),
        max_bytes=AUDIO_MAX_BYTES,
        mitigations=_UNIVERSAL,
        requires=("mutagen",),
        canary="audio",
    ),
    AcceptedType(
        mime="audio/flac",
        extensions=(".flac",),
        route=IngestionRoute.AUDIO,
        sniff=SniffKind.MAGIC,
        signatures=(Signature(b"fLaC"),),
        max_bytes=AUDIO_MAX_BYTES,
        mitigations=_UNIVERSAL,
        requires=("mutagen",),
        canary="audio",
    ),
    AcceptedType(
        mime="text/plain",
        extensions=(".txt",),
        route=IngestionRoute.TEXT,
        sniff=SniffKind.TEXT,
        mitigations=(*_UNIVERSAL, Mitigation.READ_AS_TEXT_NEVER_EXECUTED),
    ),
    AcceptedType(
        mime="text/markdown",
        extensions=(".md", ".markdown"),
        route=IngestionRoute.TEXT,
        sniff=SniffKind.TEXT,
        mitigations=(*_UNIVERSAL, Mitigation.READ_AS_TEXT_NEVER_EXECUTED),
    ),
    AcceptedType(
        mime="text/x-source",
        extensions=(
            ".py",
            ".js",
            ".ts",
            ".tsx",
            ".jsx",
            ".java",
            ".c",
            ".h",
            ".cpp",
            ".hpp",
            ".cs",
            ".go",
            ".rs",
            ".rb",
            ".php",
            ".swift",
            ".kt",
            ".m",
            ".r",
            ".sql",
            ".sh",
            ".html",
            ".css",
            ".json",
            ".yaml",
            ".yml",
            ".toml",
            ".xml",
        ),
        route=IngestionRoute.TEXT,
        sniff=SniffKind.TEXT,
        mitigations=(*_UNIVERSAL, Mitigation.READ_AS_TEXT_NEVER_EXECUTED),
    ),
    AcceptedType(
        mime="application/x-ipynb+json",
        extensions=(".ipynb",),
        route=IngestionRoute.NOTEBOOK,
        sniff=SniffKind.TEXT,
        mitigations=(
            *_UNIVERSAL,
            Mitigation.NOTEBOOK_OUTPUTS_STRIPPED,
            Mitigation.READ_AS_TEXT_NEVER_EXECUTED,
        ),
    ),
    AcceptedType(
        mime="application/x-bibtex",
        extensions=(".bib", ".bibtex"),
        route=IngestionRoute.CITATION,
        sniff=SniffKind.TEXT,
        mitigations=(*_UNIVERSAL, Mitigation.READ_AS_TEXT_NEVER_EXECUTED),
    ),
    AcceptedType(
        mime="application/x-research-info-systems",
        extensions=(".ris",),
        route=IngestionRoute.CITATION,
        sniff=SniffKind.TEXT,
        mitigations=(*_UNIVERSAL, Mitigation.READ_AS_TEXT_NEVER_EXECUTED),
    ),
)
"""§7.6's launch allowlist. **[DECIDED — founder, 2026-08-21]**

Ordered as §7.6's own table reads, so the two documents can be compared line by line.
Twenty rows covering the eleven families §7.6 names: several MIME types share a family
where a family is several formats — audio is five, images are four — and the row rather
than the family is the unit, because a row is what a signature and a cap attach to.
"""

BY_MIME: Final[dict[str, AcceptedType]] = {entry.mime: entry for entry in ACCEPTED_TYPES}

_MAX_SIGNATURE_REACH: Final = max(
    (signature.offset + len(signature.prefix))
    for entry in ACCEPTED_TYPES
    for signature in (*entry.signatures, *entry.all_of)
)

HEAD_BYTES: Final = max(_MAX_SIGNATURE_REACH, 16)
"""How many leading bytes a sniff needs.

Derived from the registry rather than fixed at a round number, so adding a row with a
deeper signature cannot silently read past the buffer the sniffer was given. Floored at 16
so the read is never so small that a short file's header is ambiguous.
"""


def by_mime(mime: str) -> AcceptedType | None:
    """The row for a declared MIME type, or `None` if no row accepts it."""
    return BY_MIME.get(mime.split(";", 1)[0].strip().lower())


def routes(entries: Iterable[AcceptedType] = ACCEPTED_TYPES) -> frozenset[IngestionRoute]:
    """Which routes a set of rows needs. What `runtime.py` resolves against."""
    return frozenset(entry.route for entry in entries)


def for_routes(available: frozenset[IngestionRoute]) -> tuple[AcceptedType, ...]:
    """The rows whose route is currently served and which can be decoded — §7.6's property 1
    (§32.44).

    **This is what makes "the composer never offers a type the backend cannot process" a
    fact rather than an aspiration.** A route whose engine is unconfigured or whose model
    is absent is a route that cannot produce extracted content, and a registry that kept
    offering its types would be a registry publishing a promise the deployment cannot
    keep. Availability is asked of the engine, never inferred from the fact that a
    configuration value was set.
    """
    return tuple(
        entry for entry in ACCEPTED_TYPES if entry.route in available and entry.decodable()
    )


__all__ = [
    "ACCEPTED_TYPES",
    "AUDIO_MAX_BYTES",
    "BY_MIME",
    "DOCUMENT_MAX_BYTES",
    "HEAD_BYTES",
    "AcceptedType",
    "IngestionRoute",
    "Mitigation",
    "RegistryError",
    "Signature",
    "SniffKind",
    "by_mime",
    "for_routes",
    "routes",
    "signature_matches",
]
