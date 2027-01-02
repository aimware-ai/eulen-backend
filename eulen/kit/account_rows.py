"""The Eulen Kit's share of §25.4's account export (D6(a), `EULEN_MODULAR_MONOLITH.md` §4.3 B9).

`analytics.account_export` assembles one account's complete record and sits beneath `kit` in the
layer contract, so `kit` hands it what it owns, in the `AccountRows` shape the export declares. The
keys themselves are `accounts`' rows, and what was asked and answered is in the threads, which the
export reads as it reads every other.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Select, select

from eulen.kit.models import KitRequest


class KitAccountRows:
    """`analytics.account_export.AccountRows`, as `kit` fills it."""

    def tables(self, subject_user_id: uuid.UUID) -> dict[str, Select[Any]]:
        return {
            "kit_requests": select(KitRequest)
            .where(KitRequest.user_id == subject_user_id)
            .order_by(KitRequest.created_at),
        }

    def storage_keys(self, subject_user_id: uuid.UUID) -> dict[str, Select[Any]]:
        """`kit` stores no object an account's record references."""
        return {}


__all__ = ["KitAccountRows"]
