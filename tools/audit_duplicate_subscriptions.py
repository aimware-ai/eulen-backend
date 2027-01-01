"""Customers holding more than one open Stripe subscription — a read-only audit.

```
uv run python -m tools.audit_duplicate_subscriptions [--customer cus_...]
```

**Why this exists.** Until `fix/billing-durability-and-event-safety`, `POST
/v1/billing/checkout` opened a *new* Stripe subscription for an account that already had
one, and nothing recorded the second anywhere the account could see: the first
subscription survived at Stripe with no row naming it. The backend now refuses a second
checkout while a subscription is live, and `accounts.subscriptions.record_identity`
supersedes the old subscription's identifiers when one arrives — which fixes the *plan*,
and deliberately does nothing about the *charge*. Cancelling a live subscription is an
API call against a real payment and belongs to a person, not to a reconciliation job.

So this command answers the question that decision needs: which customers are holding more
than one open subscription right now, what state each one is in, and which of them the
account's own row is aware of. It reads Stripe, reads Postgres, and **writes to neither**.

**Read-only is structural, not a promise.** The only Stripe call made here is
`subscriptions.list`; there is no code path in this module that creates, updates or
cancels anything, and it does not go through `StripeGateway` — whose docstring makes the
same guarantee by keeping every mutating method out of the backend's Stripe surface. This
tool builds its own client for the one read it needs.

**What counts as a duplicate.** An *open* subscription is one Stripe is still willing to
bill on — `active`, `trialing`, `past_due`, `unpaid` or `incomplete`. Two of those on one
customer is the finding, whether or not both are currently charging: `past_due` is a card
being retried, and a `past_due` beside an `active` is exactly the case where cancelling the
wrong one loses or doubles a charge. A `canceled` subscription, or one that never completed
its first payment and expired, is history and is not counted — a student who resubscribed
after cancelling is the ordinary case and must not appear here.

**What the account row says.** Each finding carries the `subscriptions` row for that
customer, when there is one: which subscription id it names, and therefore which of the
open subscriptions is the one Eulen believes. A subscription naming *no* row is the
superseded one — the backend replaced its identifiers rather than recording it — and that
is the subscription a cancellation would have to target.

The report is JSON on stdout. Exit codes follow the other §25.2 reconciliations: `0` for
no duplicates, `1` for duplicates found, `2` for "not measured" — no Stripe secret key in
this environment, so the command never reached the question it exists to answer.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from typing import Any, Final, Protocol

import stripe
from sqlalchemy import select

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.subscriptions import Subscription
from eulen.billing.gateway import ProcessorNotConfiguredError
from eulen.data.engine import Database

EXIT_OK: Final = 0
EXIT_DUPLICATES: Final = 1
EXIT_UNMEASURED: Final = 2

OPEN_STATUSES: Final[frozenset[str]] = frozenset(
    {"active", "trialing", "past_due", "unpaid", "incomplete"}
)
"""The Stripe statuses that keep a subscription billable (§19.2).

A duplicate is about money still owed on two subscriptions, so the test is whether Stripe
would bill them, not whether a card was charged this minute: `past_due` is a retry in
progress and belongs in the set for that reason. `canceled` and `incomplete_expired` are
wound down and are left out — counting them would report every student who ever
resubscribed, which is the ordinary case and not a finding.
"""

PAGE_LIMIT: Final = 100
"""Stripe's maximum page size. Pages are followed by cursor, so a large account costs
ceil(subscriptions / 100) requests rather than one request per customer."""


class Listable(Protocol):
    """The one method this audit uses, so the reading logic is testable without Stripe.

    The parameter is `Any` rather than the `dict[str, Any]` the callers build: the SDK types
    it as `SubscriptionListParams`, a TypedDict *narrower* than a plain mapping, and a
    protocol fixed to the wider type would refuse the real client while accepting the fake —
    which would make the type check say something untrue about what this code does.
    """

    async def list_async(self, params: Any) -> Any:
        """One page of subscriptions, in Stripe's own shape."""


def _field(value: Any, name: str) -> Any:
    """A field from either a Stripe SDK object or the dict shape it serialises to.

    The SDK answers attribute access and `subscriptions.list` returns SDK objects, but the
    same values arrive as dicts wherever they have been through JSON — a recorded payload,
    a test fixture. Reading both keeps this module usable against either without a
    conversion step that could itself be the thing that drops a field.
    """
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _customer_id(value: Any) -> str | None:
    """A subscription's customer id, from the id or from an expanded object."""
    if isinstance(value, str) and value.startswith("cus_"):
        return value
    nested = _field(value, "id")
    if isinstance(nested, str) and nested.startswith("cus_"):
        return nested
    return None


