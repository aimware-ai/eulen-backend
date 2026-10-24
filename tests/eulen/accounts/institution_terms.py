"""The contract terms every institution the suite provisions is given (§32.101).

Provisioning states a term end, the operator acting and their evidence, because a seat's
paid-through date is what ends it and the institution's history has to say who opened it.
One place for the values, so a test that is about something else does not have to invent
them — and a test that is about the term passes its own.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

OPERATOR = "operator@aimware.test"
EVIDENCE = "Signed order form ORD-0001"


def contract(*, days: float = 365, at: datetime | None = None) -> dict[str, Any]:
    """`provision`'s term arguments: paid through `days` from `at` (now by default)."""
    now = at or datetime.now(UTC)
    return {
        "paid_through": now + timedelta(days=days),
        "actor": OPERATOR,
        "evidence": EVIDENCE,
        "at": now,
    }


def signed_contract(*, days: float = 365) -> dict[str, str]:
    """The same terms as the administrative surface's request body spells them."""
    return {
        "paid_through": (datetime.now(UTC) + timedelta(days=days)).isoformat(),
        "operator": OPERATOR,
        "evidence": EVIDENCE,
    }
