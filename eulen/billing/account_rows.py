"""`billing`'s share of §25.4's account export (D6(a), `EULEN_MODULAR_MONOLITH.md` §4.3 B9).

`analytics.account_export` assembles one account's complete record, and `analytics` sits beside
`billing` in the layer contract, so it may not read `billing`'s tables. This is what `billing`
hands it instead: every table it owns that names an account, each with the one query that scopes
it to the subject — in the `AccountRows` shape the export declares, which this class satisfies
structurally and the worker hands to the export. The queries are the export's own, moved here
verbatim; where each lands in the archive, and how its rows are serialised and redacted, stays
the export's.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Select, select

from eulen.accounts.institutions import InstitutionSeat
from eulen.billing.models import (
    OveragePurchase,
    PlanRenewalStop,
    SeatFallbackCharge,
    SeatFallbackConsent,
)


class BillingAccountRows:
    """`analytics.account_export.AccountRows`, as `billing` fills it."""

    def tables(self, subject_user_id: uuid.UUID) -> dict[str, Select[Any]]:
        return {
            "overage_purchases": select(OveragePurchase).where(
                OveragePurchase.user_id == subject_user_id
            ),
            # What the account agreed to about its own card carrying a seat on, and every charge
            # that agreement led to (§32.101). The charges are scoped through the seats the
            # subject redeemed, for the reason the export's `institution_seats` is.
            "seat_fallback_consents": select(SeatFallbackConsent).where(
                SeatFallbackConsent.user_id == subject_user_id
            ),
            "seat_fallback_charges": select(SeatFallbackCharge).where(
                SeatFallbackCharge.seat_id.in_(
                    select(InstitutionSeat.id)
                    .where(InstitutionSeat.redeemed_by_user_id == subject_user_id)
                    .scalar_subquery()
                )
            ),
            # §19.7: each time staff had Stripe stop the account's card plan from renewing.
            "plan_renewal_stops": select(PlanRenewalStop)
            .where(PlanRenewalStop.user_id == subject_user_id)
            .order_by(PlanRenewalStop.created_at),
        }

    def storage_keys(self, subject_user_id: uuid.UUID) -> dict[str, Select[Any]]:
        """`billing` stores no object an account's record references."""
        return {}


__all__ = ["BillingAccountRows"]
