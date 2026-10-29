"""§32.72's `activity` dimension: the acceptance criteria, as tests (§18.9 Group D).

Phase 12's plan names five tests for this dimension and every one of them is here:

1. The enum is closed and covers Group D exactly — asserted against §18.9's register
   rather than against a copy of it.
2. A request-path call cannot be recorded with a non-`product` activity.
3. Each activity is independently summable over a seeded stream.
4. The offline recorder and the in-application path produce byte-identical row shapes.
5. An unconfigured Tinybird skips the sink without failing the activity, exactly as it
   does for product spend.

Tier 2's own criterion — recorded token counts equal to the provider's reported usage —
lives in `tests/eulen/knowledge/test_evaluation.py`, beside the judge it measures.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx2
import pytest

from eulen.accounts.events.activity import (
    DEVELOPMENT_ACTIVITIES,
    Activity,
    ActivityMisattributedError,
)
from eulen.accounts.events.tinybird import CostEvent, CostLedgerStream, TokenMeasure
from eulen.accounts.ledger import Purpose
from eulen.accounts.pricing.catalog import default_catalog
from eulen.accounts.pricing.meter import Meter
from tests.conftest import REPOSITORY_ROOT
from tools.spend import DevelopmentSpend, Usage

API_URL = "https://api.tinybird.example"
TOKEN = "p.test-token"
DATASOURCE = "eulen_cost_ledger"

CHAT_MODEL = "deepseek-ai/DeepSeek-V4-Flash-0731"
METER = Meter(default_catalog(), provider="deepinfra", service_tier="standard")
"""The deployment's catalog, which prices the offline recorder and the settle path alike."""


def stream(transport: httpx2.MockTransport, *, configured: bool = True) -> CostLedgerStream:
    return CostLedgerStream(
        httpx2.AsyncClient(transport=transport),
        api_url=API_URL if configured else None,
        token=TOKEN if configured else None,
        datasource=DATASOURCE,
    )


def capturing() -> tuple[httpx2.MockTransport, list[str]]:
    """A transport that records every appended body."""
    bodies: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        bodies.append(request.content.decode("utf-8"))
        return httpx2.Response(202, json={"successful_rows": 1})

    return httpx2.MockTransport(respond), bodies


# ------------------------------------------------ 1. the enum is closed and complete ---


GROUP_D_ROW = re.compile(r"^\|\s*[^|]+\|\s*`(?P<activity>[a-z0-9_]+)`\s*\|", re.MULTILINE)
"""One row of §18.9's Group D table, whose second column is the `activity` value.

Parsed out of the architecture document rather than restated here, because the plan's
acceptance criterion is explicit that the enum is "asserted against §18.9's register rather
than against a copy of it" — and a copy is precisely what would keep passing after the
register gained a ninth activity.
"""


def group_d_activities() -> set[str]:
    """The nine `activity` values §18.9's Group D table names.

    The table's own header cell is literally `` `activity` ``, so it matches the row
    pattern and is dropped by name — the alternative is a pattern that has to know the
    header is the first line, which breaks the moment the table gains a caption.
    """
    architecture = (REPOSITORY_ROOT / "EULEN_BACKEND_ARCHITECTURE.md").read_text(encoding="utf-8")
    start = architecture.index("**Group D — development, evaluation and calibration spend**")
    end = architecture.index("**Group E — structurally unbilled populations**", start)
    found = {match.group("activity") for match in GROUP_D_ROW.finditer(architecture[start:end])}
    return found - {"activity"}


def test_the_enum_covers_group_d_exactly_plus_product() -> None:
    """§32.72's shape: Group D's nine activities, plus the value every request carries."""
    register = group_d_activities()

    assert len(register) == 9, register
    assert {activity.value for activity in DEVELOPMENT_ACTIVITIES} == register
    assert {activity.value for activity in Activity} == register | {"product"}


def test_product_is_not_a_development_activity() -> None:
    """The two halves of the dimension never overlap.

    §18.9's register is only summable "one `GROUP BY` apart" if the product's own value is
    outside the development set — otherwise a total over Group D would include the product.
    """
    assert Activity.PRODUCT not in DEVELOPMENT_ACTIVITIES


# ------------------------------- 2. a student's turn can carry no other value ----------


