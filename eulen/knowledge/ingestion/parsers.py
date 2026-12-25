"""The engine-agnostic parse contract: one protocol, §10.4's chunk schema, and nothing
about which engine implements it (§10.3.4, §10.4, §32.12, §32.38).

**This module is why §10.3.4's bake-off changes a configuration value and a dependency
rather than the pipeline.** Every engine — the structural parser, whichever OCR engine the
Arabic acceptance gate selects, the transcriber — emits `ParsedDocument`, and nothing
downstream of here knows which one produced it. The bake-off's outcome is then a settings
value and a line in a dependency group.

**`(page, bbox)` travels on the block, and both or neither.** §10.4 makes
`(document_id, page, bbox)` the addressing primitive because `EULEN_UX_BLUEPRINT.md` §6.2
promises the passage rather than the title, and that promise silently depends on the parse
stage emitting coordinates. A parser that produced text without them would produce a corpus
that has to be re-ingested to add them. `corpus_chunks`' check constraint is the schema
half of the same rule; `ParsedBlock` is the parse half, so a block cannot be constructed
with a rectangle it cannot address.

**A rectangle arrives here already normalised.** `geometry.normalise` settles the axis and the
scale once, so an OCR engine reporting pixels on a rendered image and a structural parser
reporting points on the page produce the same `Rect` and no consumer has to know which.

**Confidence is per page and is published, not inferred** (§10.3.3). A parser reports what
it actually knows: a structural parser reading a text layer reports the extraction signals,
an OCR engine reports its own recognition scores. `quality.py` turns those into flags. The
one thing a parser must not do is report a confidence it did not measure, because §10.3.3's
routing decision publishes its own precision and recall and a fabricated input would make
that number a fiction about a real cost model.

**An unavailable engine is a fact, not an exception** (§32.44). `available()` is asked
before a route is offered and before a job is enqueued, so an unconfigured OCR engine
removes image types from the accepted-type registry rather than producing an upload that
fails at parse time.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, Protocol, runtime_checkable

from eulen.knowledge.geometry import Rect

MAXIMUM_CHARACTERS: Final = 25 * 1024**2
"""The most text one file may unpack into: as much as the largest plain file holds. Half a megabyte
of Word file held four times that, and was cut into 105,000 passages (measured 2026-12-24)."""


class BlockKind(StrEnum):
    """What a parser thought a block was.

    Coarse on purpose. §10.3.1's cleaning stage discards front matter, indices, boilerplate
    and page furniture and retains core academic content, and that decision needs to know
    which blocks are furniture — but it does not need a taxonomy of forty labels, and a
    fine one would differ per engine and stop being comparable across a bake-off.
    """

    HEADING = "heading"
    TEXT = "text"
    TABLE = "table"
    CAPTION = "caption"
    FURNITURE = "furniture"
    """Running heads, page numbers, footers — what §10.3.1 discards.

    Kept as a label rather than dropped by the parser, because the discard is a chunking
    decision made where the whole document is visible, and a parser that dropped page
    furniture itself would also drop the evidence that it did.
    """
    PREFORMATTED = "preformatted"
    """Text whose line breaks and indentation are part of what it says: source code, a
    configuration file, a fenced block, a Markdown list.

    The chunker treats it as the exact slice it is — never stripped of its leading
    indentation, cut at a line end before anywhere else, and rejoined with nothing added —
    because the prose rules (outer whitespace trimmed, a cut rejoined with a space) re-indent
    Python and move a YAML key to another parent, which changes what the file means rather
    than how it is laid out.
    """


@dataclass(frozen=True, slots=True)
class ParsedBlock:
    """One addressable unit of extracted content (§10.4)."""

    text: str
    kind: BlockKind = BlockKind.TEXT
    page: int | None = None
    """The 1-based page this block came from, or `None` where the source has no pages.

    A DOCX has no page 3 — pagination is a rendering property of a word processor, not a
    property of the file — and inventing one would produce a citation whose highlight
    nobody can open.
    """

    bbox: Rect | None = None
    """The block's rectangle on `page`, already in fractions of the visible, rotated page.

    Paired with `page` by the check below for the reason `corpus_chunks` pairs the columns:
    a bbox without a page addresses nothing, and a page whose rectangle was lost cannot
    satisfy §10.12's second verification.
    """

    confidence: float | None = None
    """What the engine thought of this block, in `[0, 1]`, or `None` where it said nothing.

    An OCR engine reports a recognition score per line; a structural parser reading a text
    layer has no equivalent and reports `None` rather than `1.0` — see this module's
    docstring on why a fabricated confidence is worse than an absent one.
    """

    starts_at_seconds: int | None = None
    """When a recording reaches this block, in whole seconds from its start. `None` for a source
    that is not a recording, and for one whose transcript came without times."""

    def __post_init__(self) -> None:
        if (self.page is None) != (self.bbox is None):
            raise ParseContractError(
                "A block carries a page and a rectangle together or neither (§10.4). "
                f"page={self.page!r}, bbox={self.bbox!r}."
            )
        if self.page is not None and self.page < 1:
            raise ParseContractError(f"Pages are 1-based; {self.page} is not a page.")
        if self.confidence is not None and not 0.0 <= self.confidence <= 1.0:
            raise ParseContractError(f"A confidence of {self.confidence} is not in [0, 1].")


@dataclass(frozen=True, slots=True)
class ParsedPage:
    """One page's worth of blocks, and what the parser measured about it (§10.3.3).

    A page rather than a flat block list, because all three quality gates are per page:
    extraction confidence is a page-level routing decision, repetition collapse is a
    page-level VLM failure, and a script mismatch is a page-level symptom. A parser that
    returned only blocks would force the gates to reconstruct pages from block metadata.
    """

    number: int
    blocks: tuple[ParsedBlock, ...] = ()
    confidence: float | None = None
    """The engine's own confidence in this page, where it has one."""

    replacement_ratio: float = 0.0
    """The share of characters that came back as U+FFFD (§10.3.3 gate 1).

    Measured rather than declared: it is the cheapest signal that a text layer is present
    but broken, which is a different fact from a text layer being absent, and §10.3.3 routes
    at `>= 0.3`.
    """

    recovered_characters: int = 0
    """How many of this page's characters the layout stage dropped and the text layer supplied
    (§32.91): zero for every page a parser read whole, which is nearly all of them."""

    @property
    def text(self) -> str:
        return "\n".join(block.text for block in self.blocks if block.text.strip())

    @property
    def character_count(self) -> int:
        return sum(len(block.text) for block in self.blocks)


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    """What any engine produces, whatever it read (§10.3.4)."""

    pages: tuple[ParsedPage, ...] = ()
    blocks: tuple[ParsedBlock, ...] = ()
    """Blocks belonging to no page — the whole of an unpaginated source.

    Two containers rather than one, because "this document has three pages" and "this
    document has no pages" are different facts and a single list with nullable page numbers
    would make the second indistinguishable from a parser that forgot to record them.
    """

    engine: str = ""
    """Which engine produced this, as `corpus_documents.parse_engine` stores it.

    Text rather than an enum for the reason the column is: the engine choice is settled by
    a bake-off, and a native enum would turn its outcome into a migration over rows that
    were accurate when written.
    """

    born_digital: bool = True
    """Whether this came from a usable text layer rather than from OCR (§10.3.2).

    Recorded because it is the branch the ingestion cost model turns on, and because
    §10.3.2's "born-digital documents consume no OCR budget" is only assertable by
    instrumentation if the instrument exists.
    """

    page_count: int | None = None
    """How many pages the *source* has, which is not the same as `len(pages)`.

    A scanned PDF whose OCR failed on page 40 still has 120 pages, and
    `attachments.page_count` records what the student uploaded rather than what parsed.
    """

    billed_audio_seconds: int = 0
    """Seconds of audio a transcription engine was billed for, as the provider reported them
    (rounded up to the second); zero for every engine that does not bill per second."""

    billed_model: str | None = None
    """The model a per-second engine billed under, so the charge names its price (§18.3)."""

    estimated_ocr_pages: int = 0
    """Page analyses a hosted OCR service may have billed without returning a result: accepted
    and never read, or ended by a `5xx` (§32.110). Recorded as Eulen's, flagged as estimates."""

    estimated_audio_seconds: int = 0
    """Seconds of audio attempts a `5xx` ended before the one that answered may have been
    billed for (§32.110); recorded as Eulen's, flagged as estimates."""

    warnings: tuple[str, ...] = field(default_factory=tuple)
    """What the engine wanted to say about this parse, for the ingestion log.

    Never model-visible and never a quality flag: flags are `quality.py`'s, computed from
    measurements rather than from an engine's prose, so a change of engine cannot change
    what a flag means.
    """

    unread_pages: tuple[int, ...] = ()
    """The pages the engine reported it could not read: 1-based, ascending, none of them in
    `pages`.

    **A page that is absent is not a page that was empty.** An engine that drops one in
    silence hands the corpus a document with a hole nobody can find, and §10.3.3's discipline
    is flag rather than delete, never dropped silently at parse time. They are named here
    rather than left in `warnings`, which is prose for a log, so that `Pipeline` can read them
    another way or refuse the file with the page numbers in the refusal (§32.86).
    """

    @property
    def all_blocks(self) -> tuple[ParsedBlock, ...]:
        """Every block in reading order — paginated first, in page order, then the rest."""
        ordered: list[ParsedBlock] = []
        for page in self.pages:
            ordered.extend(page.blocks)
        ordered.extend(self.blocks)
        return tuple(ordered)

    @property
    def text(self) -> str:
        return "\n".join(block.text for block in self.all_blocks if block.text.strip())


