"""The contract between the scanning operation and this backend (§10.3.1, §4.3.2, plan §0.5).

**`licence_cleared_at` is copied and never inferred**, and that is what most of this module
asserts. §4.3.2's standing sourcing principle — Eulen will not use any textbook commercially
unless it has already been legally cleared — is enforced in the schema, and the manifest is the
one place a clearance date enters the system. A default in either direction would either make
the principle opt-out or make an absence look like a decision somebody took.

The malformed-line cases hold the other property: a manifest is written by an operation
working through hundreds of physical books, and one bad row must not stop the other hundreds
from being ingested.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import pytest

from eulen.knowledge.ingestion.manifest import REQUIRED_FIELDS, parse_entry, read

BOOK = uuid.UUID("11111111-1111-4111-8111-111111111111")
OTHER = uuid.UUID("22222222-2222-4222-8222-222222222222")


def _line(**overrides: object) -> str:
    record: dict[str, object] = {
        "document_id": str(BOOK),
        "storage_key": "src/uoj-bio-101.pdf",
        "title": "General Biology",
        "language": "ar",
    }
    record.update(overrides)
    return json.dumps(record)


# ------------------------------------------------------------------ the licence gate ---


def test_an_absent_clearance_is_null_rather_than_a_default() -> None:
    """§10.3.1: null until clearance is recorded. The document is still ingested and indexed;
    `ranking.eligible` is what keeps it away from a student."""
    assert parse_entry(json.loads(_line())).licence_cleared_at is None


def test_a_recorded_clearance_is_copied_exactly() -> None:
    entry = parse_entry(json.loads(_line(licence_cleared_at="2026-03-04T09:00:00+00:00")))

    assert entry.licence_cleared_at == datetime(2026, 3, 4, 9, 0, tzinfo=UTC)


def test_a_naive_clearance_date_is_read_as_utc() -> None:
    """§14.2's timezone discipline governs *scheduling*, where an inferred zone silently moves
    a student's deadline. A clearance date is a record of a past legal event, and the
    alternative to reading it is discarding it."""
    entry = parse_entry(json.loads(_line(licence_cleared_at="2026-03-04T09:00:00")))

    assert entry.licence_cleared_at == datetime(2026, 3, 4, 9, 0, tzinfo=UTC)


def test_an_empty_clearance_string_is_the_same_as_an_absent_one() -> None:
    assert parse_entry(json.loads(_line(licence_cleared_at=""))).licence_cleared_at is None


def test_a_clearance_that_is_not_a_timestamp_fails_the_row() -> None:
    """Refused rather than coerced: a clearance date nobody can read is not a clearance."""
    with pytest.raises(ValueError, match="ISO-8601"):
        parse_entry(json.loads(_line(licence_cleared_at=True)))


# ------------------------------------------------------------------ required fields ---


@pytest.mark.parametrize("field", REQUIRED_FIELDS)
def test_every_required_field_is_required(field: str) -> None:
    """Four, and each because nothing downstream can invent it.

    `title` most of all: §10.4 makes it non-null because a passage a student cannot attribute
    fails §6.2's promise.
    """
    record = json.loads(_line())
    del record[field]

    with pytest.raises(ValueError, match=field):
        parse_entry(record)


def test_the_silo_is_optional_and_empty_means_the_global_layer() -> None:
    """§10.5's nulls are the fallback covering everything, which is what makes §4.4.4's
    degradation a ranking property rather than a gap."""
    entry = parse_entry(json.loads(_line()))

    assert entry.university == ""
    assert entry.major == ""


def test_a_content_digest_is_lowercased_for_comparison() -> None:
    """It is compared against a computed digest, and a case difference would make every
    re-run re-ingest every document."""
    digest = "A" * 64
    assert parse_entry(json.loads(_line(content_sha256=digest))).content_sha256 == "a" * 64


# ---------------------------------------------------------------------- the file ---


def test_a_manifest_reads_every_well_formed_line_in_order() -> None:
    document = "\n".join([_line(), _line(document_id=str(OTHER), title="Organic Chemistry")])

    entries = read(document)

    assert [entry.title for entry in entries] == ["General Biology", "Organic Chemistry"]


def test_blank_lines_and_comments_are_skipped() -> None:
    document = "\n".join(["# the University of Jordan batch", "", _line(), "   "])

    assert len(read(document)) == 1


def test_one_malformed_line_does_not_stop_the_others() -> None:
    """A manifest is written by an operation working through hundreds of physical books.

    The same reasoning `external/materialise.py` records for one bad provider record vetoing a
    rung, applied to a run over a whole corpus.
    """
    document = "\n".join(
        [_line(), "{not json", json.dumps({"title": "no id"}), _line(document_id=str(OTHER))]
    )

    assert len(read(document)) == 2


def test_a_repeated_document_takes_the_later_lines_values_and_keeps_its_place() -> None:
    """A manifest is appended to as clearance lands, so the later line is the operation's more
    recent statement — while the ingestion order should stay stable across runs."""
    document = "\n".join(
        [
            _line(),
            _line(document_id=str(OTHER), title="Organic Chemistry"),
            _line(licence_cleared_at="2026-05-01T00:00:00+00:00"),
        ]
    )

    entries = read(document)

    assert [entry.document_id for entry in entries] == [BOOK, OTHER]
    assert entries[0].licence_cleared_at is not None


def test_an_empty_manifest_reads_as_nothing() -> None:
    """Plan §0.5: the phase completes with an empty corpus, and this is where that begins."""
    assert read("") == ()
