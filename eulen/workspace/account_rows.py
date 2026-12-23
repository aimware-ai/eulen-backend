"""`workspace`'s share of §25.4's account export (D6(a), `EULEN_MODULAR_MONOLITH.md` §4.3 B5).

`analytics.account_export` assembles one account's complete record, and `analytics` sits beside
`workspace` in the layer contract, so it may not read `workspace`'s tables. This is what
`workspace` hands it instead: every table it owns that names an account, each with the one query
that scopes it to the subject, and the storage keys of the files those rows point at — in the
`AccountRows` shape the export declares, which this class satisfies structurally and the worker
hands to the export. The queries are the export's own, moved here verbatim; where each lands in
the archive, and how its rows are serialised and redacted, stays the export's.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Select, select

from eulen.workspace.models import (
    Card,
    CardAttempt,
    CardSchedule,
    CardSet,
    CardSetAttempt,
    Document,
    DocumentCitation,
    DocumentEditRequest,
    DocumentFeedback,
    DocumentRevision,
    Export,
    LibraryItem,
    PageRead,
    ReadingPosition,
    ReferenceFileImport,
    ReferenceImportRecord,
    ReferenceManagerConnection,
)


class WorkspaceAccountRows:
    """`analytics.account_export.AccountRows`, as `workspace` fills it."""

    def tables(self, subject_user_id: uuid.UUID) -> dict[str, Select[Any]]:
        subject_documents = (
            select(Document.id).where(Document.user_id == subject_user_id).scalar_subquery()
        )
        subject_sets = (
            select(CardSet.id).where(CardSet.user_id == subject_user_id).scalar_subquery()
        )
        subject_attempts = (
            select(CardSetAttempt.id)
            .where(CardSetAttempt.user_id == subject_user_id)
            .scalar_subquery()
        )
        return {
            "library_items": select(LibraryItem).where(LibraryItem.user_id == subject_user_id),
            # The page the account was last on in each of its own files, and when (§16.1).
            "reading_positions": select(ReadingPosition).where(
                ReadingPosition.user_id == subject_user_id
            ),
            # Every page of them it has read, and when it last did (§32.142).
            "page_reads": select(PageRead).where(PageRead.user_id == subject_user_id),
            "reference_import_records": select(ReferenceImportRecord).where(
                ReferenceImportRecord.user_id == subject_user_id
            ),
            # The connection itself, not its secret: `access_token`, `access_token_secret` and
            # `refresh_token` are redacted by §21.1's predicate, which catches every one of them
            # by name. What survives is which vendor the account connected and when it last
            # refreshed.
            "reference_manager_connections": select(ReferenceManagerConnection).where(
                ReferenceManagerConnection.user_id == subject_user_id
            ),
            # Each EndNote file it imported, and how the import ended.
            "reference_file_imports": select(ReferenceFileImport).where(
                ReferenceFileImport.user_id == subject_user_id
            ),
            "documents": select(Document).where(Document.user_id == subject_user_id),
            "document_revisions": select(DocumentRevision).where(
                DocumentRevision.document_id.in_(subject_documents)
            ),
            "document_citations": select(DocumentCitation).where(
                DocumentCitation.document_id.in_(subject_documents)
            ),
            # What the assistant was asked to change, in the student's own words, and which
            # revision answered it (§16.2) — the request, where `document_revisions.origin` is
            # only the fact that the assistant wrote something.
            "document_edit_requests": select(DocumentEditRequest).where(
                DocumentEditRequest.user_id == subject_user_id
            ),
            "document_feedback": select(DocumentFeedback).where(
                DocumentFeedback.user_id == subject_user_id
            ),
            "card_sets": select(CardSet).where(CardSet.user_id == subject_user_id),
            "cards": select(Card).where(Card.card_set_id.in_(subject_sets)),
            # §16.3's review surface: what the account scored, and what it answered on each card.
            "card_set_attempts": select(CardSetAttempt).where(
                CardSetAttempt.user_id == subject_user_id
            ),
            "card_attempts": select(CardAttempt).where(
                CardAttempt.attempt_id.in_(subject_attempts)
            ),
            # When each card is next due, and the memory state that decided it.
            "card_schedules": select(CardSchedule).where(CardSchedule.user_id == subject_user_id),
            "exports": select(Export).where(Export.user_id == subject_user_id),
        }

    def storage_keys(self, subject_user_id: uuid.UUID) -> dict[str, Select[Any]]:
        """The keys of the account's Library uploads — its own files — and of its generated
        exports, which are regenerable artifacts that may already have expired."""
        return {
            "library_uploads": select(LibraryItem.storage_key).where(
                LibraryItem.user_id == subject_user_id, LibraryItem.storage_key.is_not(None)
            ),
            "exports": select(Export.storage_key).where(Export.user_id == subject_user_id),
        }


__all__ = ["WorkspaceAccountRows"]
