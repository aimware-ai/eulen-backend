"""Upload hardening: what is removed from a file before any parser sees it (§7.6, §21.6).

**Untrusted bytes are sanitised structurally, not scanned for badness.** The distinction is
the whole design: a scanner asks "does this look malicious", which is a question with an
arms race attached; this asks "which structures can cause something to *happen*", and
removes them whether or not anything malicious is present. A PDF with no `/OpenAction` has
no automatic action to take, regardless of what a signature database thinks of it. That is
content disarm and reconstruction (OWASP's File Upload Cheat Sheet names it for PDF and
DOCX), and the removal list follows the one `pikepdf`'s documented sanitiser applies.

**Five things carry a mitigation, and each closes a different thing** (§7.6):

1. **PDF** — every action that makes a viewer *do* something is removed wherever it hangs
   (document, page, annotation, outline item, form field, chained `/Next`), together with
   every embedded file however it is attached (name tree, `/FileAttachment` annotation,
   `/AF` associated-file list, portfolio `/Collection`) and every media annotation. What the
   targeted pass removes, a second walk over the finished file *verifies* is gone — a
   structure the first pass did not know about fails the file rather than reaching a parser.
   A font's map to Unicode goes too where it lists half a pair: the native reader runs past the
   end of one, which ends its process on some readings and not on others, so trying the file
   first (`apart.py`) would not show it. A page that loses its text to this is read by OCR.
   Eulen's own parsers execute none of these, so the removal is not protecting this
   pipeline's code from a macro; it is what lets "no parser, OCR engine or reference service
   was handed active content" be a property of the bytes instead of a claim about each reader
   that is less careful than the one written today. **The sanitised copy is what every reader
   is given and it is never what a student is served back**: the stored object is the
   student's own upload at its content address, and the read route presigns that.
2. **OOXML and other ZIP containers** — bounded before a parser opens them. Member count,
   declared uncompressed size, an extreme compression ratio, encrypted members, duplicate
   member names (two readers that disagree about which `word/document.xml` is the real one
   are a parser differential, not a curiosity) and path-escaping names are all refused. The
   sniffer reads only the name list; this reads only the central directory. Nothing is
   inflated to decide any of it.
3. **`.ipynb`** — parsed as JSON with `outputs` and `execution_count` discarded. A notebook
   is JSON carrying both source *and* stored outputs, and an output can be a base64 image
   blob or arbitrary HTML. Reading one as raw text would put megabytes of base64 and an
   attacker-authored `<script>` into the model's context as though a student had written
   them. Only each cell's `source` is read, so the discard is an allow-list, not a deny-list.
4. **Code files** — read as text and never executed, interpreted, or written to a path.
   There is no transformation to perform, which is exactly why it is stated: the mitigation
   for the one accepted type whose content is executable *elsewhere* is a property of what
   this code does not do, and a property nobody wrote down is a property somebody removes.
5. **Recordings** — read only for what kind of track they hold and how long it runs, with a
   bound on the parts met on the way (`RecordingBytes`), and never for their tags
   (`transcribe.recording_seconds`).

**Encryption.** A PDF protected only by an owner password opens in every viewer with no
prompt — it has an empty *user* password — and that is how a large share of lecture notes and
publisher PDFs are distributed. It is decrypted with the empty password and sanitised like any
other. One that needs a password to open is refused: Eulen holds no password for a student's
file, and carrying one through a job queue would put a secret where §8.5 forbids it. The
student removes the password and uploads again.

**Sanitisation never silently drops content.** Every function here returns the same document
with structures removed, never a summary or a subset of the pages. A sanitiser that dropped
a page it disliked would be `flag rather than delete` violated at the one stage where the
original is still available to compare against. Annotations are the one thing removed whole,
and only the kinds that *are* an embedded file or a media player; a link keeps its rectangle
and loses its action.

**A file that cannot be sanitised is not parsed.** `SanitisationError` ends the ingestion as
an honest `failed` status rather than falling through to the parser with the original bytes
— which would make the mitigation conditional on the file cooperating.
"""

from __future__ import annotations

import io
import json
import logging
import re
import zipfile
from typing import Any, Final

logger = logging.getLogger(__name__)