def test_a_student_attributed_row_cannot_carry_a_development_activity() -> None:
    """§32.72's acceptance criterion, enforced where every row passes rather than at three
    call sites that could each forget it."""
    with pytest.raises(ActivityMisattributedError):
        CostEvent(
            occurred_at=datetime(2026, 9, 6, tzinfo=UTC),
            purpose=Purpose.CHAT.value,
            activity=Activity.LOAD_TEST,
            user_id="11111111-1111-1111-1111-111111111111",
            reservation_id="22222222-2222-2222-2222-222222222222",
            action="low_reasoning_message",
            measure=TokenMeasure(
                input_tokens=800,
                cached_input_tokens=0,
                output_tokens=700,
            ),
            real_cost_usd=Decimal("0.00019"),
        )


def test_a_student_attributed_row_carries_product_by_default() -> None:
    """The default is safe in the one direction that matters: a call that forgets to say
    is counted as product cost, which overstates the product rather than understating it."""
    row = CostEvent(
        occurred_at=datetime(2026, 9, 6, tzinfo=UTC),
        purpose=Purpose.CHAT.value,
        user_id="11111111-1111-1111-1111-111111111111",
        reservation_id="22222222-2222-2222-2222-222222222222",
        action="low_reasoning_message",
        measure=TokenMeasure(
            input_tokens=800,
            cached_input_tokens=0,
            output_tokens=700,
        ),
        real_cost_usd=Decimal("0.00019"),
    )

    assert row.activity is Activity.PRODUCT
    assert row.as_row()["activity"] == "product"


def test_the_development_recorder_refuses_to_write_product() -> None:
    """The other direction of the same mistake.

    A recorder that could write `product` would let an experiment's spend hide inside the
    product's, which is the one direction §18.9's register cannot be corrected in.
    """
    transport, _ = capturing()
    with pytest.raises(ActivityMisattributedError):
        DevelopmentSpend(stream(transport), METER, model=CHAT_MODEL, activity=Activity.PRODUCT)


def test_a_platform_row_may_carry_a_development_activity() -> None:
    """A Group D activity has no student, which is exactly what makes it recordable."""
    row = CostEvent(
        occurred_at=datetime(2026, 9, 6, tzinfo=UTC),
        purpose=Purpose.CHAT.value,
        activity=Activity.OCR_BAKEOFF,
        measure=TokenMeasure(
            input_tokens=1_000,
            cached_input_tokens=0,
            output_tokens=200,
        ),
        real_cost_usd=Decimal("0.000116"),
    )

    assert row.as_row()["activity"] == "ocr_bakeoff"
    assert row.as_row()["user_id"] is None


# ---------------------------------------- 3. each activity is independently summable ---


def totals_transport(rows: list[dict[str, object]]) -> httpx2.MockTransport:
    """A Tinybird SQL endpoint answering with `rows`."""

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"data": rows})

    return httpx2.MockTransport(respond)


async def test_every_activity_is_summable_on_its_own_over_a_seeded_stream() -> None:
    """§18.9's register, as a number rather than an inventory — across both cost shapes.

    The OCR bake-off is the row that matters here. It is billed per **page**, not per token,
    and before the ledger could represent a vendor call its register line was a zero that
    meant "never recorded" and read as "free" — against the item §18.9 Group C names the
    largest single line on the whole register.
    """
    seeded = [
        {
            "activity": "product",
            "model_calls": 1_200,
            "input_tokens": 960_000,
            "cached_input_tokens": 120_000,
            "output_tokens": 840_000,
            "vendor_calls": 340,
            "vendor_units": 340,
            "unpriced_vendor_units": 0,
            "real_cost_usd": "0.2355",
        },
        {
            "activity": "ocr_bakeoff",
            "model_calls": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "vendor_calls": 86,
            "vendor_units": 1_204,
            "unpriced_vendor_units": 0,
            "real_cost_usd": "12.0400",
        },
        {
            "activity": "load_test",
            "model_calls": 128,
            "input_tokens": 3_072_000,
            "cached_input_tokens": 0,
            "output_tokens": 16_384,
            "vendor_calls": 0,
            "vendor_units": 0,
            "unpriced_vendor_units": 0,
            "real_cost_usd": "0.2487",
        },
    ]

    totals = await stream(totals_transport(seeded)).activity_totals(
        since=date(2026, 8, 6), until=date(2026, 9, 6)
    )
    assert totals is not None
    by_activity = {total.activity: total for total in totals.classified}

    bakeoff = by_activity[Activity.OCR_BAKEOFF]
    # 1,204 pages at Azure S0's published $10 per 1,000 — a dollar figure where there used
    # to be a zero, and one a reader can check against the vendor's own price.
    assert bakeoff.real_cost_usd == Decimal("12.0400")
    assert (bakeoff.vendor_calls, bakeoff.vendor_units) == (86, 1_204)
    assert bakeoff.model_calls == 0 and bakeoff.input_tokens == 0
    assert bakeoff.fully_priced

    # `calls` spans both shapes; the measures beneath it do not mix.
    assert by_activity[Activity.PRODUCT].calls == 1_540
    assert by_activity[Activity.LOAD_TEST].calls == 128
    assert by_activity[Activity.LOAD_TEST].real_cost_usd == Decimal("0.2487")
    # Product, vendor and development cost summable together, on one stream.
    assert sum(total.real_cost_usd for total in totals.classified) == Decimal("12.5242")


