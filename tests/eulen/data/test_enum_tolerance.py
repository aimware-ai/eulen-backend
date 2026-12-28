"""Every native enum column decides what a rollback does to it (the founders' decision of
2026-12-14).

**Why a column must choose.** Postgres cannot drop a value from an enum type, so a value a later
release adds outlives a rollback of its code. A column read through `native_enum` then raises
`LookupError` on every row holding it, and a column read through `read_tolerant_enum` hands the
row back with an `UnknownEnumValue` in its place. Neither is right everywhere:

- **A history, audit or display column is tolerant.** Nothing branches on its value, so an
  unknown one is shown as stored (or carried into the account's export) instead of taking the
  whole history down with it.
- **A column a business rule branches on stays strict.** Read as an `UnknownEnumValue`, an
  unknown status would make every `is` / `in` test on it quietly false — mypy cannot force those
  to face the new case — and a rule could take the wrong branch: grant entitlement, charge, skip a
  refund. Failing the read is the safe outcome there, so those columns are listed below, each with
  its reason, and fail closed during a rollback.

So this module reads `Base.metadata` — the schema as it is, not the declarations that were meant
to produce it — and requires every native enum column to be one or the other. A new column that
is neither fails here, which is the point: its author has to decide, not inherit a default.
"""

from __future__ import annotations

from typing import Final

import pytest
from sqlalchemy import Column, Enum

from eulen.data.base import Base, ReadTolerantEnum

FAILS_CLOSED: Final = "fails closed on rollback rather than taking a wrong branch"
"""The reason every strict column below shares: a business rule branches on its value."""

STRICT: Final[dict[tuple[str, str], str]] = {
    ("account_exports", "status"): FAILS_CLOSED,
    ("answer_feedback", "rating"): (
        f"{FAILS_CLOSED}: only `not_helpful` may carry reasons (`AnswerFeedbackRequest`, "
        "`ck_answer_feedback_reasons_only_when_not_helpful`), and the reader's own rating is "
        "returned as an `AnswerRating`"
    ),
    ("attachments", "ingest_status"): FAILS_CLOSED,
    ("balance_movements", "kind"): FAILS_CLOSED,
    ("balance_movements", "pool"): FAILS_CLOSED,
    ("balance_movements", "state"): FAILS_CLOSED,
    ("card_schedules", "state"): FAILS_CLOSED,
    ("card_sets", "created_by"): FAILS_CLOSED,
    ("card_sets", "kind"): FAILS_CLOSED,
    ("card_sets", "source_kind"): FAILS_CLOSED,
    ("cards", "kind"): FAILS_CLOSED,
    ("consents", "language"): FAILS_CLOSED,
    ("corpus_documents", "kind"): FAILS_CLOSED,
    ("corpus_page_embeddings", "role"): FAILS_CLOSED,
    ("council_sessions", "status"): FAILS_CLOSED,
    ("council_takes", "stage"): FAILS_CLOSED,
    ("credit_buckets", "window"): FAILS_CLOSED,
    ("credit_ledger", "action"): FAILS_CLOSED,
    ("credit_ledger", "pool"): FAILS_CLOSED,
    ("credit_ledger", "status"): FAILS_CLOSED,
    ("deep_research_runs", "status"): FAILS_CLOSED,
    ("deep_research_runs", "stop_reason"): FAILS_CLOSED,
    ("document_edit_requests", "status"): FAILS_CLOSED,
    ("document_revisions", "origin"): (
        f"{FAILS_CLOSED}: the history attaches a request's instruction only to an assistant "
        "revision (`writer._instructions`)"
    ),
    ("documents", "kind"): FAILS_CLOSED,
    ("exports", "format"): FAILS_CLOSED,
    ("exports", "status"): FAILS_CLOSED,
    ("exports", "subject_kind"): FAILS_CLOSED,
    ("generations", "status"): FAILS_CLOSED,
    ("institution_seats", "status"): FAILS_CLOSED,
    ("institutions", "billing_interval"): FAILS_CLOSED,
    ("institutions", "status"): FAILS_CLOSED,
    ("institutions", "tier"): FAILS_CLOSED,
    ("library_items", "ingest_status"): FAILS_CLOSED,
    ("library_items", "kind"): FAILS_CLOSED,
    ("messages", "role"): FAILS_CLOSED,
    ("notification_preferences", "category"): FAILS_CLOSED,
    ("notification_preferences", "channel"): FAILS_CLOSED,
    ("notifications", "category"): (
        f"{FAILS_CLOSED}: delivery reads it to decide whether the student has the category on, "
        "which unsubscribe link to sign and which email to write (`Notifier.deliver`)"
    ),
    ("plan_grants", "tier"): (
        f"{FAILS_CLOSED}: a repeated grant changes nothing only where the open one is of the same "
        "plan (`grants.grant`)"
    ),
    ("profile_pictures", "source"): (
        f"{FAILS_CLOSED}: it decides which of an account's pictures is shown "
        "(`pictures._preferred`)"
    ),
    ("recaps", "language"): FAILS_CLOSED,
    ("reference_file_imports", "status"): FAILS_CLOSED,
    ("reference_import_records", "vendor"): FAILS_CLOSED,
    ("reference_manager_connections", "vendor"): FAILS_CLOSED,
    ("scheduled_tasks", "kind"): FAILS_CLOSED,
    ("scheduled_tasks", "schedule_kind"): FAILS_CLOSED,
    ("scheduled_tasks", "status"): FAILS_CLOSED,
    ("seat_fallback_charges", "state"): FAILS_CLOSED,
    ("seat_fallback_consents", "language"): FAILS_CLOSED,
    ("seat_fallback_consents", "tier"): FAILS_CLOSED,
    ("study_group_invites", "role"): FAILS_CLOSED,
    ("study_group_members", "role"): FAILS_CLOSED,
    ("subscriptions", "billing_interval"): FAILS_CLOSED,
    ("subscriptions", "status"): FAILS_CLOSED,
    ("subscriptions", "tier"): FAILS_CLOSED,
    ("task_runs", "status"): FAILS_CLOSED,
    ("turn_requests", "kind"): FAILS_CLOSED,
    ("turn_requests", "mode"): FAILS_CLOSED,
    ("turn_requests", "status"): FAILS_CLOSED,
    ("user_memories", "category"): FAILS_CLOSED,
    ("user_memories", "status"): FAILS_CLOSED,
    ("users", "preferred_language"): FAILS_CLOSED,
    ("users", "presence_mode"): FAILS_CLOSED,
    ("users", "role"): FAILS_CLOSED,
    ("web_search_quota", "window"): FAILS_CLOSED,
}
"""The native enum columns that stay strict on read, each with why. Everything else that is a
native enum is read through `read_tolerant_enum`."""