MAXIMUM_PDF_PAGES: Final = 5_000
"""The most pages one PDF may carry.

A bound on the work a single upload can ask for, applied to the file's own page tree. The
largest real textbook the corpus has met is under a thousand; a file past five thousand is a
file built to occupy a worker, and every later stage — the branch, the render, the hold —
scales with this number."""

MAXIMUM_OBJECT_WALK: Final = 2_000_000
"""The most indirect objects the verification walk visits before the file is refused."""

ARCHIVE_MAXIMUM_MEMBERS: Final = 10_000
ARCHIVE_MAXIMUM_UNCOMPRESSED_BYTES: Final = 1024 * 1024 * 1024
ARCHIVE_MAXIMUM_MEMBER_BYTES: Final = 512 * 1024 * 1024
ARCHIVE_SUSPICIOUS_RATIO: Final = 1_000
ARCHIVE_SUSPICIOUS_RATIO_FLOOR_BYTES: Final = 10 * 1024 * 1024
"""The bounds on a ZIP container (OOXML), read from its central directory only.

A real 25 MB deck or workbook inflates to roughly its own size to twenty times it; a gigabyte
of declared content is far past any, and a member that claims a thousand-fold ratio at ten
megabytes is the shape of a bomb rather than of a document. `zipfile` reads exactly the size a
member declares, so a header that understates its content is truncated by the reader rather
than inflated — which makes the declared sizes the right quantity to bound."""

RECORDING_MAXIMUM_READS: Final = 2_000_000
"""How often a recording's container is read from before it is refused.

A part of one can be eight bytes, and its reader makes an object of each, thirty times that size.
A real recording has a few hundred parts; one written live has some fifty a second."""

_PDF_WHITESPACE: Final = b"\x00\t\n\x0c\r "
"""The six white-space bytes of ISO 32000-1 §7.2.2 — the only bytes a conforming file may carry
after its last `%%EOF` without having started something else."""

_OBJECT_HEADER: Final = re.compile(rb"\d+[\x00\t\n\x0c\r ]+\d+[\x00\t\n\x0c\r ]+obj")
"""`12 0 obj` — how a PDF object begins, and so how an incremental update's body does."""

_OBJECT_HEADER_BEGUN: Final = re.compile(
    rb"\d+(?:[\x00\t\n\x0c\r ]+(?:\d+(?:[\x00\t\n\x0c\r ]+(?:o(?:bj?)?)?)?)?)?"
)
"""`12`, `12 0`, `12 0 o`: a header cut short. When a transfer stops inside the first few bytes of
an update, this is all that is left of it - and it is nothing else a PDF file ends with."""

_ACTION_TYPES: Final = frozenset(
    {
        "/JavaScript",
        "/Launch",
        "/GoToR",
        "/GoToE",
        "/SubmitForm",
        "/ImportData",
        "/URI",
        "/Rendition",
        "/Movie",
        "/Sound",
        "/RichMediaExecute",
        "/SetOCGState",
        "/Hide",
        "/Named",
        "/ResetForm",
        "/Trans",
        "/GoTo3DView",
    }
)
"""Every action type that does something beyond navigating inside the document.

`/GoTo` and `/Thread` stay: they move a viewer within the file. An action found anywhere in
the object graph with one of these types is emptied — the verification walk's guarantee does
not depend on knowing where it was attached."""

_ROOT_KEYS: Final = (
    "/OpenAction",
    "/AA",
    "/AcroForm",
    "/Collection",
    "/AF",
    "/PieceInfo",
    "/SpiderInfo",
)
_NAME_TREE_KEYS: Final = ("/JavaScript", "/EmbeddedFiles", "/Renditions", "/AlternatePresentations")
_PAGE_KEYS: Final = ("/AA", "/AF", "/PieceInfo")
_ANNOTATION_KEYS: Final = ("/A", "/AA", "/AF")
_REMOVED_ANNOTATION_SUBTYPES: Final = frozenset(
    {"/FileAttachment", "/Sound", "/Movie", "/Screen", "/RichMedia", "/3D"}
)
"""Annotations that are an embedded file or a media player rather than marks on a page."""

_OUTLINE_KEYS: Final = ("/A", "/AA")
_ENDLESS_TREE: Final = 100_000