async def test_unpriced_vendor_units_are_reported_beside_the_dollar_total() -> None:
    """A `$0.00` that means "nobody configured this price" must not read as "free".

    This is the defect the whole vendor-cost shape exists to remove, so the register has to
    be able to state it: `real_cost_usd` omits exactly the unpriced units, and the activity
    says so on its own row rather than leaving a reader to infer it.
    """
    totals = await stream(
        totals_transport(
            [
                {
                    "activity": "web_search_evaluation",
                    "model_calls": 0,
                    "vendor_calls": 400,
                    "vendor_units": 400,
                    "unpriced_vendor_units": 400,
                    "real_cost_usd": "0",
                }
            ]
        )
    ).activity_totals(since=date(2026, 9, 1), until=date(2026, 9, 6))

    assert totals is not None
    (measured,) = totals.classified
    assert measured.real_cost_usd == Decimal(0)
    assert measured.unpriced_vendor_units == 400
    assert not measured.fully_priced


async def test_historical_token_rows_still_count_as_model_calls() -> None:
    """Rows written before `cost_kind` existed were all model calls, and stay that way.

    Tinybird backfills a new String column with the empty string, so a predicate that only
    accepted `'model_call'` would silently drop every row the ledger recorded before this
    shipped — turning a schema addition into a hole in the history it was meant to extend.
    """
    captured: dict[str, object] = {}

    def respond(request: httpx2.Request) -> httpx2.Response:
        captured["query"] = request.url.params.get("q")
        return httpx2.Response(200, json={"data": []})

    await stream(httpx2.MockTransport(respond)).activity_totals(
        since=date(2026, 9, 1), until=date(2026, 9, 6)
    )

    assert "cost_kind = ''" in str(captured["query"])


async def test_a_transcription_call_is_counted_because_its_dollars_are() -> None:
    """A speech call is on the provider's key as surely as a token call is.

    `real_cost_usd` sums every row, so an activity that transcribed audio reported dollars
    for calls its `calls` count did not include — a register line whose total and whose
    volume disagreed, with the shape responsible invisible in both. `audio_seconds` is the
    measure that makes the count readable, on the same rule a vendor call carries
    `vendor_units`.
    """
    totals = await stream(
        totals_transport(
            [
                {
                    "activity": "product",
                    "model_calls": 3,
                    "transcription_calls": 2,
                    "audio_seconds": 84,
                    "vendor_calls": 1,
                    "real_cost_usd": "0.0410",
                }
            ]
        )
    ).activity_totals(since=date(2026, 9, 1), until=date(2026, 9, 6))

    assert totals is not None
    (measured,) = totals.classified
    assert measured.calls == 6
    assert (measured.model_calls, measured.transcription_calls, measured.vendor_calls) == (3, 2, 1)
    assert measured.audio_seconds == 84


async def test_an_unrecognised_activity_is_reported_not_folded_into_a_known_one() -> None:
    """A row this build cannot name is neither coerced nor dropped.

    Coercing it into `product` would silently move somebody else's spend into the product's
    column, which is the failure the closed enum exists to prevent. Dropping it is the other
    error and the subtler one: the register's total then understated the window by exactly
    that row while every line of it still read as correct.
    """
    totals = await stream(
        totals_transport(
            [
                {"activity": "product", "model_calls": 1, "real_cost_usd": "0.1"},
                {"activity": "some_future_experiment", "model_calls": 9, "real_cost_usd": "9.9"},
            ]
        )
    ).activity_totals(since=date(2026, 9, 1), until=date(2026, 9, 6))

    assert totals is not None
    assert [total.activity for total in totals.classified] == [Activity.PRODUCT]
    assert totals.classified[0].real_cost_usd == Decimal("0.1")
    (unnamed,) = totals.unclassified
    assert (unnamed.activity, unnamed.calls, unnamed.real_cost_usd) == (
        "some_future_experiment",
        9,
        Decimal("9.9"),
    )