def _subscription_id(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith("sub_"):
        return value
    return None


def _price_id(item: Any) -> str | None:
    """The first item's price id — what the plan is resolved from everywhere else (§19.3)."""
    items = _field(item, "items")
    data = _field(items, "data")
    if not isinstance(data, list) or not data:
        return None
    price = _field(data[0], "price")
    price_id = _field(price, "id")
    return price_id if isinstance(price_id, str) else None


def _period_end(item: Any) -> int | None:
    """The paid period's end, from either place the API has put it.

    Top-level on the pinned API version, and on the subscription's own item since the
    2025-03-31 release — the same move `billing.service._invoice_subscription_id` reads
    around for invoices. Whichever is present is reported; the field is informational here
    and a subscription with neither is still a finding.
    """
    direct = _field(item, "current_period_end")
    if isinstance(direct, int):
        return direct
    items = _field(item, "items")
    data = _field(items, "data")
    if isinstance(data, list) and data:
        nested = _field(data[0], "current_period_end")
        if isinstance(nested, int):
            return nested
    return None


def _instant(value: int | None) -> str | None:
    return None if value is None else datetime.fromtimestamp(value, tz=UTC).isoformat()


async def open_subscriptions(lister: Listable, customer: str | None = None) -> list[dict[str, Any]]:
    """Every open subscription Stripe holds, as plain values.

    `status="all"` and one local filter, rather than one list call per status: Stripe's
    `status` parameter takes a single value, and five calls could disagree with each other
    if something changed between them — which is the one thing an audit must not do.
    """
    params: dict[str, Any] = {"status": "all", "limit": PAGE_LIMIT}
    if customer is not None:
        params["customer"] = customer

    found: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        page = await lister.list_async(
            params={**params, "starting_after": cursor} if cursor is not None else dict(params)
        )
        data = _field(page, "data")
        if not isinstance(data, list) or not data:
            break
        for item in data:
            status = _field(item, "status")
            if not isinstance(status, str) or status not in OPEN_STATUSES:
                continue
            subscription_id = _subscription_id(_field(item, "id"))
            customer_id = _customer_id(_field(item, "customer"))
            if subscription_id is None or customer_id is None:
                continue
            found.append(
                {
                    "id": subscription_id,
                    "customer_id": customer_id,
                    "status": status,
                    "price_id": _price_id(item),
                    "current_period_end": _instant(_period_end(item)),
                    "cancel_at_period_end": bool(_field(item, "cancel_at_period_end")),
                    "created": _instant(_field(item, "created")),
                }
            )
        if not bool(_field(page, "has_more")):
            break
        cursor = _subscription_id(_field(data[-1], "id"))
        if cursor is None:  # pragma: no cover — a page of subscriptions always has an id
            raise RuntimeError("A subscription page carried no id to page from.")
    return found


def _account_row(subscription: Subscription) -> dict[str, Any]:
    return {
        "user_id": str(subscription.user_id),
        "tier": subscription.tier.value,
        "status": subscription.status.value,
        "billing_interval": (
            subscription.billing_interval.value if subscription.billing_interval else None
        ),
        "stripe_subscription_id": subscription.stripe_subscription_id,
        "current_period_end": (
            subscription.current_period_end.isoformat()
            if subscription.current_period_end is not None
            else None
        ),
    }


async def duplicates(
    lister: Listable, database: Database, customer: str | None = None
) -> tuple[list[dict[str, Any]], int]:
    """Customers with more than one open subscription, and how many were examined.

    Reported per customer rather than per subscription, because the decision is per
    customer: which of these is the one to keep. `named_by_account` is what makes that
    decidable from the report alone — the row's own identifier is the subscription Eulen
    books, and the other one is the superseded charge.
    """
    open_items = await open_subscriptions(lister, customer)
    by_customer: dict[str, list[dict[str, Any]]] = {}
    for item in open_items:
        by_customer.setdefault(item["customer_id"], []).append(item)

    customers = [cid for cid, items in by_customer.items() if len(items) > 1]
    if not customers:
        return [], len(open_items)

    async with database.session() as session:
        rows = list(
            (
                await session.execute(
                    select(Subscription).where(Subscription.stripe_customer_id.in_(customers))
                )
            )
            .scalars()
            .all()
        )
    by_customer_row = {row.stripe_customer_id: row for row in rows}

    findings: list[dict[str, Any]] = []
    for customer_id in sorted(customers):
        row = by_customer_row.get(customer_id)
        named = row.stripe_subscription_id if row is not None else None
        findings.append(
            {
                "customer_id": customer_id,
                "account": None if row is None else _account_row(row),
                "subscriptions": [
                    {**item, "named_by_account": item["id"] == named}
                    for item in sorted(by_customer[customer_id], key=lambda entry: entry["id"])
                ],
            }
        )
    return findings, len(open_items)


def _client(settings: AppSettings) -> Listable:
    if settings.stripe_secret_key is None:
        raise ProcessorNotConfiguredError("STRIPE_SECRET_KEY")
    return stripe.StripeClient(settings.stripe_secret_key).v1.subscriptions


async def run(customer: str | None = None) -> tuple[int, dict[str, Any]]:
    settings = load_settings(Environment.LOCAL)
    try:
        lister = _client(settings)
    except ProcessorNotConfiguredError:
        return EXIT_UNMEASURED, {
            "error": (
                "No Stripe secret key is configured in this environment, so no subscription "
                "was read. Nothing is known about duplicates — which is not the same as none."
            )
        }

    database = Database(settings)
    try:
        findings, examined = await duplicates(lister, database, customer)
    finally:
        await database.dispose()

    return (
        EXIT_DUPLICATES if findings else EXIT_OK,
        {
            "as_of": datetime.now(UTC).isoformat(),
            "read_only": True,
            "open_subscriptions": examined,
            "duplicates": findings,
            "customers_with_duplicates": len(findings),
        },
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="audit_duplicate_subscriptions",
        description=(
            "List every customer holding more than one open Stripe subscription, with each "
            "subscription's state and which one the account's own row names. Reads only."
        ),
    )
    parser.add_argument(
        "--customer",
        default=None,
        help="limit the audit to one Stripe customer id",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    status, payload = asyncio.run(run(arguments.customer))
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
