"""The monthly check of the provider's invoice against what Eulen priced (§18.3, §25.2).

```
uv run python -m tools.reconcile_invoice --month 2026-10 \\
    --invoice deepseek-flash=412.07 --invoice qwen/qwen3-embedding-4b=3.18 \\
    --vendor firecrawl=61.20 --vendor brave=18.45 --vendor hosted_browser=4.12
```

**The catalog is a belief about the invoice; the invoice is the fact.** Every call Eulen
makes is priced from `eulen/accounts/pricing/catalog.toml` at the instant it started, and that is
what students are charged. If the provider billed differently — a price changed without a
new catalog entry, a tier Eulen does not know it is on, a model the provider substituted —
the only place that shows is here: the stream's per-model dollar total for the month beside
the invoice's line for the same model.

**Every row on the key, not only the students'.** The invoice covers product and
development traffic alike, so the comparison reads the whole stream (`model_totals`), which
is the one store holding both.

**Vendors too, by account.** A vendor's invoice is compared with every vendor row the stream
holds for it, product and development alike — the same account pays for both. This is what
notices a billed call that escaped metering: a scrape a client-side timeout abandoned but the
vendor completed, a browser session a crashed process left open, a research endpoint that
started to cost. Each is spend on the invoice with no line behind it.

**And the calls priced on a substitute's behalf are listed.** A call the provider served
with a model the catalog does not price is charged at the requested model's rate and flagged
(`eulen.accounts.pricing.meter`); the flagged lines from Postgres are reported per served model,
so a divergence can be traced to them rather than guessed at.

**As are the lines that are estimates rather than reports.** A call abandoned in flight is
priced at its own bound and flagged `estimated` (`metered.Turn.record_abandoned`), because the
provider may have billed it in full and there is no usage block to price it from. Those lines
are real cost and belong in the recorded total — but a divergence is only *readable* beside
them: "we are $4 over and $3 of what we recorded was estimated" is a finding, and the same $4
without that line is a guess. This is also where a *vendor* differs, deliberately: a scrape a
client-side timeout abandoned has no line at all, so it shows up as an invoice with nothing
behind it rather than as an estimate.

**And the actions whose outcome died with their process.** An action swept from a worker killed
mid-action carries the *bound* on what it can have spent unseen (`unaccounted_credits`: the most
its calls still in flight could cost, each written before it left), and `unaccounted` reports it
by action.
It is the one class of spend with no line that could ever have carried it — the call, if it
happened, was never in a position to report usage — so it is reported beside the divergence
rather than inside it, as an upper bound and never as a measurement.

Reports and changes nothing. A divergence is a catalog entry to add — a new effective-dated
row, never an edit (`eulen.accounts.pricing.catalog`) — and that is a deliberate act.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final

import httpx2
from sqlalchemy import func, select

from config import Environment, load_settings
from eulen.accounts.events.tinybird import ModelTotals, VendorTotals, build_cost_ledger_stream
from eulen.accounts.metering import CreditLedgerEntry, LedgerLine
from eulen.accounts.pricing.units import CREDIT_USD
from eulen.accounts.pricing.vendors import Vendor
from eulen.data.engine import Database

EXIT_OK: Final = 0
EXIT_DIVERGED: Final = 1
EXIT_UNMEASURED: Final = 2

DEFAULT_TOLERANCE: Final = Decimal("0.02")
"""How far a model's recorded cost may sit from its invoice line before it is a finding.

Two percent: above the rounding a provider applies per request and the few calls whose
cost reaches the stream after the month closes, well below a price change anyone would
need to act on."""


@dataclass(frozen=True, slots=True)
class InvoiceLine:
    model: str
    """What the line is for: a model as the provider names it, or a vendor account."""

    usd: Decimal


def parse_invoice_line(raw: str) -> InvoiceLine:
    """`MODEL=USD`, the model as the provider names it on the invoice."""
    model, separator, amount = raw.rpartition("=")
    if not separator or not model:
        raise argparse.ArgumentTypeError(f"expected MODEL=USD, got {raw!r}")
    try:
        usd = Decimal(amount)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError(f"not an amount: {amount!r}") from error
    if usd < 0:
        raise argparse.ArgumentTypeError(f"an invoice line is never negative: {raw!r}")
    return InvoiceLine(model=model, usd=usd)


def parse_vendor_line(raw: str) -> InvoiceLine:
    """`VENDOR=USD`, the vendor as Eulen's ledger names it (`eulen.accounts.pricing.vendors`)."""
    line = parse_invoice_line(raw)
    if line.model not in {vendor.value for vendor in Vendor}:
        raise argparse.ArgumentTypeError(
            f"unknown vendor {line.model!r}; expected one of {sorted(v.value for v in Vendor)}"
        )
    return line


def month_bounds(month: str) -> tuple[date, date]:
    """The first and last day of `YYYY-MM`."""
    start = datetime.strptime(month, "%Y-%m").date()
    following = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return start, following - timedelta(days=1)