def _enum_columns() -> list[Column[object]]:
    """Every native enum column in the mapped schema, tolerant or not."""
    found = [
        column
        for table in Base.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, ReadTolerantEnum)
        or (isinstance(column.type, Enum) and column.type.native_enum)
    ]
    return sorted(found, key=lambda column: (column.table.name, column.name))


def _key(column: Column[object]) -> tuple[str, str]:
    return (column.table.name, column.name)


def test_the_schema_has_enum_columns_of_both_kinds() -> None:
    """A guard on the parametrised test below, which would pass vacuously over no columns — or
    over a schema whose every column had quietly become one kind."""
    columns = _enum_columns()
    assert any(isinstance(column.type, ReadTolerantEnum) for column in columns)
    assert any(not isinstance(column.type, ReadTolerantEnum) for column in columns)


@pytest.mark.parametrize("column", _enum_columns(), ids=lambda column: ".".join(_key(column)))
def test_every_native_enum_column_is_tolerant_or_strict_for_a_stated_reason(
    column: Column[object],
) -> None:
    """Tolerant, or on `STRICT` with its reason — and never both, so the list cannot claim a
    column fails closed that in fact reads an unknown value."""
    tolerant = isinstance(column.type, ReadTolerantEnum)
    listed = _key(column) in STRICT
    assert tolerant != listed, (
        f"{column.table.name}.{column.name} is read-tolerant and also listed as strict"
        if tolerant
        else f"{column.table.name}.{column.name} is a strict native enum with no reason: read it "
        "through `read_tolerant_enum`, or add it to `STRICT` with why it must fail closed"
    )


def test_every_strict_entry_names_a_column_that_exists() -> None:
    """A stale entry — a column renamed or dropped — would read as a decision nobody made."""
    present = {_key(column) for column in _enum_columns()}
    assert set(STRICT) <= present, sorted(set(STRICT) - present)
    assert all(reason.startswith(FAILS_CLOSED) for reason in STRICT.values())
