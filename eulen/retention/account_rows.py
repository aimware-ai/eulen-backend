"""`retention`'s share of §25.4's account export (D6(a), `EULEN_MODULAR_MONOLITH.md` §4.3 B9).

`analytics.account_export` assembles one account's complete record, and `analytics` sits beside
`retention` in the layer contract, so it may not read `retention`'s tables. This is what
`retention` hands it instead, in the `AccountRows` shape the export declares: the two tables it
owns that name an account, each with the query that scopes it to the subject. The notices themselves
(`announcements`) are platform content, not the account's record, and the export says so
(`account_export.OUT_OF_SCOPE`).
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Select, select

from eulen.retention.models import AnnouncementDismissal, CourseExam


class RetentionAccountRows:
    """`analytics.account_export.AccountRows`, as `retention` fills it."""

    def tables(self, subject_user_id: uuid.UUID) -> dict[str, Select[Any]]:
        return {
            # Which announcements the account closed, and when (D28).
            "announcement_dismissals": select(AnnouncementDismissal)
            .where(AnnouncementDismissal.user_id == subject_user_id)
            .order_by(AnnouncementDismissal.created_at, AnnouncementDismissal.announcement_id),
            # The exam dates the account recorded for its courses (§32.130).
            "course_exams": select(CourseExam)
            .where(CourseExam.user_id == subject_user_id)
            .order_by(CourseExam.exam_on, CourseExam.id),
        }

    def storage_keys(self, subject_user_id: uuid.UUID) -> dict[str, Select[Any]]:
        """`retention` stores no object an account's record references."""
        return {}


__all__ = ["RetentionAccountRows"]