class ParseContractError(ValueError):
    """A parser produced something the chunk schema cannot store.

    A programming error in an engine adapter, raised where the adapter built the block
    rather than where the corpus refused it — so the stack names the engine.
    """


class DocumentParseError(Exception):
    """An engine was given bytes it could not read.

    Distinct from `ParseContractError`, which is Eulen's bug, and from an empty parse,
    which is a real document with nothing in it. This is the file's problem, and it ends as
    an honest `failed` ingest status rather than as an empty document nobody can explain.

    `billed_units` is what the engine had already been **paid for** when it failed — OCR
    pages a hosted service read and charged for before page forty refused. A failure is not
    a refund from the vendor, so the count travels with the error to whoever records spend
    (`metering.UploadMetering.record_failure`, `batch._record_failed_ocr`): a run that died
    mid-document still cost what it cost, and the ledger should say so.
    """

    def __init__(
        self, engine: str, reason: str, *, billed_units: int = 0, estimated_units: int = 0
    ) -> None:
        # `args` stays what this, or a subclass, was called with: an error raised in a child
        # process (`apart.py`) is rebuilt here by calling it with them again.
        self.engine = engine
        self.reason = reason
        self.billed_units = billed_units
        self.estimated_units = estimated_units
        """Units an attempt may have been billed for without reporting them, at their upper
        bound (§32.110): recorded as Eulen's, flagged as estimates."""

    def __str__(self) -> str:
        return f"{self.engine} could not parse the document: {self.reason}"


