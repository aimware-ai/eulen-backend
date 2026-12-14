"""The student's own views show a history value this release does not know, rather than failing
(the founders' decision of 2026-12-14).

`test_enum_rollback` reads genuinely unknown values out of Postgres through the ORM, an operator's
views and the export. What this adds is every response a *student* is shown that carries a
tolerant column: each answers as the operator's views do — `unknown` where the value would be,
the stored label beside it in an `unknown_…` field, and the known values exactly as before.
These are display only: nothing here decides anything from the value, so naming it is all that
is right to do with one this release cannot interpret.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from eulen.agent.models import ReportResolution, StudyGroupReport
from eulen.agent.router import _report_response
from eulen.agent.study_groups import ReportListing
from eulen.data.base import UnknownEnumValue
from eulen.workspace.cards_router import _attempt_response, _attempt_summary
from eulen.workspace.models import (
    CardAttemptScope,
    CardSetAttempt,
    DocumentRevision,
    RevisionOrigin,
)
from eulen.workspace.writer import RevisionEntry
from eulen.workspace.writer_router import _revision_response

LATER = UnknownEnumValue("from_a_later_release")
NOW = datetime.now(UTC)


def _attempt(scope: CardAttemptScope | UnknownEnumValue) -> CardSetAttempt:
    return CardSetAttempt(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        card_set_id=uuid.uuid4(),
        score=1,
        total=2,
        scope=scope,
        created_at=NOW,
    )


def test_an_attempt_of_a_scope_this_release_does_not_know_is_shown_as_unknown() -> None:
    known = _attempt(CardAttemptScope.SET)
    later = _attempt(LATER)

    for response in (_attempt_response(known, ()), _attempt_summary(known)):
        assert (response.scope, response.unknown_scope) == (CardAttemptScope.SET, None)
    for response in (_attempt_response(later, ()), _attempt_summary(later)):
        assert (response.scope, response.unknown_scope) == ("unknown", LATER.value)
        assert (response.score, response.total) == (1, 2)


def _revision(origin: RevisionOrigin | UnknownEnumValue) -> RevisionEntry:
    return RevisionEntry(
        revision=DocumentRevision(
            id=uuid.uuid4(), document_id=uuid.uuid4(), origin=origin, sequence=3, created_at=NOW
        ),
        instruction=None,
    )


def test_a_revision_of_an_origin_this_release_does_not_know_is_shown_as_unknown() -> None:
    known = _revision_response(_revision(RevisionOrigin.USER))
    later = _revision_response(_revision(LATER))

    assert (known.origin, known.unknown_origin) == (RevisionOrigin.USER, None)
    assert (later.origin, later.unknown_origin) == ("unknown", LATER.value)
    assert later.sequence == 3


def _report(resolution: ReportResolution | UnknownEnumValue | None) -> ReportListing:
    return ReportListing(
        report=StudyGroupReport(
            id=uuid.uuid4(),
            group_id=uuid.uuid4(),
            message_id=uuid.uuid4(),
            reporter_user_id=uuid.uuid4(),
            reported_user_id=uuid.uuid4(),
            note=None,
            resolution=resolution,
            resolved_at=None if resolution is None else NOW,
            created_at=NOW,
        ),
        thread_id=uuid.uuid4(),
        message_text=None,
        thread_title=None,
    )


def test_a_report_resolved_in_a_way_this_release_does_not_know_is_shown_as_unknown() -> None:
    open_report = _report_response(_report(None))
    dismissed = _report_response(_report(ReportResolution.DISMISSED))
    later = _report_response(_report(LATER))

    assert (open_report.resolution, open_report.unknown_resolution) == (None, None)
    assert (dismissed.resolution, dismissed.unknown_resolution) == (
        ReportResolution.DISMISSED,
        None,
    )
    assert (later.resolution, later.unknown_resolution) == ("unknown", LATER.value)
    assert later.resolved_at == NOW
