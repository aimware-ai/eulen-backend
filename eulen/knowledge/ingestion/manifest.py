"""The one contract between the scanning operation and this backend (§10.3.1, plan §0.5).

**The book-library scanning operation is produced outside engineering** — physical textbook
acquisition from Jordanian universities, in-house manual scanning university by university,
and the legal clearance that gates it — and it is explicitly *not* on the critical path:
§10.1.1's source-priority hierarchy makes an absent or incomplete book library ordinary
fallback rather than failure. What this backend owes it is a pipeline that ingests whatever
it has produced, incrementally and re-runnably, and **completes with an empty corpus**.

**One JSON object per line, in object storage.** JSON Lines rather than one document because
a manifest is appended to as universities are scanned, and a reader that had to parse a whole
array to see the first entry would make an incremental run wait on a complete file. The same
shape §10.13's gold set uses, for the same reason.

**`licence_cleared_at` is copied, never inferred** (§10.3.1, §4.3.2). Eulen will not use any
textbook commercially unless it has already been legally cleared, and that record lives
outside this backend. The manifest carries whatever the legal process reported — a timestamp
or nothing — and this module refuses to supply a default in either direction. A default of
"cleared" would make §4.3.2's standing principle opt-out; a default of "uncleared" would look
like a decision somebody took. **An uncleared document is still ingested and indexed**: it is
evaluable internally and `ranking.eligible` filters it out of every student-facing query
unconditionally, which is the whole design of the gate.

**A malformed line is skipped, not fatal.** A manifest is written by an operation working
through hundreds of physical books, and one bad row must not stop the other hundreds from
being ingested — the same reasoning `external/materialise.py` records for one bad provider
record vetoing a rung. Every skip is logged with its line number so the row can be fixed
rather than silently lost.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

logger = logging.getLogger(__name__)

REQUIRED_FIELDS: Final = ("document_id", "storage_key", "title", "language")
"""What a manifest entry cannot omit.

Four, and each because nothing downstream can invent it. `document_id` is what makes a re-run
an update rather than a duplicate; `storage_key` is where the bytes are; `title` is what a
citation names, and §10.4 requires it non-null because a passage a student cannot attribute
fails §6.2's promise; `language` selects the text-search configuration, the OCR recognition
model and §10.3.3's script check, and guessing it would put a whole book in the wrong index
arm.
"""


@dataclass(frozen=True, slots=True)
class ManifestEntry:
    """One scanned document, as the operation described it."""

    document_id: uuid.UUID
    storage_key: str
    title: str
    language: str
    university: str = ""
    major: str = ""
    """The silo this book belongs to, by name (§10.5).

    Names rather than ids, because the scanning operation works from a university and a
    course and has no access to `universities.id`. `batch.py` resolves them through the same
    `accounts/reference.py` matcher onboarding uses, so a book and a student arriving at the
    same university by two routes land in the same silo (§5.4).

    Empty means the global layer, which §10.5 makes the fallback covering everything rather
    than a gap.
    """

    licence_cleared_at: datetime | None = None
    """When this material was cleared for commercial use, or `None` (§10.3.1, §4.3.2).

    Copied from the manifest and never defaulted. See this module's docstring.
    """

    content_sha256: str = ""
    """The digest of the scanned file, where the operation recorded one.

    What makes a re-run incremental **without reading the file**: a document whose stored
    digest matches is skipped before anything is downloaded.

    Absent, the run downloads the object and computes the digest itself, then skips on that.
    Nothing is trusted either way — the digest is derived from the bytes, never taken from the
    manifest — so the field is a saved object read rather than the difference between skipping
    and re-ingesting. That distinction became worth drawing when §10.3.4's gate adopted an
    engine that bills per page: re-ingesting an unchanged textbook used to waste CPU and now
    costs its whole OCR bill again.
    """


def _timestamp(value: Any) -> datetime | None:
    """An ISO-8601 instant, or `None`.

    A naive value is read as UTC rather than refused: §14.2's timezone discipline governs
    *scheduling*, where an inferred zone silently moves a student's deadline, and a clearance
    date is a record of a past legal event where the alternative to reading it is discarding
    it.
    """
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"{value!r} is not an ISO-8601 timestamp")
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def parse_entry(record: dict[str, Any]) -> ManifestEntry:
    """One manifest object as a typed entry. Raises for anything it cannot honour."""
    missing = [field for field in REQUIRED_FIELDS if not record.get(field)]
    if missing:
        raise ValueError(f"missing {', '.join(missing)}")
    return ManifestEntry(
        document_id=uuid.UUID(str(record["document_id"])),
        storage_key=str(record["storage_key"]),
        title=str(record["title"]).strip(),
        language=str(record["language"]).strip(),
        university=str(record.get("university") or "").strip(),
        major=str(record.get("major") or "").strip(),
        licence_cleared_at=_timestamp(record.get("licence_cleared_at")),
        content_sha256=str(record.get("content_sha256") or "").strip().casefold(),
    )


def read(document: str) -> tuple[ManifestEntry, ...]:
    """Every well-formed entry in a JSON Lines manifest, in file order.

    Skips blank lines, comment lines beginning `#`, and any row it cannot honour — logging
    each skip with its line number. A `document_id` that appears twice keeps its original
    position and takes the **later** line's values, because a manifest is appended to as
    clearance lands and the later line is the operation's more recent statement about the same
    book — while the ingestion order should stay stable across runs.

    Materialised rather than streamed: superseding needs to see the whole file, and a manifest
    is one line per physical textbook rather than one per page.
    """
    entries: dict[uuid.UUID, ManifestEntry] = {}
    lines: dict[uuid.UUID, int] = {}
    for number, line in enumerate(document.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            record = json.loads(stripped)
            if not isinstance(record, dict):
                raise ValueError("the line is not a JSON object")
            entry = parse_entry(record)
        except (json.JSONDecodeError, ValueError) as error:
            logger.warning(
                "A manifest line was skipped",
                extra={"manifest_line": number, "manifest_reason": str(error)},
            )
            continue
        if entry.document_id in entries:
            logger.info(
                "A manifest entry supersedes an earlier one",
                extra={"manifest_line": number, "manifest_superseded": lines[entry.document_id]},
            )
        entries[entry.document_id] = entry
        lines[entry.document_id] = number
    return tuple(entries.values())


__all__ = ["REQUIRED_FIELDS", "ManifestEntry", "parse_entry", "read"]
