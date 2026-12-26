"""What a kept payment event says about an erased person, and how that is taken out (§4.6, §19.2).

The law asks for the payments, not for the person: an event keeps its ids, amounts, dates and state,
and loses the rest. Two callers share the rule: the erasure (`analytics.account_erasure`), for the
events already stored, and the webhook (`billing.router`), for one that arrives later.

**What stays is listed, not what goes.** The processor adds fields and names the same detail
differently in each object (an invoice's `customer_email` is a dispute's `customer_email_address`),
so a list of what to remove is out of date without anyone seeing it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any, Final

from sqlalchemy import ARRAY, Text, Uuid, any_, cast, column, exists, literal, or_, select, table
from sqlalchemy.ext.asyncio import AsyncSession

KEPT_FIELDS: Final = frozenset(
    {
        # The envelope, and the shapes that hold the rest.
        "api_version",
        "data",
        "id",
        "items",
        "lines",
        "livemode",
        "metadata",
        "object",
        "parent",
        "previous_attributes",
        "refunds",
        "subscription_details",
        "subscription_item_details",
        "type",
        # What was paid for, by id.
        "balance_transaction",
        "charge",
        "client_reference_id",
        "customer",
        "invoice",
        "latest_invoice",
        "number",
        "payment_intent",
        "price",
        "product",
        "receipt_number",
        "setup_intent",
        "subscription",
        "subscription_item",
        # Eulen's own notes on it (`billing.service`), which name the account only by id.
        "eulen_interval",
        "eulen_purpose",
        "eulen_seat_fallback",
        "eulen_tier",
        "eulen_user_id",
        # Amounts.
        "amount",
        "amount_captured",
        "amount_discount",
        "amount_due",
        "amount_paid",
        "amount_refunded",
        "amount_remaining",
        "amount_subtotal",
        "amount_tax",
        "amount_total",
        "currency",
        "quantity",
        "subtotal",
        "subtotal_excluding_tax",
        "tax",
        "taxable_amount",
        "total",
        "total_details",
        "total_excluding_tax",
        "total_taxes",
        "unit_amount",
        "unit_amount_decimal",
        # Dates.
        "cancel_at",
        "cancel_at_period_end",
        "canceled_at",
        "created",
        "current_period_end",
        "current_period_start",
        "due_date",
        "end",
        "ended_at",
        "finalized_at",
        "interval",
        "interval_count",
        "paid_at",
        "period",
        "period_end",
        "period_start",
        "recurring",
        "start",
        "start_date",
        "status_transitions",
        "voided_at",
        # State.
        "billing_reason",
        "captured",
        "disputed",
        "mode",
        "paid",
        "payment_status",
        "proration",
        "reason",
        "refunded",
        "status",
    }
)
"""The only fields an erased person's payment event keeps, at any depth: everything
`billing.service` reads, and what the record needs."""

_ERASURES: Final = table("account_erasures", column("subject_user_id", Uuid()))
_PLANS: Final = table("subscriptions", column("user_id"), column("stripe_customer_id", Text()))
_PURCHASES: Final = table(
    "overage_purchases", column("user_id"), column("stripe_payment_intent_id", Text())
)
"""By name, since neither block may be imported from here."""


def without_person(value: Any) -> Any:
    """`value` with every field outside `KEPT_FIELDS` left out."""
    if isinstance(value, list):
        return [without_person(entry) for entry in value]
    if not isinstance(value, dict):
        return value
    return {key: without_person(entry) for key, entry in value.items() if key in KEPT_FIELDS}


async def references(session: AsyncSession, account: uuid.UUID) -> tuple[str, ...]:
    """What a payment event may know the account by: its id, its customer, and each credit
    purchase, whose refund or dispute names nothing else when there is no customer."""
    customers = select(_PLANS.c.stripe_customer_id).where(
        _PLANS.c.user_id == account, _PLANS.c.stripe_customer_id.is_not(None)
    )
    payments = select(_PURCHASES.c.stripe_payment_intent_id).where(
        _PURCHASES.c.user_id == account, _PURCHASES.c.stripe_payment_intent_id.is_not(None)
    )
    return (str(account), *await session.scalars(customers.union(payments)))


async def about_an_erased_account(session: AsyncSession, payload: Any) -> bool:
    """Whether `payload` names an account that has been erased, by any of its `references`."""
    named = any_(cast(literal(list(_strings(payload)), ARRAY(Text())), ARRAY(Text())))
    account = _ERASURES.c.subject_user_id
    return bool(
        await session.scalar(
            select(
                exists().where(
                    or_(
                        cast(account, Text()) == named,
                        exists().where(
                            _PLANS.c.user_id == account, _PLANS.c.stripe_customer_id == named
                        ),
                        exists().where(
                            _PURCHASES.c.user_id == account,
                            _PURCHASES.c.stripe_payment_intent_id == named,
                        ),
                    )
                )
            )
        )
    )


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list | dict):
        for entry in value.values() if isinstance(value, dict) else value:
            yield from _strings(entry)


__all__ = ["KEPT_FIELDS", "about_an_erased_account", "references", "without_person"]
