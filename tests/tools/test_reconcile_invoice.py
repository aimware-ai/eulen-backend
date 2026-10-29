"""`tools.reconcile_invoice`: the provider's invoice beside what Eulen priced (§25.2).

The catalog is a belief about the invoice; the invoice is the fact. What is pinned here is the
comparison: each invoiced model beside the stream's total for it, a model on either side the
other lacks, the tolerance, and the refusal to report agreement when nothing could be read.
"""

from __future__ import annotations

import argparse
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from eulen.accounts import ledger
from eulen.accounts.events.activity import Activity
from eulen.accounts.events.tinybird import ModelTotals, VendorTotals
from eulen.accounts.metering import (
    AbsorbedCause,
    Action,
    Attribution,
    LineKind,
)
from eulen.accounts.models import User
from eulen.accounts.pricing.units import CREDIT_USD
from eulen.accounts.pricing.vendors import Vendor, VendorUnit
from eulen.data.engine import Database
from tools import reconcile_invoice as tool


def _totals(model: str, usd: str) -> ModelTotals:
    return ModelTotals(
        provider="deepinfra",
        model=model,
        calls=10,
        input_tokens=1000,
        cached_input_tokens=0,
        output_tokens=500,
        audio_seconds=0,
        real_cost_usd=Decimal(usd),
    )


def test_an_invoice_line_is_a_model_and_a_non_negative_amount() -> None:
    line = tool.parse_invoice_line("deepseek-ai/DeepSeek-V4-Flash-0731=412.07")
    assert (line.model, line.usd) == ("deepseek-ai/DeepSeek-V4-Flash-0731", Decimal("412.07"))
    for bad in ("no-equals", "=1.00", "m=abc", "m=-1"):
        with pytest.raises(argparse.ArgumentTypeError):
            tool.parse_invoice_line(bad)


def test_a_month_is_its_first_and_last_day() -> None:
    assert tool.month_bounds("2026-02") == (date(2026, 2, 1), date(2026, 2, 28))
    assert tool.month_bounds("2026-12") == (date(2026, 12, 1), date(2026, 12, 31))


def test_models_within_tolerance_agree_and_one_outside_does_not() -> None:
    totals = (_totals("chat", "100.00"), _totals("embed", "3.00"))
    invoice = (
        tool.InvoiceLine("chat", Decimal("101.00")),
        tool.InvoiceLine("embed", Decimal("3.00")),
    )

    agreed, rows = tool.compare(totals, invoice, Decimal("0.02"))
    assert agreed
    assert {row["model"]: row["within_tolerance"] for row in rows} == {"chat": True, "embed": True}

    drifted = (
        tool.InvoiceLine("chat", Decimal("110.00")),
        tool.InvoiceLine("embed", Decimal("3.00")),
    )
    agreed, rows = tool.compare(totals, drifted, Decimal("0.02"))
    assert not agreed
    chat = next(row for row in rows if row["model"] == "chat")
    assert Decimal(chat["difference_usd"]) == Decimal("-10.00")


def test_a_model_on_one_side_only_is_reported() -> None:
    """Invoiced but never seen is a divergence of its whole amount; seen but not invoiced is
    listed with no invoice figure, to be looked at."""
    agreed, rows = tool.compare(
        (_totals("seen-only", "1.00"),),
        (tool.InvoiceLine("billed-only", Decimal("5.00")),),
        Decimal("0.02"),
    )

    assert not agreed
    by_model = {row["model"]: row for row in rows}
    assert by_model["seen-only"]["invoiced_usd"] is None
    assert by_model["billed-only"]["within_tolerance"] is False


def _vendor(vendor: Vendor, usd: str, activity: Activity = Activity.PRODUCT) -> VendorTotals:
    return VendorTotals(
        activity=activity,
        vendor=vendor,
        unit=VendorUnit.CREDIT,
        calls=10,
        units=100,
        unpriced_units=0,
        real_cost_usd=Decimal(usd),
    )


def test_a_vendor_line_is_a_known_vendor_and_an_amount() -> None:
    assert tool.parse_vendor_line("firecrawl=61.20") == tool.InvoiceLine(
        "firecrawl", Decimal("61.20")
    )
    with pytest.raises(argparse.ArgumentTypeError, match="unknown vendor"):
        tool.parse_vendor_line("firecrwal=1")


def test_a_vendors_invoice_is_compared_with_every_row_on_its_account() -> None:
    """Product and development spend share one account, so both count against its
    invoice; spend on the invoice with no line behind it is what this finds."""
    totals = (
        _vendor(Vendor.FIRECRAWL, "50"),
        _vendor(Vendor.FIRECRAWL, "10", Activity.RETRIEVAL_EVAL_TIER2),
    )

    agreed, rows = tool.compare_vendors(
        totals, (tool.InvoiceLine("firecrawl", Decimal("60.5")),), Decimal("0.02")
    )
    assert agreed
    assert rows[0]["vendor"] == "firecrawl"

    agreed, rows = tool.compare_vendors(
        totals, (tool.InvoiceLine("firecrawl", Decimal("75")),), Decimal("0.02")
    )
    assert not agreed
    assert Decimal(rows[0]["difference_usd"]) == Decimal("-15")