async def test_a_row_from_before_the_dimension_existed_is_reported_as_unclassified() -> None:
    """The empty name is not an unknown activity — it is the population that predates the
    dimension.

    Tinybird backfills a new String column with `""`, which is the shape `model_totals`
    already reports as an empty model name. Every row the ledger recorded before `activity`
    reached the datasource carries it, so dropping those rows discarded a whole stretch of
    history from the register rather than one experiment's spend — and the two populations
    stay distinguishable only because the raw value is carried rather than a label invented
    for it.
    """
    totals = await stream(
        totals_transport(
            [
                {"activity": "", "model_calls": 4_000, "real_cost_usd": "1.25"},
                {"activity": "product", "model_calls": 1, "real_cost_usd": "0.1"},
            ]
        )
    ).activity_totals(since=date(2026, 8, 1), until=date(2026, 9, 1))

    assert totals is not None
    assert [total.activity for total in totals.classified] == [Activity.PRODUCT]
    (historical,) = totals.unclassified
    assert historical.activity == ""
    assert (historical.calls, historical.real_cost_usd) == (4_000, Decimal("1.25"))


async def test_the_register_total_is_the_sum_of_what_it_can_name_and_what_it_cannot() -> None:
    """Nothing is dropped and nothing is double-counted, so the window adds up.

    The dollars are on the provider's key whichever activity wrote them, so the register's
    total has to equal the sum of every row the query returned — including the ones it has
    no line for. That equality is the property the unclassified tuple exists to restore.
    """
    totals = await stream(
        totals_transport(
            [
                {"activity": "product", "model_calls": 10, "real_cost_usd": "0.5"},
                {"activity": "load_test", "model_calls": 5, "real_cost_usd": "0.25"},
                {"activity": "", "model_calls": 7, "real_cost_usd": "0.125"},
                {"activity": "ocr_bakeoff", "vendor_calls": 2, "real_cost_usd": "0.0625"},
            ]
        )
    ).activity_totals(since=date(2026, 9, 1), until=date(2026, 9, 6))

    assert totals is not None
    every = [row.real_cost_usd for row in totals.classified] + [
        row.real_cost_usd for row in totals.unclassified
    ]
    assert sum(every, Decimal(0)) == Decimal("0.9375")
    assert len(every) == 4


async def test_an_unconfigured_stream_reports_no_measurement_rather_than_zero() -> None:
    """ "No measurement" and "no spend" are different facts (§32.44)."""
    transport, _ = capturing()

    assert (
        await stream(transport, configured=False).activity_totals(
            since=date(2026, 9, 1), until=date(2026, 9, 6)
        )
        is None
    )


# ------------------------------------------- 4. one row shape, whichever path wrote it ---


async def test_the_offline_recorder_and_the_in_application_path_write_the_same_shape() -> None:
    """§32.72: "Both produce identical rows; only the caller differs."

    Compared as **key sets and types**, not as values — the two paths necessarily differ in
    `activity`, and the point of the criterion is that a reader of the datasource cannot
    tell which wrote a row from its shape.
    """
    transport, bodies = capturing()
    recorder = DevelopmentSpend(
        stream(transport), METER, model=CHAT_MODEL, activity=Activity.DSPY_COMPILATION
    )
    await recorder.record(Usage(input_tokens=1_000, output_tokens=250))
    price = METER.model_price(CHAT_MODEL, datetime.now(UTC))

    in_application = CostEvent(
        occurred_at=datetime(2026, 9, 6, tzinfo=UTC),
        purpose=Purpose.CHAT.value,
        measure=TokenMeasure(
            input_tokens=1_000,
            cached_input_tokens=0,
            output_tokens=250,
        ),
        real_cost_usd=price.cost_usd(input_tokens=1_000, cached_input_tokens=0, output_tokens=250),
        provider="deepinfra",
        model=CHAT_MODEL,
        price_version=price.version,
    )

    offline_row = json.loads(bodies[0])
    application_row = in_application.as_row()

    assert offline_row.keys() == application_row.keys()
    assert {key: type(value) for key, value in offline_row.items()} == {
        key: type(value) for key, value in application_row.items()
    }
    # And the offline row is a Group D row: no student, no reservation, no metered action.
    assert offline_row["user_id"] is None
    assert offline_row["reservation_id"] is None
    assert offline_row["action"] is None
    assert offline_row["activity"] == "dspy_compilation"