def compare(
    totals: tuple[ModelTotals, ...], invoice: tuple[InvoiceLine, ...], tolerance: Decimal
) -> tuple[bool, list[dict[str, Any]]]:
    """Each invoiced model beside what the stream recorded for it, and whether all agree.

    A model on the invoice that the stream never saw is a divergence of its whole amount;
    a model the stream saw that the invoice does not list is reported with no invoice
    figure — possibly free, possibly billed under another name, and either way something
    to look at.
    """
    recorded: dict[str, Decimal] = {}
    for row in totals:
        recorded[row.model] = recorded.get(row.model, Decimal(0)) + row.real_cost_usd
    return _compare(recorded, invoice, tolerance, key="model")


def compare_vendors(
    totals: tuple[VendorTotals, ...], invoice: tuple[InvoiceLine, ...], tolerance: Decimal
) -> tuple[bool, list[dict[str, Any]]]:
    """Each invoiced vendor beside every vendor row the stream holds for it — product and
    development alike, because one account pays for both — and whether all agree."""
    recorded: dict[str, Decimal] = {}
    for row in totals:
        recorded[row.vendor.value] = recorded.get(row.vendor.value, Decimal(0)) + row.real_cost_usd
    return _compare(recorded, invoice, tolerance, key="vendor")


def _compare(
    recorded: dict[str, Decimal],
    invoice: tuple[InvoiceLine, ...],
    tolerance: Decimal,
    *,
    key: str,
) -> tuple[bool, list[dict[str, Any]]]:
    billed = {line.model: line.usd for line in invoice}
    rows: list[dict[str, Any]] = []
    agreed = True
    for model in sorted(set(recorded) | set(billed)):
        ours = recorded.get(model)
        theirs = billed.get(model)
        if theirs is None:
            rows.append({key: model, "recorded_usd": str(ours), "invoiced_usd": None})
            continue
        difference = (ours or Decimal(0)) - theirs
        relative = (
            (abs(difference) / theirs) if theirs > 0 else (Decimal(1) if ours else Decimal(0))
        )
        within = relative <= tolerance
        agreed = agreed and within
        rows.append(
            {
                key: model,
                "recorded_usd": str(ours if ours is not None else Decimal(0)),
                "invoiced_usd": str(theirs),
                "difference_usd": str(difference),
                "relative_difference": str(relative.quantize(Decimal("0.0001"))),
                "within_tolerance": within,
            }
        )
    return agreed, rows


async def substituted(database: Database, since: date, until: date) -> list[dict[str, Any]]:
    """Lines priced at the requested model's rate because the served one is uncatalogued."""
    start = datetime.combine(since, time.min, tzinfo=UTC)
    end = datetime.combine(until + timedelta(days=1), time.min, tzinfo=UTC)
    async with database.session() as session:
        rows = (
            await session.execute(
                select(
                    LedgerLine.model_requested,
                    LedgerLine.model_served,
                    func.count(),
                    func.coalesce(func.sum(LedgerLine.usd), 0),
                )
                .where(
                    LedgerLine.served_model_priced.is_(False),
                    LedgerLine.occurred_at >= start,
                    LedgerLine.occurred_at < end,
                )
                .group_by(LedgerLine.model_requested, LedgerLine.model_served)
            )
        ).all()
    return [
        {
            "model_requested": requested,
            "model_served": served,
            "calls": int(calls),
            "priced_usd": str(Decimal(usd)),
        }
        for requested, served, calls, usd in rows
    ]


async def estimated(database: Database, since: date, until: date) -> list[dict[str, Any]]:
    """How much of the recorded spend is an *estimate* rather than what the provider reported.

    **The half of the comparison that cannot be checked by adding up.** A call abandoned in
    flight — a timeout, a shutdown, a stream that broke mid-answer — is filed at its own bound
    and flagged, because the provider may have billed it in full and there is no usage block to
    price it from (`metered.Turn.record_abandoned`). Those lines are real cost and belong in the
    recorded total; what they are not is measured, so a divergence has to be readable *against*
    them: "we are $4 over, and $3 of what we recorded was estimated" is a finding an operator can
    act on, and the same $4 without that line is a guess (§18.3, §25.2).
    """
    start = datetime.combine(since, time.min, tzinfo=UTC)
    end = datetime.combine(until + timedelta(days=1), time.min, tzinfo=UTC)
    async with database.session() as session:
        rows = (
            await session.execute(
                select(
                    LedgerLine.purpose,
                    LedgerLine.cause,
                    func.count(),
                    func.coalesce(func.sum(LedgerLine.usd), 0),
                )
                .where(
                    LedgerLine.estimated.is_(True),
                    LedgerLine.occurred_at >= start,
                    LedgerLine.occurred_at < end,
                )
                .group_by(LedgerLine.purpose, LedgerLine.cause)
            )
        ).all()
    return [
        {
            "purpose": purpose,
            "cause": cause.value if cause is not None else None,
            "lines": int(lines),
            "estimated_usd": str(Decimal(usd)),
        }
        for purpose, cause, lines, usd in rows
    ]