@runtime_checkable
class DocumentParser(Protocol):
    """The one contract every engine implements (§10.3.4).

    Deliberately synchronous. Parsing is CPU-bound work — a layout model, a zip reader, an
    ONNX session — and an `async def` that never awaits would be a lie about where the
    event loop is. Callers run it through `asyncio.to_thread`, exactly as `data/objects.py`
    wraps `boto3`.
    """

    @property
    def name(self) -> str:
        """The engine's identifier, stored on `corpus_documents.parse_engine`."""
        ...

    def available(self) -> bool:
        """Whether this engine can actually run here (§32.44).

        False for an unconfigured engine, a missing dependency, or an absent model. Asked
        before a type is offered, never inferred from configuration being present.
        """
        ...

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        """Read `data` into §10.4's schema.

        `language` is the document's declared language where one is known — an OCR engine
        selects a recognition model from it, and a structural parser ignores it. It is a
        hint and never a filter: a parser that refused a page because its script did not
        match would be making §10.3.3's third gate's decision, in the one place that cannot
        see the whole document.
        """
        ...


@runtime_checkable
class Warmable(Protocol):
    """A parser that holds something expensive it would otherwise build on its first document
    (§32.89): the structural parser's layout and table models."""

    def warm_up(self) -> None:
        """Build it now. Safe to call once, from a worker thread, before any document."""
        ...