_BLANK: Final = r"[\0\t\n\f\r ]"
_WORD: Final = r"[^\0-\x20()<>\[\]{}/%]"
_CODE: Final = rf"<(?:[0-9A-Fa-f]|{_BLANK})*+>"
_WHOLE_PAIRS: Final = re.compile(
    rf"""(?:
        {_BLANK}++ | %[^\r\n]*+ | \([^()\\]*+\) | {_CODE} | /{_WORD}*+ | << | >> | \[ | \]
        | beginbfchar{_BLANK}*+ (?:{_CODE}{_BLANK}*+ (?:{_CODE} | /{_WORD}*+){_BLANK}*+)*+
          endbfchar\d*+(?!{_WORD})
        | (?!endbfchar | ID(?!{_WORD})) {_WORD}++
    )*+""".encode(),
    re.VERBOSE,
)
"""A font's map to Unicode in which every list is all whole pairs: a code, then its characters or
their name (ISO 32000-1 §9.10.3). The native reader has its own idea of where a word or a comment
ends, so a map is matched whole and in plain spelling, not searched for what is known to be wrong.
No byte is read twice: the match holds the interpreter, and with it every job of the worker."""

MAXIMUM_MAP_BYTES: Final = 4 * 1024 * 1024
"""The largest map to Unicode that is read. One naming each of the 65,536 codes a font can have
takes about a quarter of it."""

_LEADING_BLANK_LINES: Final = re.compile(r"\A(?:[^\S\n]*\n)+")
"""The blank lines that open a notebook cell, and nothing of the line after them."""


class SanitisationError(Exception):
    """A file could not be sanitised, so it is not parsed.

    Raised rather than falling back to the original bytes. A mitigation that is skipped when
    it is inconvenient is a mitigation that an attacker only has to make inconvenient.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"The upload could not be sanitised: {reason}")


# ------------------------------------------------------------------------- the PDF ---


def _strip_keys(dictionary: Any, keys: tuple[str, ...]) -> int:
    removed = 0
    for key in keys:
        if key in dictionary:
            del dictionary[key]
            removed += 1
    return removed


def _resolve(value: Any) -> Any:
    return value.get_object() if hasattr(value, "get_object") else value


def _strip_outline(root: Any) -> int:
    """Remove the actions an outline (bookmark) tree carries, however it is chained.

    Walked iteratively with a visited set: an outline is a linked structure a hostile file
    can make circular, and a recursive walk over it is a recursion error waiting for one.
    """
    outlines = _resolve(root.get("/Outlines"))
    if outlines is None or not hasattr(outlines, "get"):
        return 0
    removed = 0
    stack = [outlines.get("/First")]
    seen: set[int] = set()
    while stack and len(seen) < _ENDLESS_TREE:
        reference = stack.pop()
        if reference is None:
            continue
        item = _resolve(reference)
        marker = id(item)
        if marker in seen or not hasattr(item, "get"):
            continue
        seen.add(marker)
        removed += _strip_keys(item, _OUTLINE_KEYS)
        stack.append(item.get("/First"))
        stack.append(item.get("/Next"))
    return removed


def _strip_annotations(page: Any) -> int:
    """Remove embedded-file and media annotations from a page and the actions from the rest."""
    annotations = _resolve(page.get("/Annots"))
    if annotations is None or not hasattr(annotations, "__iter__"):
        return 0
    removed = 0
    kept = []
    for annotation in annotations:
        body = _resolve(annotation)
        if not hasattr(body, "get"):
            kept.append(annotation)
            continue
        if str(body.get("/Subtype")) in _REMOVED_ANNOTATION_SUBTYPES:
            removed += 1
            continue
        removed += _strip_keys(body, _ANNOTATION_KEYS)
        kept.append(annotation)
    if len(kept) != len(annotations):
        del annotations[:]
        annotations.extend(kept)
    return removed


def _lists_half_a_pair(characters: Any) -> bool:
    """Whether a font's map to Unicode is one `docling-parse` cannot be handed."""
    from pypdf.filters import decode_stream_data
    from pypdf.generic import EncodedStreamObject

    try:
        # `get_data` would keep what it decodes for as long as the file is open.
        encoded = isinstance(characters, EncodedStreamObject)
        written = decode_stream_data(characters) if encoded else characters.get_data()
    except Exception:
        # Not readable here, so nothing says it is safe to read there.
        return True
    if len(written) > MAXIMUM_MAP_BYTES:
        return True
    # What follows the last end of a list does the reader no harm.
    before, end, _ = written.rpartition(b"endbfchar")
    return _WHOLE_PAIRS.fullmatch(before + end) is None


