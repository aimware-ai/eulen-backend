"""`retention`'s share of §25.4's account export (D6(a), `EULEN_MODULAR_MONOLITH.md` §4.3 B9).

`analytics.account_export` assembles one account's complete record, and `analytics` sits beside
`retention` in the layer contract, so it may not read `retention`'s tables. This is what
`retention` hands it instead, in the `AccountRows` shape the export declares: the tables it
owns that name an account, with the query that scopes each to the subject. What was published or
sent (`announcements`, `account_notices`) is platform content, not the account's record, and the
export says so
(`account_export.OUT_OF_SCOPE`).
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Select, select

from eulen.retention.models import AccountNoticeDelivery, AnnouncementDismissal


class RetentionAccountRows:
    """`analytics.account_export.AccountRows`, as `retention` fills it."""

    def tables(self, subject_user_id: uuid.UUID) -> dict[str, Select[Any]]:
        return {
            # Which announcements the account closed, and when (D28).
            # Which notices of a change it was emailed, and when (§17.6).
            "account_notice_deliveries": select(AccountNoticeDelivery)
            .where(AccountNoticeDelivery.user_id == subject_user_id)
            .order_by(AccountNoticeDelivery.attempted_at, AccountNoticeDelivery.notice_id),
            "announcement_dismissals": select(AnnouncementDismissal)
            .where(AnnouncementDismissal.user_id == subject_user_id)
            .order_by(AnnouncementDismissal.created_at, AnnouncementDismissal.announcement_id),
        }

    def storage_keys(self, subject_user_id: uuid.UUID) -> dict[str, Select[Any]]:
        """`retention` stores no object an account's record references."""
        return {}


__all__ = ["RetentionAccountRows"]