async def test_the_lines_that_are_estimates_are_reported_beside_the_divergence(
    database: Database,
) -> None:
    """**The half of the comparison that cannot be checked by adding up.**

    A call abandoned in flight — a timeout, a shutdown, a stream that broke mid-answer — is
    filed at its own bound and flagged, because the provider may have billed it in full and
    there is no usage block to price it from (`metered.Turn.record_abandoned`). It is real cost
    and belongs in the recorded total; what it is not is measured, so a divergence has to be
    readable *against* it: "$4 over, $3 of it estimated" is a finding an operator can act on,
    and the same $4 alone is a guess.

    A number the provider reported is **not** reported here, which is the whole point of the
    section: only the unmeasurable part is itemised.
    """
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        reservation_id = uuid.uuid4()
        await ledger.open_reservation(
            session,
            reservation_id=reservation_id,
            user_id=user.id,
            action=Action.HIGH_REASONING_MESSAGE,
            held_credits=Decimal("5"),
        )
        # The hold landed: the call was made and abandoned in flight, so its row is the one
        # a movement left, not the one an admission had yet to land (§18.5).
        await ledger.admit(session, reservation_id, from_overage=False)
        await ledger.write_lines(
            session,
            [
                ledger.Line(
                    reservation_id=reservation_id,
                    user_id=user.id,
                    step_key=uuid.uuid4().hex,
                    kind=LineKind.MODEL_CALL,
                    attribution=Attribution.PLATFORM,
                    cause=AbsorbedCause.FAILED_ACTION,
                    purpose=ledger.Purpose.CHAT.value,
                    price_version="test-1",
                    usd=Decimal("0.003"),
                    credits=Decimal("3"),
                    occurred_at=datetime.now(UTC),
                    estimated=True,
                ),
                ledger.Line(
                    reservation_id=reservation_id,
                    user_id=user.id,
                    step_key=uuid.uuid4().hex,
                    kind=LineKind.MODEL_CALL,
                    attribution=Attribution.STUDENT,
                    cause=None,
                    purpose=ledger.Purpose.CHAT.value,
                    price_version="test-1",
                    usd=Decimal("0.002"),
                    credits=Decimal("2"),
                    occurred_at=datetime.now(UTC),
                ),
            ],
        )
        await session.commit()

    today = datetime.now(UTC).date()
    [row] = await tool.estimated(database, today, today)

    assert (row["purpose"], row["cause"], row["lines"]) == ("chat", "failed_action", 1)
    # Compared as a decimal rather than as a string: the column carries the ledger's own scale,
    # so the rendering is `0.0030000000` and pinning the text would pin the column's typmod.
    assert Decimal(str(row["estimated_usd"])) == Decimal("0.003")


async def test_the_actions_that_died_mid_flight_are_reported_as_a_bound(
    database: Database,
) -> None:
    """**The class of spend with no line that could ever have carried it.**

    A hold swept from a worker killed mid-action may have paid for a call that never reported —
    and no usage block exists to price one from, so the ledger cannot say what it cost. What the
    row *can* say is durable, though: the hold, written before the work started, less whatever the
    action managed to record. The report names it by action, as an upper bound, so a month's
    divergence can be read against it rather than left unexplained.

    A released action whose caller knew what it spent carries no bound, and must not be reported —
    that half is what makes this a statement about *unknowns* rather than about releases.
    """
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        for held, swept in (
            (Decimal("9"), True),
            (Decimal("4"), True),
            (Decimal("9"), False),
        ):
            reservation = await ledger.open_reservation(
                session,
                reservation_id=uuid.uuid4(),
                user_id=user.id,
                action=Action.HIGH_REASONING_MESSAGE,
                held_credits=held,
            )
            # A swept hold is one that landed — credits gone from the bucket — and whose
            # outcome died with its process. `release` acts on exactly that state.
            await ledger.admit(session, reservation.id, from_overage=False)
            # Two swept holds, each carrying the bound `release` derives from its hold, and one
            # ordinary release — which knows what it spent and therefore carries no bound.
            await ledger.release(
                session,
                reservation=reservation,
                at=datetime.now(UTC),
                unaccounted=swept,
            )
        await session.commit()

    today = datetime.now(UTC).date()
    [row] = await tool.unaccounted(database, today, today)

    assert row["action"] == "high_reasoning_message"
    assert row["actions"] == 2, "only the two swept actions, not the measured release"
    assert Decimal(str(row["bound_usd"])) == Decimal("13") * CREDIT_USD


async def test_an_unreadable_stream_is_unmeasured_not_agreed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from config import Environment, load_settings

    monkeypatch.setattr(tool, "load_settings", lambda _environment: load_settings(Environment.TEST))

    status, payload = await tool.run("2026-10", (), Decimal("0.02"))

    assert status == tool.EXIT_UNMEASURED
    assert "error" in payload


def test_the_cli_parses_repeated_invoice_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def run(
        month: str, invoice: Any, tolerance: Decimal, vendors: Any = ()
    ) -> tuple[int, dict[str, Any]]:
        captured.update(month=month, invoice=invoice, tolerance=tolerance, vendors=vendors)
        return tool.EXIT_OK, {"month": month}

    monkeypatch.setattr(tool, "run", run)

    status = tool.main(
        [
            "--month",
            "2026-10",
            "--invoice",
            "a=1.5",
            "--invoice",
            "b=2",
            "--vendor",
            "brave=3",
            "--tolerance",
            "0.05",
        ]
    )

    assert status == tool.EXIT_OK
    assert [line.model for line in captured["invoice"]] == ["a", "b"]
    assert captured["tolerance"] == Decimal("0.05")
    assert [line.model for line in captured["vendors"]] == ["brave"]