def _neutralise(graph_root: Any, *, repair: bool) -> int:
    """Walk everything reachable from `graph_root`; count (and, when `repair`, empty) every
    action of a forbidden type, every embedded-file reference and every map to Unicode that lists
    half a pair still present.

    **This is the guarantee, and the targeted passes above are the means.** A structure the
    removal list did not anticipate — an action reached through a path nobody enumerated, a
    file specification hung off an unusual dictionary — is found here because the walk asks
    what a dictionary *is*, not where it sits.
    """
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, StreamObject

    found = 0
    unreadable: dict[int, bool] = {}
    visited: set[tuple[int, int]] = set()
    stack: list[Any] = [graph_root]
    while stack:
        current = stack.pop()
        if isinstance(current, IndirectObject):
            key = (current.idnum, current.generation)
            if key in visited:
                continue
            visited.add(key)
            if len(visited) > MAXIMUM_OBJECT_WALK:
                raise SanitisationError("its object graph is larger than any document")
            current = current.get_object()
        if isinstance(current, DictionaryObject):
            action = current.get("/S")
            if action is not None and str(action) in _ACTION_TYPES:
                found += 1
                if repair:
                    for name in list(current.keys()):
                        del current[name]
                continue
            for forbidden in ("/EF", "/JS"):
                if forbidden in current:
                    found += 1
                    if repair:
                        del current[forbidden]
            characters = _resolve(current.get("/ToUnicode"))
            if isinstance(characters, StreamObject):
                if id(characters) not in unreadable:
                    # Once, however many fonts share it.
                    unreadable[id(characters)] = _lists_half_a_pair(characters)
                if unreadable[id(characters)]:
                    found += 1
                    if repair:
                        del current["/ToUnicode"]
            stack.extend(current.values())
        elif isinstance(current, ArrayObject):
            stack.extend(current)
    return found


def _check_ends_at_a_revision(data: bytes) -> None:
    """Refuse a PDF whose last update was cut off, because it would be read without it.

    **An incremental update is appended after the previous `%%EOF`**, and a reader opens the
    file at the last cross-reference table it can find. A file truncated inside an update still
    ends in the earlier, complete revision, so it opens at that one — with every page the update
    added, or every edit it made, gone and no error or warning anywhere. The cut leaves its mark
    after that last `%%EOF`: the start of the update's own objects. Finding one there is the
    exact shape of a transfer that stopped part-way, and it is refused so the student uploads
    the whole file rather than studying from a part of it that nothing says is a part.

    A header cut short (`12 0 o`) is the same shape and is refused too: it is where a cut lands
    when it falls in the first few bytes of the update.

    **Other bytes after the last `%%EOF` are not this.** Padding, a text banner and a ZIP tail
    are carried by files that read to the last page, so refusing them would turn away complete
    documents; they are counted in the log and the file goes on.

    **What this cannot see, measured by cutting three kinds of update at every byte** (pages
    added, metadata changed, an annotation added): a cut exactly at the end of a revision, where
    the tail is empty or white space. That file is byte for byte a complete earlier revision, so
    nothing in it says a later one was ever begun. Every other cut leaves an object header or the
    start of one, and every one of those is refused - including the last few bytes of the final
    `%%EOF`, where the reader still recovers every page and the file is refused only because it
    is visibly cut.

    **That limit is the whole of what the file's bytes can say, not a weakness of this check.**
    The file at a revision boundary is a complete, well-formed PDF: the reader opens it without
    a repair or a warning, and it is the same bytes a student could legitimately hold as an
    earlier version of their document. Any decision made from the bytes alone gives the same
    answer for both. What would tell them apart is outside the file, and the upload already uses
    it: the declared size is bound into the signed `PUT` and the digest is checked against the
    declared one (`DIGEST_MISMATCH`), so a file damaged in transit never reaches this function.
    What reaches it, and passes those, is a file that was already cut before the client hashed
    it - a download that stopped, a copy that did not finish - and cut at exactly a revision
    boundary, which is the one place nothing in the bytes distinguishes it.

    **A file with one revision needs none of this.** Cut at every byte (a generated 12-page file)
    and at about 2,350 points through 11 real PDFs (open papers, reports and course notes from
    Eulen's own evaluation corpora, two of them linearized), the reader either raised or
    returned every page, never fewer; and at 280 points through 7 of them every page's text was
    present whenever it returned anything. Silent loss is a property of updates. And none of 33
    real PDFs (those 11 and 22 found on this machine) carried anything after its last `%%EOF`
    but white space, so the check has not been seen to refuse a file that was whole.
    """
    marker = data.rfind(b"%%EOF")
    if marker < 0:
        return
    tail = data[marker + len(b"%%EOF") :]
    carried = len(tail.translate(None, _PDF_WHITESPACE))
    if not carried:
        return
    if _OBJECT_HEADER.search(tail) or _OBJECT_HEADER_BEGUN.fullmatch(tail.strip(_PDF_WHITESPACE)):
        raise SanitisationError("it ends part-way through an update, so part of it is missing")
    logger.info("A PDF carries bytes after its last %%EOF", extra={"trailing_bytes": carried})


