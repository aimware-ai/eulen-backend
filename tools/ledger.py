"""§18.9's register, a turn's overhead, and cost by depth, read from §25.2's ledger.

```
uv run python -m tools.ledger --report register --days 30
uv run python -m tools.ledger --report overhead --days 30
uv run python -m tools.ledger --report depth    --days 30
```

**Three reports over one stream, which is the whole point of §32.72's design.** `register`
groups the cost-ledger stream by `activity`, so §18.9's inventory of platform-borne and
development spend reads as a number — every Group D activity summable on its own,
`product` summable beside them, and the two one `GROUP BY` apart rather than two systems.
`overhead` splits each turn's cost into its answer, the auxiliary calls §9.4 rule 2 enumerates,
and the post-turn work no auxiliary purpose names — which says what share of a turn's cost is
the work around the answer. `depth` says what a turn costs as its conversation grows.

**Neither report invents a figure it could not measure.** An unconfigured or unreachable
Tinybird produces "unmeasured", never zero: §25.2 exists to convert assumptions into
measurements, and a report that silently substituted a default for a missing answer would
be reintroducing the assumption at the last step.

**And `register` never reports an unpriced cost as a free one.** Vendor spend — OCR pages,
Firecrawl and web-search requests — reaches the ledger with its unit count whether or not
this deployment knows the vendor's unit price. Where it does not, `real_cost_usd` omits that
spend, so every line carries `unpriced_vendor_units` beside it and the report's own
`fully_priced` flag says whether the totals are complete. A register that printed `$0.00`
against four thousand unpriced pages would be making exactly the claim this whole mechanism
was built to stop it making.

**And spend the register cannot name is reported beside it, not dropped.** A row whose
`activity` predates the dimension, or was written by a build newer than this one, has no
register line to sit on. It appears under `unclassified` with its own dollars and the units
behind them, so the window's total stays the sum of what the report prints — a register that
skipped it understated the window while every line of it still read as correct.

**Every report measures and applies nothing.** A student is charged exactly what each call
cost (§18.6), so none of these figures feeds a charge; they are what a founder reads to
decide whether routing, remembering and titling have grown relative to answering, and
whether deep conversations are what the capacities were sized for.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from eulen.accounts.events.activity import DEVELOPMENT_ACTIVITIES, Activity
from eulen.accounts.events.tinybird import VendorTotals, build_cost_ledger_stream
from eulen.accounts.ledger import AUXILIARY_PURPOSES
from eulen.accounts.metering import MESSAGE_DIAL
from eulen.accounts.pricing.units import CREDIT_USD

EXIT_OK: Final = 0
EXIT_UNMEASURED: Final = 2
"""Two outcomes, and the second is not a failure of the run — it is the honest report that
there was nothing to measure. Collapsing them would make an unconfigured sink look like a
product that cost nothing."""

DEFAULT_DAYS: Final = 30
"""How far back a report looks by default.