async def test_the_offline_recorder_prices_with_the_settle_paths_own_rates() -> None:
    """ "Product and development cost are one `GROUP BY` apart" is only true if both are
    priced identically."""
    transport, bodies = capturing()
    recorder = DevelopmentSpend(
        stream(transport), METER, model=CHAT_MODEL, activity=Activity.WEB_SEARCH_EVALUATION
    )
    await recorder.record(Usage(input_tokens=800, cached_input_tokens=0, output_tokens=700))

    expected = METER.model_price(CHAT_MODEL, datetime.now(UTC)).cost_usd(
        input_tokens=800, cached_input_tokens=0, output_tokens=700
    )

    assert json.loads(bodies[0])["real_cost_usd"] == str(expected)
    assert recorder.cost_usd == expected


# ---------------------------- 5. an unconfigured sink skips without failing the activity ---


async def test_an_unconfigured_sink_skips_the_append_without_failing_the_run() -> None:
    """Exactly as it does for product spend (§32.44).

    An offline experiment must not fail because an analytics endpoint is absent — and its
    own run report still carries the total, which is §32.72's obligation for any activity
    run before the mechanism was reachable.
    """
    transport, bodies = capturing()
    recorder = DevelopmentSpend(
        stream(transport, configured=False), METER, model=CHAT_MODEL, activity=Activity.LOAD_TEST
    )

    assert await recorder.record(Usage(input_tokens=10, output_tokens=5)) is False
    assert bodies == []
    assert recorder.report()["recorded_to_stream"] is False
    assert recorder.report()["input_tokens"] == 10


async def test_an_unreachable_sink_is_swallowed_and_the_total_still_stands() -> None:
    """A failed append costs a gap in an aggregate, never the work being measured."""

    def refuse(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500)

    recorder = DevelopmentSpend(
        stream(httpx2.MockTransport(refuse)),
        METER,
        model=CHAT_MODEL,
        activity=Activity.PAPER_RETRIEVAL_COMPARISON,
    )

    assert await recorder.record(Usage(input_tokens=10, output_tokens=5)) is False
    assert recorder.calls == 1
    assert recorder._total.input_tokens == 10


async def test_an_empty_usage_block_records_nothing() -> None:
    """A call the provider reported no usage for is not a call to file a zero-cost row
    against — §12's own standard is that these counts are measurements."""
    transport, bodies = capturing()
    recorder = DevelopmentSpend(
        stream(transport), METER, model=CHAT_MODEL, activity=Activity.LOAD_TEST
    )

    assert await recorder.record(Usage()) is False
    assert bodies == []
    assert recorder.calls == 0


# ------------------------------------------------------- the migration-free property ---


def test_the_dimension_reaches_no_postgres_column() -> None:
    """§32.72: "`credit_ledger` is untouched... adding it needs no database migration."

    Asserted against the **mapped schema** rather than against the migration sources,
    because the schema is what the claim is about: Group D spend has no student, no metered
    action and no bucket, so it never reaches Postgres — and a column named `activity`
    anywhere in it would be schema for rows that cannot exist.
    """
    import importlib
    import pkgutil

    import eulen
    from eulen.data.base import Base

    # Every application module, so `Base.metadata` is the complete schema rather than
    # whatever this test happened to pull in — `tests/eulen/test_package_layout.py` walks
    # the tree the same way and for the same reason.
    for module in pkgutil.walk_packages(eulen.__path__, f"{eulen.__name__}."):
        if ".migrations" not in module.name:
            importlib.import_module(module.name)

    offenders = [
        f"{table}.{column.name}"
        for table, definition in Base.metadata.tables.items()
        for column in definition.columns
        if column.name == "activity"
    ]

    assert not offenders, offenders


def test_the_purpose_enum_gained_no_group_d_member() -> None:
    """§32.72's first reason for a dimension rather than more purposes.

    "`purpose` is a native Postgres enum on `generations.purpose`, and a Group D activity
    creates no generation row. Extending it would mean an `ALTER TYPE` migration adding
    values to a column those values can never appear in."
    """
    assert {purpose.value for purpose in Purpose}.isdisjoint(
        activity.value for activity in DEVELOPMENT_ACTIVITIES
    )
