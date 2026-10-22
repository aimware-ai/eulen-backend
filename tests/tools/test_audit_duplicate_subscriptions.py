"""The duplicate-subscription audit: what it counts, what it leaves out, and that it reads
and writes nothing (§19.2, §25.2).

Stripe is a fake here, in the one shape the tool uses — a page of subscriptions — because
the question is what the reading logic does with a payload, not whether the SDK works.
Postgres is real: the cross-reference against `subscriptions` is half of what makes a
finding decidable, and an audit that named the wrong row as the live one would point a
cancellation at the subscription the student is paying for.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from eulen.accounts.subscriptions import (
    BillingInterval,
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    transition,
)
from eulen.data.engine import Database
from tools import audit_duplicate_subscriptions as audit

pytestmark = pytest.mark.usefixtures("database")


class FakeLister:
    """Stripe's `subscriptions.list`, answering with pages the test chose."""

    def __init__(self, *pages: dict[str, Any]) -> None:
        self._pages = list(pages)
        self.calls: list[dict[str, Any]] = []

    async def list_async(self, params: dict[str, Any]) -> Any:
        self.calls.append(params)
        if not self._pages:
            return {"data": [], "has_more": False}
        return self._pages.pop(0)


def _subscription(
    subscription_id: str,
    customer_id: str,
    *,
    status: str = "active",
    price_id: str | None = "price_mach_month",
    period_end: int | None = None,
) -> dict[str, Any]:
    """One subscription in the shape `subscriptions.list` returns, as dicts."""
    item: dict[str, Any] = {
        "id": subscription_id,
        "object": "subscription",
        "status": status,
        "customer": customer_id,
        "created": int(time.time()),
        "cancel_at_period_end": False,
        "items": {"data": [{"price": {"id": price_id}}]},
    }
    if period_end is not None:
        item["current_period_end"] = period_end
    return item


def _page(*items: dict[str, Any], has_more: bool = False) -> dict[str, Any]:
    return {"data": list(items), "has_more": has_more}


async def _seeded(
    database: Database,
    *,
    customer_id: str,
    subscription_id: str,
    tier: Tier = Tier.MACH,
) -> uuid.UUID:
    from eulen.accounts.models import User

    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        user_id = user.id
    async with database.session() as session:
        await transition(
            session,
            user_id,
            tier=tier,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            billing_interval=BillingInterval.MONTH,
            stripe_customer_id=customer_id,
            stripe_subscription_id=subscription_id,
        )
    return user_id


async def test_two_open_subscriptions_for_one_customer_are_a_finding(
    database: Database,
) -> None:
    """The finding is per customer, because the decision — which one to keep — is per
    customer. A customer whose second subscription is already cancelled is the ordinary
    resubscription and must not appear."""
    lister = FakeLister(
        _page(
            _subscription("sub_a", "cus_dup"),
            _subscription("sub_b", "cus_dup", status="past_due"),
            _subscription("sub_c", "cus_single"),
            _subscription("sub_d", "cus_cancelled", status="canceled"),
            _subscription("sub_e", "cus_cancelled"),
        )
    )

    findings, examined = await audit.duplicates(lister, database)

    assert examined == 4  # the cancelled one is not open and is not counted
    assert [finding["customer_id"] for finding in findings] == ["cus_dup"]
    assert [entry["id"] for entry in findings[0]["subscriptions"]] == ["sub_a", "sub_b"]
    # Nothing is charging the wrong student, and the statuses are what make that readable.
    assert [entry["status"] for entry in findings[0]["subscriptions"]] == ["active", "past_due"]


async def test_a_customer_with_one_open_subscription_is_not_a_finding(
    database: Database,
) -> None:
    lister = FakeLister(_page(_subscription("sub_a", "cus_one")))

    findings, examined = await audit.duplicates(lister, database)

    assert findings == []
    assert examined == 1


async def test_pages_are_followed_by_cursor(database: Database) -> None:
    """A second subscription can land on any page. Reading only the first would under-report
    exactly the accounts this audit exists to find."""
    lister = FakeLister(
        _page(_subscription("sub_a", "cus_dup"), _subscription("sub_b", "cus_dup"), has_more=True),
        _page(_subscription("sub_c", "cus_other")),
    )

    findings, examined = await audit.duplicates(lister, database)

    assert examined == 3
    assert "starting_after" not in lister.calls[0]
    assert lister.calls[1]["starting_after"] == "sub_b"
    assert [finding["customer_id"] for finding in findings] == ["cus_dup"]


async def test_the_report_names_which_subscription_the_account_row_holds(
    database: Database,
) -> None:
    """`named_by_account` is what makes the decision decidable from the report: the row is
    the subscription Eulen books, and the other one is the charge nobody is accounting for.
    """
    user_id = await _seeded(database, customer_id="cus_dup", subscription_id="sub_new")
    lister = FakeLister(
        _page(_subscription("sub_old", "cus_dup"), _subscription("sub_new", "cus_dup"))
    )

    findings, _ = await audit.duplicates(lister, database)

    assert len(findings) == 1
    account = findings[0]["account"]
    assert account is not None
    assert account["user_id"] == str(user_id)
    assert account["stripe_subscription_id"] == "sub_new"
    assert account["tier"] == Tier.MACH.value
    named = {entry["id"]: entry["named_by_account"] for entry in findings[0]["subscriptions"]}
    assert named == {"sub_old": False, "sub_new": True}


async def test_a_customer_with_no_account_row_is_still_reported(database: Database) -> None:
    """The most dangerous duplicate is the one with no row at all: nothing in Eulen knows
    either subscription exists, so nothing else would ever surface it."""
    lister = FakeLister(
        _page(_subscription("sub_a", "cus_orphan"), _subscription("sub_b", "cus_orphan"))
    )

    findings, _ = await audit.duplicates(lister, database)

    assert len(findings) == 1
    assert findings[0]["account"] is None
    assert [entry["named_by_account"] for entry in findings[0]["subscriptions"]] == [False, False]


async def test_the_audit_writes_nothing(database: Database) -> None:
    """Read-only is the whole contract: it runs against the live account, on a founder's
    word, and a tool that could cancel a subscription would be a second place plan state
    changes without a webhook to record it (§19.2)."""
    await _seeded(database, customer_id="cus_dup", subscription_id="sub_new")
    before = await _rows(database)

    lister = FakeLister(
        _page(_subscription("sub_old", "cus_dup"), _subscription("sub_new", "cus_dup"))
    )
    await audit.duplicates(lister, database)

    assert await _rows(database) == before


async def _rows(database: Database) -> list[tuple[str, str, str | None, str | None]]:
    async with database.session() as session:
        rows = (await session.execute(select(Subscription))).scalars().all()
        return [
            (row.tier.value, row.status.value, row.stripe_customer_id, row.stripe_subscription_id)
            for row in rows
        ]


async def test_an_environment_without_a_stripe_key_reports_unmeasured(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    """Reporting no duplicates and never having looked are different answers, and a
    reconciliation that reported the first when it meant the second would be worse than not
    existing."""
    monkeypatch.setattr(
        audit,
        "load_settings",
        lambda _environment: settings.model_copy(update={"stripe_secret_key": None}),
    )

    status, payload = await audit.run()

    assert status == audit.EXIT_UNMEASURED
    assert "duplicates" not in payload
    assert "Nothing is known about duplicates" in payload["error"]