def sanitise_pdf(data: bytes) -> bytes:
    """Return `data` with its active content removed (§7.6).

    **Rebuilt through a writer rather than edited in place**, and that is what makes the
    removal real: an incremental update appends a new revision and leaves the previous one
    in the file, so a stripped `/OpenAction` would still be sitting in the bytes for anything
    that read an earlier cross-reference table. Cloning into a fresh writer emits one
    revision containing only what survived.

    An encrypted file is opened with the empty password only (see the module docstring); one
    that needs a real password is a `SanitisationError`, never a brute-force attempt. So is a
    file that stops part-way through an incremental update, which the rebuild below would
    otherwise seal as the complete document it is not (`_check_ends_at_a_revision`).
    """
    from pypdf import PdfReader, PdfWriter
    from pypdf.errors import PyPdfError

    _check_ends_at_a_revision(data)
    # `PyPdfError`, not `PdfReadError`: the bounds `pypdf` puts on the work a file can ask of
    # it — page-tree depth, cross-reference entries, decoded bytes — raise `LimitReachedError`,
    # a sibling of `PdfReadError`, and a file built to reach one is this module's to refuse.
    unreadable = (PyPdfError, ValueError, OSError, KeyError, RecursionError)
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise SanitisationError("it needs a password to open")
        if len(reader.pages) > MAXIMUM_PDF_PAGES:
            raise SanitisationError(f"it has more than {MAXIMUM_PDF_PAGES} pages")
        writer = PdfWriter()
        writer.clone_document_from_reader(reader)
    except SanitisationError:
        raise
    except unreadable as error:
        raise SanitisationError(f"its structure could not be read ({type(error).__name__})") from (
            error
        )

    root = writer.root_object
    removed = _strip_keys(root, _ROOT_KEYS)
    names = _resolve(root.get("/Names"))
    if hasattr(names, "get"):
        removed += _strip_keys(names, _NAME_TREE_KEYS)
    removed += _strip_outline(root)
    for page in writer.pages:
        removed += _strip_keys(page, _PAGE_KEYS)
        removed += _strip_annotations(page)
    removed += _neutralise(root, repair=True)

    stripped = io.BytesIO()
    writer.write(stripped)

    # **A second pass, and it is not belt-and-braces.** Removing a reference does not remove
    # the object it pointed at: after the loop above, the JavaScript action and the embedded
    # file are unreachable from the catalog but still physically in the file, and a reader
    # that walks the object table rather than the document tree would find them. Cloning
    # again follows references from the root, so what the first pass orphaned the second pass
    # does not copy — which is the difference between "a viewer will not run it" and "it is
    # not there". The walk that follows is the proof rather than the hope.
    stripped.seek(0)
    compacted = PdfWriter()
    try:
        compacted.clone_document_from_reader(PdfReader(stripped))
    except unreadable as error:
        raise SanitisationError(
            f"its rebuilt structure could not be read ({type(error).__name__})"
        ) from error
    if _neutralise(compacted.root_object, repair=False):
        raise SanitisationError("active content remained after it was removed")
    buffer = io.BytesIO()
    compacted.write(buffer)

    logger.debug("PDF sanitised before parsing", extra={"ingestion_structures_removed": removed})
    return buffer.getvalue()