class TextSyntax(StrEnum):
    """How a text file's own structure divides it, for the route that reads text as text.

    Decided by the pipeline from what it knows of the file — the accepted type's MIME and
    the name it was uploaded under — because the bytes alone cannot settle it: a JSON file
    is a valid Python expression, and Markdown is indistinguishable from prose until a
    parser has read it.
    """

    PROSE = "prose"
    """Paragraphs separated by blank lines, read by the prose rules."""
    MARKDOWN = "markdown"
    """CommonMark block structure: a heading, a paragraph, a fenced block, a list."""
    PYTHON = "python"
    """Python statements, a definition with everything its body holds."""
    SOURCE = "source"
    """Any other source or configuration file: blank-line blocks with their indentation."""

    # The bracket languages, one member per lexical family: what differs between them is only
    # which spans are strings and comments, whose brackets do not count (`source.py`).
    C_LIKE = "c_like"
    """C, C++ and C#: `//` and `/* */` comments, `"…"` strings, `'x'` character literals."""
    RUST = "rust"
    """Rust: C's lexing plus raw strings (`r#"…"#`); a lifetime (`'a`) is not a literal."""
    GO = "go"
    """Go: C's lexing plus backquoted raw strings."""
    JVM = "jvm"
    """Java, Kotlin and Swift: C's lexing plus `\"\"\"…\"\"\"` text blocks."""
    SCRIPT = "script"
    """JavaScript and TypeScript (and JSX/TSX): `'…'`, `"…"` and template strings, and regex
    literals where a value is expected."""
    PHP = "php"
    """PHP: C's comments plus `#` line comments, and `'…'`/`"…"` strings."""
    CSS = "css"
    """CSS: `/* */` comments and quoted strings around rule blocks."""


@runtime_checkable
class SyntaxAware(Protocol):
    """A parser that reads text along the structure `syntax` names (`TextSyntax`).

    The capability rather than a change to `DocumentParser.parse`, because only the
    text route has a syntax to be told about, and every other engine would be accepting
    an argument it can only ignore.
    """

    def parse_text(
        self,
        data: bytes,
        *,
        syntax: TextSyntax,
        target_characters: int,
        language: str | None = None,
    ) -> ParsedDocument:
        """`DocumentParser.parse`, with the file's structure named.

        `target_characters` is the chunk target the pipeline will pack to: a unit of the
        file's structure at or under it is kept whole as one block, and only a longer one is
        divided along the structure inside it.
        """
        ...


@runtime_checkable
class OcrEngine(Protocol):
    """A parser that reads pixels, and the one extra thing §7.6 requires it to declare.

    **Handwriting is a distinct capability from typeset OCR**, and §7.6 accepts handwritten
    notes from day one — so the acceptance bar in §10.3.4 has to include it. Declaring it on
    the engine is what lets `bakeoff.py` score it per engine and what stops "we have OCR"
    being read as "we can read a student's lecture notes".
    """

    @property
    def name(self) -> str: ...

    def available(self) -> bool: ...

    def handles_handwriting(self) -> bool:
        """Whether this engine is accepted for handwritten input (§7.6, §10.3.4).

        Answered from the acceptance gate's recorded outcome rather than from a vendor
        claim: `bakeoff.py` writes the result, `runtime.py` reads it, and an engine that has
        not been scored on handwriting answers `False`.
        """
        ...

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        """Read rendered pages into §10.4's schema."""
        ...


@dataclass(frozen=True, slots=True)
class PageImage:
    """One rendered page, ready for an OCR engine.

    Rendered rather than passed as a file, because §10.3.2's branch decides *per document*
    whether pixels are needed at all and an engine handed a PDF would render it again.
    Rendering once also produces the `page/` object §4.3 retains for citation highlighting,
    so the expensive step happens once and serves both.
    """

    number: int
    content: bytes
    """PNG bytes. A lossless format, because an OCR engine reading a JPEG artefact is
    reading a compression decision rather than the page."""

    width: int
    height: int
    """The rendered extent in pixels — what an engine's boxes are expressed in, and what
    `geometry` needs to turn them into fractions."""


__all__ = [
    "BlockKind",
    "DocumentParseError",
    "DocumentParser",
    "OcrEngine",
    "PageImage",
    "ParseContractError",
    "ParsedBlock",
    "ParsedDocument",
    "ParsedPage",
    "SyntaxAware",
    "TextSyntax",
    "Warmable",
]