async def unaccounted(database: Database, since: date, until: date) -> list[dict[str, Any]]:
    """Actions whose outcome died with their process: a bound, and nothing that can price it.

    **The part of the invoice with no line that could ever have carried it.** An action swept
    from a process killed under it says so on its own row (`credit_ledger.unaccounted_credits`),
    because the provider may have billed for a call that never reported and no usage block exists
    to price one from. The figure is an upper bound — what the calls it still had in flight could
    cost at most (`ledger.open_exposure`) — so it is reported as exactly that, beside the
    divergence rather than inside it.

    **By `created_at`, not by when the sweep noticed.** The spend, if there was any, happened when
    the action ran; an action swept on the 1st belongs to the month it started in, or a divergence
    would move from one month's report to the next.
    """
    start = datetime.combine(since, time.min, tzinfo=UTC)
    end = datetime.combine(until + timedelta(days=1), time.min, tzinfo=UTC)
    async with database.session() as session:
        rows = (
            await session.execute(
                select(
                    CreditLedgerEntry.action,
                    func.count(),
                    func.coalesce(func.sum(CreditLedgerEntry.unaccounted_credits), 0),
                )
                .where(
                    CreditLedgerEntry.unaccounted_credits.is_not(None),
                    CreditLedgerEntry.created_at >= start,
                    CreditLedgerEntry.created_at < end,
                )
                .group_by(CreditLedgerEntry.action)
            )
        ).all()
    return [
        {
            "action": action.value,
            "actions": int(actions),
            # The figure is a credit quantity, and a credit is a dollar at `CREDIT_USD` — the same
            # peg every line's `credits` is derived from, so a bound and a measurement compare.
            "bound_usd": str((Decimal(bound) * CREDIT_USD).quantize(Decimal("0.000001"))),
        }
        for action, actions, bound in rows
    ]


async def run(
    month: str,
    invoice: tuple[InvoiceLine, ...],
    tolerance: Decimal,
    vendors: tuple[InvoiceLine, ...] = (),
) -> tuple[int, dict[str, Any]]:
    settings = load_settings(Environment.LOCAL)
    since, until = month_bounds(month)
    async with httpx2.AsyncClient() as http:
        stream = build_cost_ledger_stream(settings, http)
        if not stream.is_configured:
            return EXIT_UNMEASURED, {
                "month": month,
                "error": (
                    "ANALYTICS_API_URL and ANALYTICS_TOKEN are not both set, so the stream "
                    "holding every call on the provider's key cannot be read."
                ),
            }
        totals = await stream.model_totals(since=since, until=until)
        vendor_totals = await stream.vendor_totals(since=since, until=until)
    if totals is None or vendor_totals is None:
        # Configured but did not answer. Reported as unmeasured rather than compared:
        # an unread window would otherwise appear as one that recorded no spend at all,
        # which reads as a divergence no invoice caused.
        return EXIT_UNMEASURED, {
            "month": month,
            "since": since.isoformat(),
            "until": until.isoformat(),
            "error": (
                "§25.2's stream is configured but did not answer one of the reads, so the "
                "comparison cannot be made. A comparison against an unread window would "
                "report spend that was never measured as missing."
            ),
        }
    database = Database(settings)
    try:
        flagged = await substituted(database, since, until)
        estimated_lines = await estimated(database, since, until)
        unaccounted_actions = await unaccounted(database, since, until)
    finally:
        await database.dispose()
    models_agreed, rows = compare(totals, invoice, tolerance)
    vendors_agreed, vendor_rows = compare_vendors(vendor_totals, vendors, tolerance)
    agreed = models_agreed and vendors_agreed
    return (EXIT_OK if agreed else EXIT_DIVERGED), {
        "month": month,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "tolerance": str(tolerance),
        "agreed": agreed,
        "models": rows,
        "vendors": vendor_rows,
        "priced_as_requested": flagged,
        "estimated": estimated_lines,
        "unaccounted": unaccounted_actions,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reconcile_invoice",
        description="Check a provider invoice against what Eulen priced for the month.",
    )
    parser.add_argument("--month", required=True, help="YYYY-MM")
    parser.add_argument(
        "--invoice",
        type=parse_invoice_line,
        action="append",
        default=[],
        help="MODEL=USD, one per invoice line",
    )
    parser.add_argument(
        "--vendor",
        type=parse_vendor_line,
        action="append",
        default=[],
        help="VENDOR=USD, one per vendor invoice (e.g. firecrawl=61.20)",
    )
    parser.add_argument("--tolerance", type=Decimal, default=DEFAULT_TOLERANCE)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    status, payload = asyncio.run(
        run(
            arguments.month,
            tuple(arguments.invoice),
            arguments.tolerance,
            tuple(arguments.vendor),
        )
    )
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