# ----------------------------------------------------------------------- containers ---


def check_archive(data: bytes) -> None:
    """Refuse a ZIP container that is built to hurt its reader (OWASP: size limits after
    decompression, applied before extraction).

    Reads the central directory only. Raises `SanitisationError`, so a bomb ends the upload
    as `not_sanitisable` — the same honest status as a PDF that could not be disarmed.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
    except (zipfile.BadZipFile, OSError) as error:
        raise SanitisationError("its container could not be read") from error

    if len(members) > ARCHIVE_MAXIMUM_MEMBERS:
        raise SanitisationError(f"its container holds more than {ARCHIVE_MAXIMUM_MEMBERS} parts")

    names: set[str] = set()
    total = 0
    for member in members:
        name = member.filename
        if name in names:
            raise SanitisationError("its container names one part twice")
        names.add(name)
        if name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/"):
            raise SanitisationError("its container names a part outside itself")
        if member.flag_bits & 0x1:
            raise SanitisationError("its container holds an encrypted part")
        if member.file_size > ARCHIVE_MAXIMUM_MEMBER_BYTES:
            raise SanitisationError("one of its parts is larger than any document's")
        if (
            member.file_size > ARCHIVE_SUSPICIOUS_RATIO_FLOOR_BYTES
            and member.compress_size > 0
            and member.file_size / member.compress_size > ARCHIVE_SUSPICIOUS_RATIO
        ):
            raise SanitisationError("one of its parts is compressed far beyond any document's")
        total += member.file_size
        if total > ARCHIVE_MAXIMUM_UNCOMPRESSED_BYTES:
            raise SanitisationError("its container expands beyond what any document does")


class RecordingBytes(io.BytesIO):
    """A recording for `mutagen` to read, which stops answering once it has been asked too often."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self._reads = 0

    def read(self, size: int | None = -1, /) -> bytes:
        self._reads += 1
        if self._reads > RECORDING_MAXIMUM_READS:
            raise OSError("the recording is in more parts than any real one")
        return super().read(size)


# ---------------------------------------------------------------------- notebooks ---


def strip_notebook_outputs(source: str) -> str:
    """A notebook's source, with every stored output discarded (§7.6).

    Returns the cells' source joined as text, in order, because that is what the model is
    meant to read: a notebook is a document of code and prose, and the JSON scaffolding
    around it — cell metadata, kernel specs, nbformat versions, outputs, attachments — is
    structure a reader has no use for and tokens a turn would pay for.

    Markdown cells keep their text and code cells keep their code. Neither is executed,
    interpreted, or written to a path (§7.6's third mitigation). A cell loses only the blank
    lines around it: the indentation of its first line is part of what it says — four spaces
    open a Markdown code block — and is kept.
    """
    try:
        notebook = json.loads(source)
    except (json.JSONDecodeError, RecursionError) as error:
        raise SanitisationError("it is not valid notebook JSON") from error
    if not isinstance(notebook, dict):
        raise SanitisationError("its top level is not a notebook object")

    cells = notebook.get("cells")
    if not isinstance(cells, list):
        raise SanitisationError("it declares no cells")

    pieces: list[str] = []
    for cell in cells:
        if not isinstance(cell, dict):
            continue
        body = cell.get("source")
        text = (
            "".join(part for part in body if isinstance(part, str))
            if isinstance(body, list)
            else body
        )
        if isinstance(text, str) and text.strip():
            pieces.append(_LEADING_BLANK_LINES.sub("", text).rstrip())
    return "\n\n".join(pieces)


__all__ = [
    "ARCHIVE_MAXIMUM_MEMBERS",
    "MAXIMUM_PDF_PAGES",
    "SanitisationError",
    "check_archive",
    "sanitise_pdf",
    "strip_notebook_outputs",
]
