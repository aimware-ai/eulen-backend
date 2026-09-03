"""Upload hardening: what is removed from a file before any parser sees it (§7.6, §21.6).

**Untrusted bytes are sanitised structurally, not scanned for badness.** The distinction is
the whole design: a scanner asks "does this look malicious", which is a question with an
arms race attached; this asks "which structures can cause something to *happen*", and
removes them whether or not anything malicious is present. A PDF with no `/OpenAction` has
no automatic action to take, regardless of what a signature database thinks of it.

**Three types carry a mitigation, and each closes a different thing** (§7.6):

1. **PDF** — `/OpenAction`, `/AA` (additional actions), embedded files and JavaScript are
   stripped, and encryption is removed where the student supplied the password. These are
   the structures that make a PDF a program rather than a page. Eulen's own parsers do not
   execute any of them, so the removal is not protecting this pipeline: it is protecting the
   student, whose copy of the file is what a `page/` render and a presigned read hand back,
   and any downstream consumer that is less careful.
2. **`.ipynb`** — parsed as JSON with `outputs` and `execution_count` discarded. A notebook
   is JSON carrying both source *and* stored outputs, and an output can be a base64 image
   blob or arbitrary HTML. Reading one as raw text would put megabytes of base64 and an
   attacker-authored `<script>` into the model's context as though a student had written
   them.
3. **Code files** — read as text and never executed, interpreted, or written to a path.
   There is no transformation to perform, which is exactly why it is stated: the mitigation
   for the one accepted type whose content is executable *elsewhere* is a property of what
   this code does not do, and a property nobody wrote down is a property somebody removes.

**Sanitisation never silently drops content.** Every function here returns the same document
with structures removed, never a summary or a subset of the pages. A sanitiser that dropped
a page it disliked would be `flag rather than delete` violated at the one stage where the
original is still available to compare against.

**A file that cannot be sanitised is not parsed.** `SanitisationError` ends the ingestion as
an honest `failed` status rather than falling through to the parser with the original bytes
— which would make the mitigation conditional on the file cooperating.
"""

from __future__ import annotations

import io
import json
import logging
from typing import Any, Final

logger = logging.getLogger(__name__)

_ROOT_ACTION_KEYS: Final = ("/OpenAction", "/AA")
"""Document-level automatic actions.

`/OpenAction` runs on open and `/AA` is the additional-actions dictionary that runs on
close, print, and page navigation. Both are the document telling a viewer to *do* something,
which is the category this stage removes.
"""

_NAME_TREE_KEYS: Final = ("/JavaScript", "/EmbeddedFiles")
"""The two name trees under `/Names` that carry code and files.

`/JavaScript` holds document-level scripts; `/EmbeddedFiles` holds arbitrary attached
payloads, which is how a PDF becomes a delivery envelope for something that is not a PDF.
"""

_PAGE_ACTION_KEYS: Final = ("/AA",)
_ANNOTATION_ACTION_KEYS: Final = ("/A", "/AA")
"""Per-annotation actions — the link that runs a script when clicked, and the widget that
runs one on focus. Removed from the annotation rather than the annotation from the page, so
a link's rectangle and text survive and only its behaviour is gone."""

NOTEBOOK_STRIPPED_KEYS: Final = ("outputs", "execution_count")
"""What is discarded from every notebook cell (§7.6).

`outputs` is the payload; `execution_count` goes with it because an output-stripped cell
that still claims to have run 47 times describes a state that no longer exists in the file.
"""


