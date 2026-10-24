"""§25.2's read paths over a recorded Tinybird SQL endpoint: depth bands, the auxiliary share,
and vendor totals — each distinguishing "could not be measured" from "measured nothing".
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx2
import pytest

from tests.eulen.analytics.test_activity import stream, totals_transport

SINCE = date(2026, 9, 1)
UNTIL = date(2026, 9, 25)
TURN_ACTIONS = frozenset({"medium_reasoning_message"})


def _refusing() -> httpx2.MockTransport:
    return httpx2.MockTransport(lambda request: httpx2.Response(503))


async def test_depth_bands_carry_each_depths_cost_and_cache_share() -> None:
    rows: list[dict[str, object]] = [
        {
            "depth": 1,
            "turns": 4,
            "calls": 8,
            "input_tokens": 300,
            "cached_input_tokens": 100,
            "output_tokens": 50,
            "cost_usd": "0.004",
        },
        {"depth": 2, "turns": 0},
    ]

    first, second = await stream(totals_transport(rows)).depth_bands(
        since=SINCE, until=UNTIL, language="ar"
    )

    assert first.cost_per_turn_usd == Decimal("0.001")
    assert first.cached_share == 0.25
    assert (second.cost_per_turn_usd, second.cached_share) == (Decimal(0), 0.0)


async def test_depth_bands_refuse_a_language_that_is_not_the_products() -> None:
    with pytest.raises(ValueError, match="not a product language"):
        await stream(totals_transport([])).depth_bands(
            since=SINCE, until=UNTIL, language="en' OR '1'='1"
        )


async def test_an_unmeasurable_read_is_not_an_empty_measurement() -> None:
    """`None` for every read whose caller would otherwise state a figure.

    `depth_bands` returns `()` for both, and that is left alone: its one caller reports
    "unmeasured" either way, so the tuple conflates nothing there. The register and the
    invoice comparison are different — both would turn an unread window into a measured
    one, so the reads feeding them must distinguish the two.
    """
    unconfigured = stream(totals_transport([]), configured=False)
    refused = stream(_refusing())

    assert await unconfigured.depth_bands(since=SINCE, until=UNTIL) == ()
    assert await refused.depth_bands(since=SINCE, until=UNTIL) == ()
    assert await unconfigured.activity_totals(since=SINCE, until=UNTIL) is None
    assert await refused.activity_totals(since=SINCE, until=UNTIL) is None
    assert await unconfigured.vendor_totals(since=SINCE, until=UNTIL) is None
    assert await refused.vendor_totals(since=SINCE, until=UNTIL) is None
    assert await unconfigured.model_totals(since=SINCE, until=UNTIL) is None
    assert await refused.model_totals(since=SINCE, until=UNTIL) is None
    assert (
        await refused.auxiliary_share(
            since=SINCE, until=UNTIL, auxiliary_purposes=frozenset(), turn_actions=TURN_ACTIONS
        )
        is None
    )


async def test_a_read_that_answered_with_no_rows_is_an_empty_measurement() -> None:
    """The other half of the distinction: an empty window is a fact, not a failure."""
    answered = stream(totals_transport([]))

    register_ = await answered.activity_totals(since=SINCE, until=UNTIL)
    assert register_ is not None
    assert (register_.classified, register_.unclassified) == ((), ())
    assert await answered.vendor_totals(since=SINCE, until=UNTIL) == ()
    assert await answered.model_totals(since=SINCE, until=UNTIL) == ()


async def test_the_auxiliary_share_reads_a_single_row_or_none() -> None:
    measured = await stream(
        totals_transport(
            [
                {
                    "turns": 10,
                    "auxiliary_calls": 30,
                    "auxiliary_cost_usd": "0.02",
                    "post_turn_calls": 10,
                    "post_turn_cost_usd": "0.03",
                    "primary_cost_usd": "0.08",
                }
            ]
        )
    ).auxiliary_share(
        since=SINCE, until=UNTIL, auxiliary_purposes=frozenset({"title"}), turn_actions=TURN_ACTIONS
    )
    empty = await stream(totals_transport([])).auxiliary_share(
        since=SINCE, until=UNTIL, auxiliary_purposes=frozenset({"title"}), turn_actions=TURN_ACTIONS
    )

    assert measured is not None and measured.turns == 10
    assert measured.auxiliary_cost_usd == Decimal("0.02")
    # The embeddings travel as their own bucket, not inside the auxiliary one.
    assert measured.post_turn_cost_usd == Decimal("0.03")
    assert measured.post_turn_calls == 10
    assert empty is not None and empty.turns == 0


async def test_a_vendor_row_this_build_does_not_know_is_skipped_not_coerced() -> None:
    rows: list[dict[str, object]] = [
        {
            "activity": "web_search_evaluation",
            "vendor": "brave",
            "vendor_unit": "request",
            "calls": 3,
            "units": 3,
            "real_cost_usd": "0.015",
        },
        {"activity": "web_search_evaluation", "vendor": "a-future-vendor", "vendor_unit": "x"},
    ]

    totals = await stream(totals_transport(rows)).vendor_totals(since=SINCE, until=UNTIL)

    assert totals is not None
    assert [(total.vendor.value, total.calls) for total in totals] == [("brave", 3)]