A month: long enough that a one-off Group D activity run three weeks ago is still in the
window, and short enough that the overhead reflects the traffic mix the product has now
rather than the mix it had at launch.
"""


async def register(*, days: int) -> tuple[int, dict[str, Any]]:
    """§18.9's register over the window, one row per `activity` (§32.72).

    **Product and development cost side by side.** §18.9's closing observation is that
    "the tier COGS ceilings cover Group E and the per-turn portion of nothing else", so
    the number that matters is the relationship between them — which is only readable when
    both are in the same table.
    """
    settings = load_settings(Environment.LOCAL)
    until = datetime.now(UTC).date()
    since = until - timedelta(days=days)

    async with httpx2.AsyncClient() as http:
        stream = build_cost_ledger_stream(settings, http)
        if not stream.is_configured:
            return EXIT_UNMEASURED, {
                "report": "register",
                "error": (
                    "ANALYTICS_API_URL and ANALYTICS_TOKEN are not both set, so §25.2's "
                    "stream cannot be read. There is nothing to report — which is not the "
                    "same fact as nothing having been spent."
                ),
            }
        register_ = await stream.activity_totals(since=since, until=until)
        vendors = await stream.vendor_totals(since=since, until=until)

    if register_ is None or vendors is None:
        # Configured but did not answer. Distinct from the branch above and from an empty
        # window: the stream exists and could not be read, so every figure below would be
        # a fabricated zero — and `fully_priced` a claim nothing supports.
        return EXIT_UNMEASURED, {
            "report": "register",
            "since": since.isoformat(),
            "until": until.isoformat(),
            "error": (
                "§25.2's stream is configured but did not answer, so this window cannot be "
                "reported. A register of zeros would assert that nothing was spent, which "
                "is a different fact from having measured nothing."
            ),
        }

    totals = register_.classified
    unclassified = register_.unclassified
    measured = {total.activity: total for total in totals}
    by_activity: dict[Activity, list[VendorTotals]] = {}
    for row in vendors:
        by_activity.setdefault(row.activity, []).append(row)

    product = measured.get(Activity.PRODUCT)
    development = sum(
        (
            measured[activity].real_cost_usd
            for activity in DEVELOPMENT_ACTIVITIES
            if activity in measured
        ),
        Decimal(0),
    )
    unclassified_cost = sum((row.real_cost_usd for row in unclassified), Decimal(0))
    # Both populations, because the units under an activity this build cannot name are as
    # unpriced as any other — and `fully_priced` is a claim about the whole window.
    unpriced = sum(total.unpriced_vendor_units for total in totals) + sum(
        row.unpriced_vendor_units for row in unclassified
    )
    return EXIT_OK, {
        "report": "register",
        "since": since.isoformat(),
        "until": until.isoformat(),
        # Every member, including the ones with no rows. §18.9's register is an inventory
        # before it is a measurement, and an activity that has not run yet is a zero with
        # a name rather than an absence a reader has to notice.
        "activities": [_activity_row(activity, measured, by_activity) for activity in Activity],
        "product_cost_usd": str(product.real_cost_usd if product is not None else Decimal(0)),
        "development_cost_usd": str(development),
        # Beside the two totals, never inside them: this spend is real and belongs to the
        # window, and it is neither the product's cost nor development's. A reader adding
        # up the register needs it or the sum silently understates what was spent.
        "unclassified": [
            {
                "activity": row.activity,
                "calls": row.calls,
                "real_cost_usd": str(row.real_cost_usd),
                "unpriced_vendor_units": row.unpriced_vendor_units,
            }
            for row in unclassified
        ],
        "unclassified_cost_usd": str(unclassified_cost),
        # The honesty flag on the whole report. False means the two totals above are
        # understated, and the per-activity `vendors` lists say by how much and on what.
        "fully_priced": unpriced == 0,
        "unpriced_vendor_units": unpriced,
        "unpriced_vendors": sorted({row.vendor.value for row in vendors if row.unpriced_units > 0}),
    }


def _activity_row(
    activity: Activity,
    measured: dict[Activity, Any],
    vendors: dict[Activity, list[VendorTotals]],
) -> dict[str, Any]:
    """One line of the register, zeroed where the activity has not run.

    Every cost shape on one line, counted apart and summed together: `real_cost_usd` is the
    activity's whole bill, and the token, second and vendor columns say what it was spent
    on. The `vendors` list decomposes the vendor half by who charged for it, which is what
    makes a vendor figure checkable against a published price rather than merely reported.
    """
    total = measured.get(activity)
    lines = vendors.get(activity, [])
    return {
        "activity": activity.value,
        "group": "product" if activity is Activity.PRODUCT else "development",
        "calls": total.calls if total is not None else 0,
        "model_calls": total.model_calls if total is not None else 0,
        "input_tokens": total.input_tokens if total is not None else 0,
        "cached_input_tokens": total.cached_input_tokens if total is not None else 0,
        "output_tokens": total.output_tokens if total is not None else 0,
        "transcription_calls": total.transcription_calls if total is not None else 0,
        "audio_seconds": total.audio_seconds if total is not None else 0,
        "vendor_calls": total.vendor_calls if total is not None else 0,
        "vendors": [
            {
                "vendor": line.vendor.value,
                "unit": line.unit.value,
                "calls": line.calls,
                "units": line.units,
                "unpriced_units": line.unpriced_units,
                "real_cost_usd": str(line.real_cost_usd),
            }
            for line in lines
        ],
        "unpriced_vendor_units": total.unpriced_vendor_units if total is not None else 0,
        "fully_priced": total.fully_priced if total is not None else True,
        "real_cost_usd": str(total.real_cost_usd if total is not None else Decimal(0)),
    }


async def overhead(*, days: int) -> tuple[int, dict[str, Any]]:
    """What the work around real turns cost, beside the turns' own answers (§9.4, §11.3).

    **Measured, not estimated.** Every auxiliary and post-turn call carries the triggering
    turn's `reservation_id` (§18.6), so the stream separates what a turn's own generation cost
    from what the routing, memory and title around it cost — each charged to the student
    exactly, and `overhead_share` is the part of their charge the answer itself was not.

    **A turn here is a message, not every reservation that spent something.** `turns`, the
    per-turn calls and the share itself are over `MESSAGE_DIAL` reservations — the actions a
    student's message opens, and the only ones §11.3 gives a post-turn retention to. A
    memory-panel embedding, a library indexing run or a writer draft opens a reservation of
    its own: counting it as a turn would fold work that is the student's own request into a
    denominator about conversations, and the share would fall as those features were used.
    Post-turn work carries its turn's action, so it stays on the turn that caused it.

    **Two categories of overhead, reported apart because the product draws two lines.** The
    auxiliary calls are the five purposes §9.4 rule 2 enumerates. The memory embeddings are
    post-turn work that no auxiliary purpose can name — an embedding carries `embedding`, a
    ComputePurpose — so they are `post_turn_cost_usd`, and `overhead_cost_usd` is the two
    summed. Reporting them under `auxiliary` would use a name the architecture does not give
    them; reporting them as primary would say the student's answer cost what their remembered
    fact did.

    Absorbed calls are excluded from all three buckets: they were never part of the student's
    charge. Rows written before the flag existed are read as not post-turn, so a window
    spanning the deploy that began recording it counts their embeddings as primary. Nothing
    can recover a classification that was never recorded.
    """
    settings = load_settings(Environment.LOCAL)
    until = datetime.now(UTC).date()
    since = until - timedelta(days=days)

    async with httpx2.AsyncClient() as http:
        stream = build_cost_ledger_stream(settings, http)
        share = await stream.auxiliary_share(
            since=since,
            until=until,
            auxiliary_purposes=frozenset(purpose.value for purpose in AUXILIARY_PURPOSES),
            turn_actions=frozenset(action.value for action in MESSAGE_DIAL),
        )

    if share is None or share.turns == 0:
        return EXIT_UNMEASURED, {
            "report": "overhead",
            "since": since.isoformat(),
            "until": until.isoformat(),
            "error": (
                "No settled turns in the window, or §25.2's stream is unreachable. There is "
                "no traffic to measure yet."
            ),
        }

    overhead = share.auxiliary_cost_usd + share.post_turn_cost_usd
    total = overhead + share.primary_cost_usd
    return EXIT_OK, {
        "report": "overhead",
        "since": since.isoformat(),
        "until": until.isoformat(),
        "turns": share.turns,
        "auxiliary_calls": share.auxiliary_calls,
        "auxiliary_calls_per_turn": round(share.auxiliary_calls / share.turns, 3),
        "auxiliary_cost_usd": str(share.auxiliary_cost_usd),
        "post_turn_calls": share.post_turn_calls,
        "post_turn_cost_usd": str(share.post_turn_cost_usd),
        "primary_cost_usd": str(share.primary_cost_usd),
        "overhead_cost_usd": str(overhead),
        "overhead_share": (
            str((overhead / total).quantize(Decimal("0.0001"))) if total > 0 else None
        ),
        "overhead_credits_per_turn": str(
            (overhead / Decimal(share.turns) / CREDIT_USD).quantize(Decimal("0.001"))
        ),
        "purposes_counted": sorted(purpose.value for purpose in AUXILIARY_PURPOSES),
    }


async def depth(*, days: int) -> tuple[int, dict[str, Any]]:
    """What a turn costs at each conversation depth, and how often each depth happens.

    **What a deep conversation costs the student.** A turn re-transmits the conversation so
    far, so its cost — and, charged exactly (§18.6), its charge — grows with depth. Whether
    the capacities were sized for that is a question about the *distribution* of depth, and
    until this report has traffic to read, the only evidence is external — published
    in-the-wild telemetry puts the median at 2 and P75 at 4
    (`eval/economics/DEPTH_EVIDENCE.md`).

    Both halves come out of one aggregate. Cost per turn is the band's own arithmetic; the
    distribution is the band's `turns` read as a survival curve, because a turn recorded at
    depth k *is* a conversation that reached depth k.

    Reports and applies nothing. Whether the capacities should move is §18.1's question
    and the founders', and this is the measurement it needs.
    """
    settings = load_settings(Environment.LOCAL)
    until = datetime.now(UTC).date()
    since = until - timedelta(days=days)

    async with httpx2.AsyncClient() as http:
        stream = build_cost_ledger_stream(settings, http)
        bands = await stream.depth_bands(since=since, until=until)

    if not bands:
        return EXIT_UNMEASURED, {
            "report": "depth",
            "since": since.isoformat(),
            "until": until.isoformat(),
            "error": (
                "No turns carrying a depth in the window, or §25.2's stream is "
                "unreachable. Rows written before the dimension existed carry null and "
                "are excluded rather than counted as depth 1."
            ),
        }

    first = next((band.turns for band in bands if band.depth == 1), 0)
    turns = sum(band.turns for band in bands)
    reached = {str(band.depth): round(band.turns / first, 4) for band in bands} if first else {}
    return EXIT_OK, {
        "report": "depth",
        "since": since.isoformat(),
        "until": until.isoformat(),
        "conversations": first,
        "turns": turns,
        # Guarded on the turn count, not on `bands`: the stream reads a missing count as 0,
        # and bands that all carry 0 would otherwise divide by it.
        "mean_depth": (
            round(sum(band.depth * band.turns for band in bands) / turns, 3) if turns else None
        ),
        # P(reaching depth k), straight off the band counts -- no thread identifier needed.
        "reached_depth": reached,
        "bands": [
            {
                "depth": band.depth,
                "turns": band.turns,
                "calls_per_turn": round(band.calls / band.turns, 2) if band.turns else None,
                "cost_per_turn_usd": str(band.cost_per_turn_usd.quantize(Decimal("0.0000001"))),
                "credits_per_turn": str(
                    (band.cost_per_turn_usd / CREDIT_USD).quantize(Decimal("0.001"))
                ),
                "cached_share": round(band.cached_share, 4),
                "input_tokens_per_turn": round(
                    (band.input_tokens + band.cached_input_tokens) / band.turns
                )
                if band.turns
                else None,
                "output_tokens_per_turn": round(band.output_tokens / band.turns)
                if band.turns
                else None,
            }
            for band in bands
        ],
        "credit_usd": str(CREDIT_USD),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ledger", description="§18.9's register, a turn's overhead, and cost by depth."
    )
    parser.add_argument("--report", choices=("register", "overhead", "depth"), default="register")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.report == "register":
        status, payload = asyncio.run(register(days=arguments.days))
    elif arguments.report == "depth":
        status, payload = asyncio.run(depth(days=arguments.days))
    else:
        status, payload = asyncio.run(overhead(days=arguments.days))
    print(json.dumps(payload, ensure_ascii=False, indent=2))  # noqa: T201 — this is a CLI
    return status


if __name__ == "__main__":
    sys.exit(main())