class SanitisationError(Exception):
    """A file could not be sanitised, so it is not parsed.

    Raised rather than falling back to the original bytes. A mitigation that is skipped when
    it is inconvenient is a mitigation that an attacker only has to make inconvenient.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"The upload could not be sanitised: {reason}")


def _strip_keys(dictionary: Any, keys: tuple[str, ...]) -> int:
    removed = 0
    for key in keys:
        if key in dictionary:
            del dictionary[key]
            removed += 1
    return removed


def sanitise_pdf(data: bytes, *, password: str | None = None) -> bytes:
    """Return `data` with its active content removed (§7.6).

    **Rebuilt through a writer rather than edited in place**, and that is what makes the
    removal real: an incremental update appends a new revision and leaves the previous one
    in the file, so a stripped `/OpenAction` would still be sitting in the bytes for anything
    that read an earlier cross-reference table. Cloning into a fresh writer emits one
    revision containing only what survived.

    `password` is the student's own, supplied because they own the document; §7.6 permits
    removing encryption "where the user supplied a password" and nothing here attempts to
    open a file without one. An encrypted PDF with no password is a `SanitisationError`, not
    a brute-force attempt.
    """
    from pypdf import PdfReader, PdfWriter
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            if password is None:
                raise SanitisationError("it is encrypted and no password was supplied")
            if not reader.decrypt(password):
                raise SanitisationError("the supplied password did not open it")

        writer = PdfWriter()
        writer.clone_document_from_reader(reader)
    except SanitisationError:
        raise
    except (PdfReadError, ValueError, OSError, KeyError) as error:
        raise SanitisationError(f"its structure could not be read ({type(error).__name__})") from (
            error
        )

    removed = _strip_keys(writer.root_object, _ROOT_ACTION_KEYS)

    names = writer.root_object.get("/Names")
    if names is not None and hasattr(names, "get_object"):
        removed += _strip_keys(names.get_object(), _NAME_TREE_KEYS)

    # `/AcroForm` can carry document-level JavaScript in its `/XFA` payload and in the
    # calculation order of its fields. The form itself is not content Eulen extracts, so it
    # is the whole dictionary that goes rather than a traversal of it.
    removed += _strip_keys(writer.root_object, ("/AcroForm",))

    for page in writer.pages:
        removed += _strip_keys(page, _PAGE_ACTION_KEYS)
        annotations = page.get("/Annots")
        if annotations is None:
            continue
        for annotation in annotations:
            resolved = annotation.get_object()
            if hasattr(resolved, "__delitem__"):
                removed += _strip_keys(resolved, _ANNOTATION_ACTION_KEYS)

    stripped = io.BytesIO()
    writer.write(stripped)

    # **A second pass, and it is not belt-and-braces.** Removing a reference does not remove
    # the object it pointed at: after the loop above, the JavaScript action and the embedded
    # file are unreachable from the catalog but still physically in the file, and a reader
    # that walks the object table rather than the document tree would find them. Cloning
    # again follows references from the root, so what the first pass orphaned the second pass
    # does not copy — which is the difference between "a viewer will not run it" and "it is
    # not there".
    stripped.seek(0)
    compacted = PdfWriter()
    compacted.clone_document_from_reader(PdfReader(stripped))
    buffer = io.BytesIO()
    compacted.write(buffer)

    logger.debug("PDF sanitised before parsing", extra={"ingestion_structures_removed": removed})
    return buffer.getvalue()


def strip_notebook_outputs(source: str) -> str:
    """A notebook's source, with every stored output discarded (§7.6).

    Returns the cells' source joined as text, in order, because that is what the model is
    meant to read: a notebook is a document of code and prose, and the JSON scaffolding
    around it — cell metadata, kernel specs, nbformat versions — is structure a reader has no
    use for and tokens a turn would pay for.

    Markdown cells keep their text and code cells keep their code. Neither is executed,
    interpreted, or written to a path (§7.6's third mitigation).
    """
    try:
        notebook = json.loads(source)
    except json.JSONDecodeError as error:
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
        for key in NOTEBOOK_STRIPPED_KEYS:
            cell.pop(key, None)
        body = cell.get("source")
        text = "".join(body) if isinstance(body, list) else body
        if isinstance(text, str) and text.strip():
            pieces.append(text.strip())
    return "\n\n".join(pieces)


__all__ = [
    "NOTEBOOK_STRIPPED_KEYS",
    "SanitisationError",
    "sanitise_pdf",
    "strip_notebook_outputs",
]
