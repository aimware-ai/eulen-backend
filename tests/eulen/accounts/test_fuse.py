"""The company-wide spend fuse (§18.9, `eulen.accounts.fuse`).

A student's own spend is bounded by their windows; the fuse bounds what no window pays for.
What is pinned: it counts exactly, per account and per UTC day; it warns at half and
four-fifths and trips at the ceiling, each logged once by the write that crossed it; a
tripped account is closed until the day turns; an account nothing bills under is a boot
failure; and a broker that cannot be reached leaves it open rather than closing the product.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from config import Environment, load_settings
from eulen.accounts.fuse import SpendFuse, UnknownSpendAccountError, micros
from eulen.data.redis import RedisConnection

pytestmark = pytest.mark.usefixtures("redis")

NOW = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)


def _fuse(redis: RedisConnection, ceiling: str = "10") -> tuple[SpendFuse, str]:
    """A fuse over a fresh account name, so runs never share a counter."""
    account = f"test-{uuid.uuid4().hex[:12]}"
    return (
        SpendFuse(redis, {account: Decimal(ceiling)}, accounts=frozenset({account})),
        account,
    )


def _levels(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "eulen.accounts.fuse"
    ]


def test_a_ceiling_is_counted_in_whole_micro_dollars_rounded_up() -> None:
    assert micros(Decimal("0.0000001")) == 1
    assert micros(Decimal("1.5")) == 1_500_000


async def test_an_account_trips_at_its_ceiling_and_warns_on_the_way(
    redis: RedisConnection, caplog: pytest.LogCaptureFixture
) -> None:
    fuse, account = _fuse(redis)
    with caplog.at_level(logging.INFO):
        await fuse.spend(account, Decimal("4"), NOW)
        assert _levels(caplog) == []
        assert not await fuse.closed(account, NOW)

        await fuse.spend(account, Decimal("2"), NOW)  # 6 of 10: half crossed
        await fuse.spend(account, Decimal("2.5"), NOW)  # 8.5: four-fifths crossed
        assert not await fuse.closed(account, NOW)

        await fuse.spend(account, Decimal("1.5"), NOW)  # 10: the ceiling
        assert await fuse.closed(account, NOW)

        await fuse.spend(account, Decimal("1"), NOW)  # past it: nothing logged twice

    assert [level for level, _ in _levels(caplog)] == [
        logging.WARNING,
        logging.ERROR,
        logging.ERROR,
    ]
    assert "tripped" in _levels(caplog)[-1][1]


async def test_a_tripped_account_opens_again_when_the_utc_day_turns(
    redis: RedisConnection,
) -> None:
    fuse, account = _fuse(redis, ceiling="1")
    await fuse.spend(account, Decimal("5"), NOW)

    assert await fuse.closed(account, NOW)
    assert not await fuse.closed(account, NOW + timedelta(days=1))


async def test_accounts_are_counted_apart(redis: RedisConnection) -> None:
    one, first = _fuse(redis, ceiling="1")
    second = f"test-{uuid.uuid4().hex[:12]}"
    both = SpendFuse(
        redis,
        {first: Decimal(1), second: Decimal(1)},
        accounts=frozenset({first, second}),
    )
    await one.spend(first, Decimal("2"), NOW)

    assert await both.closed(first, NOW)
    assert not await both.closed(second, NOW)


async def test_an_account_with_no_ceiling_is_counted_and_never_closed(
    redis: RedisConnection,
) -> None:
    account = f"test-{uuid.uuid4().hex[:12]}"
    fuse = SpendFuse(redis, {}, accounts=frozenset({account}))

    await fuse.spend(account, Decimal("1000"), NOW)

    assert not await fuse.closed(account, NOW)


def test_a_ceiling_for_an_account_nothing_bills_under_is_a_boot_failure(
    redis: RedisConnection,
) -> None:
    with pytest.raises(UnknownSpendAccountError, match="firecrwal"):
        SpendFuse(redis, {"firecrwal": Decimal(1)}, accounts=frozenset({"firecrawl", "deepseek"}))


async def test_without_a_broker_the_fuse_fails_open() -> None:
    """The pacing gate makes the same trade (§21.4): the vendor-side limits hold when this
    layer cannot, and a broker outage is not a reason for the product to stop."""
    unconfigured = RedisConnection(
        load_settings(Environment.TEST).model_copy(update={"redis_url": None})
    )
    fuse = SpendFuse(unconfigured, {"brave": Decimal("0.01")}, accounts=frozenset({"brave"}))

    await fuse.spend("brave", Decimal(5), NOW)

    assert not await fuse.closed("brave", NOW)


def test_the_decided_ceilings_name_only_accounts_the_product_bills_under() -> None:
    """Every default is a real billing account: a vendor, the inference provider, or the
    model gateway."""
    from eulen.accounts.pricing.vendors import Vendor

    settings = load_settings(Environment.TEST)
    known = {vendor.value for vendor in Vendor} | {
        settings.inference_provider,
        settings.model_gateway_provider,
    }

    assert set(settings.spend_ceilings_usd) <= known
    assert all(ceiling > 0 for ceiling in settings.spend_ceilings_usd.values())
