from eulen_economics.buckets import Pool, OverageLedger, TokenBucket, make_account


def test_bucket_starts_full():
    b = TokenBucket(capacity=100.0, window_seconds=3600.0)
    assert b.balance == 100.0


def test_bucket_debit_reduces_balance():
    b = TokenBucket(capacity=100.0, window_seconds=3600.0)
    b.can_afford(10.0)
    b.debit(10.0)
    assert b.balance == 90.0


def test_bucket_refill_is_continuous_and_capped_at_capacity():
    b = TokenBucket(capacity=100.0, window_seconds=100.0)  # 1 credit/sec
    b.debit(100.0)
    assert b.balance == 0.0
    b.refill(now=50.0)
    assert b.balance == 50.0
    b.refill(now=1000.0)  # far past full refill
    assert b.balance == 100.0  # capped, never exceeds capacity


def test_overage_ledger_top_up_and_debit():
    ledger = OverageLedger()
    assert not ledger.can_afford(1.0)
    ledger.top_up(5.0)
    assert ledger.can_afford(5.0)
    ledger.debit(5.0)
    assert not ledger.can_afford(0.001)


def test_overage_ledger_rejects_negative_topup():
    ledger = OverageLedger()
    try:
        ledger.top_up(-1.0)
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_account_most_restrictive_wins():
    # 5h bucket smaller than 5d bucket -- 5h should bind first.
    account = make_account(bucket_5h_credits=10.0, bucket_5d_credits=1000.0)
    result = account.try_spend(now=0.0, cost=15.0)
    assert result.allowed is False
    assert result.binding_window == "5h"


def test_account_falls_back_to_overage_when_both_buckets_exhausted():
    account = make_account(bucket_5h_credits=5.0, bucket_5d_credits=5.0)
    account.overage.top_up(100.0)
    first = account.try_spend(now=0.0, cost=5.0)
    assert first.allowed and first.source == "rolling_window"
    second = account.try_spend(now=0.0, cost=1.0)
    assert second.allowed and second.source == "overage"


def test_account_blocks_when_no_overage_available():
    account = make_account(bucket_5h_credits=5.0, bucket_5d_credits=5.0)
    account.try_spend(now=0.0, cost=5.0)
    result = account.try_spend(now=0.0, cost=1.0)
    assert result.allowed is False


def test_account_refills_both_buckets_independently_over_time():
    account = make_account(bucket_5h_credits=100.0, bucket_5d_credits=1000.0)
    account.try_spend(now=0.0, cost=100.0)  # exhaust the 5h bucket
    assert account.general.bucket_5h.balance == 0.0
    # Halfway through the 5h window, roughly half should have refilled.
    half_window = 5 * 3600.0 / 2
    account.general.bucket_5h.refill(half_window)
    assert 40.0 < account.general.bucket_5h.balance < 60.0


# ---------------------------------------------------------------------------
# The separate web-search pool (EULEN_BACKEND_ARCHITECTURE.md Sec 18.2)
# ---------------------------------------------------------------------------


def test_the_two_pools_are_independent_budgets():
    # The whole point of Sec 18.2: a student out of web search is not out of
    # messages, and vice versa.
    account = make_account(
        bucket_5h_credits=100.0,
        bucket_5d_credits=100.0,
        web_search_5h_credits=32.0,
        web_search_5d_credits=32.0,
    )
    exhausted = account.try_spend(now=0.0, cost=32.0, pool=Pool.WEB_SEARCH)
    assert exhausted.allowed and exhausted.source == "rolling_window"

    blocked = account.try_spend(now=0.0, cost=32.0, pool=Pool.WEB_SEARCH)
    assert blocked.allowed is False
    assert blocked.pool is Pool.WEB_SEARCH

    # ... and the general pool is untouched by any of that.
    still_fine = account.try_spend(now=0.0, cost=100.0, pool=Pool.GENERAL)
    assert still_fine.allowed and still_fine.source == "rolling_window"


def test_general_spend_never_debits_the_web_search_pool():
    account = make_account(
        bucket_5h_credits=100.0,
        bucket_5d_credits=100.0,
        web_search_5h_credits=64.0,
        web_search_5d_credits=64.0,
    )
    account.try_spend(now=0.0, cost=100.0, pool=Pool.GENERAL)
    assert account.web_search.bucket_5h.balance == 64.0
    assert account.web_search.bucket_5d.balance == 64.0


def test_web_search_falls_back_to_the_shared_overage_ledger():
    # Sec 18.7's overage ledger is one balance, not one per pool.
    account = make_account(
        bucket_5h_credits=100.0,
        bucket_5d_credits=100.0,
        web_search_5h_credits=0.0,
        web_search_5d_credits=0.0,
    )
    account.overage.top_up(50.0)
    result = account.try_spend(now=0.0, cost=32.0, pool=Pool.WEB_SEARCH)
    assert result.allowed and result.source == "overage"
    assert account.overage.balance == 18.0


def test_web_search_capacity_defaults_to_zero_rather_than_to_the_general_pool():
    # A default that silently granted an allowance nobody configured would be
    # the invented number Sec 33.2 item 8 says does not exist yet.
    account = make_account(bucket_5h_credits=100.0, bucket_5d_credits=100.0)
    assert account.web_search.bucket_5h.capacity == 0.0
    result = account.try_spend(now=0.0, cost=1.0, pool=Pool.WEB_SEARCH)
    assert result.allowed is False


def test_the_web_search_pool_refills_on_the_same_windows():
    account = make_account(
        bucket_5h_credits=0.0,
        bucket_5d_credits=0.0,
        web_search_5h_credits=100.0,
        web_search_5d_credits=1000.0,
    )
    account.try_spend(now=0.0, cost=100.0, pool=Pool.WEB_SEARCH)
    assert account.web_search.bucket_5h.balance == 0.0
    account.web_search.refill(5 * 3600.0 / 2)
    assert 40.0 < account.web_search.bucket_5h.balance < 60.0
