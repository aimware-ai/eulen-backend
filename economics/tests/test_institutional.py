import math

from eulen_economics.institutional import scenario_institutional_discount_sweep
from eulen_economics.providers import default_config


def test_zero_discount_matches_retail_price():
    config = default_config()
    sweep = scenario_institutional_discount_sweep(config, "mach", discount_fractions=[0.0, 0.30])
    zero = next(r for r in sweep.results_by_discount if r.discount_fraction == 0.0)
    assert math.isclose(zero.effective_monthly_price_usd, config.tiers["mach"].monthly_price_usd)


def test_margin_decreases_monotonically_as_discount_increases():
    config = default_config()
    discounts = [0.0, 0.10, 0.20, 0.30, 0.40, 0.50]
    sweep = scenario_institutional_discount_sweep(config, "mach", discount_fractions=discounts)
    margins = [r.simulation.implied_margin for r in sweep.results_by_discount]
    assert margins == sorted(margins, reverse=True)


def test_max_defensible_discount_clears_the_floor():
    config = default_config()
    discounts = [0.0, 0.10, 0.20, 0.30, 0.40, 0.50, 0.60]
    sweep = scenario_institutional_discount_sweep(
        config, "mach", discount_fractions=discounts, margin_floor=0.50
    )
    assert sweep.max_defensible_discount is not None
    matching = next(
        r for r in sweep.results_by_discount if r.discount_fraction == sweep.max_defensible_discount
    )
    assert matching.simulation.implied_margin >= 0.50
    # Every discount larger than the max defensible one must fail the floor.
    for r in sweep.results_by_discount:
        if r.discount_fraction > sweep.max_defensible_discount:
            assert r.simulation.implied_margin < 0.50


def test_unreachable_floor_yields_no_defensible_discount():
    config = default_config()
    sweep = scenario_institutional_discount_sweep(
        config, "mach", discount_fractions=[0.0, 0.10], margin_floor=0.999
    )
    assert sweep.max_defensible_discount is None


def test_effective_price_scales_with_discount_fraction():
    config = default_config()
    sweep = scenario_institutional_discount_sweep(config, "escape", discount_fractions=[0.25])
    r = sweep.results_by_discount[0]
    expected_price = config.tiers["escape"].monthly_price_usd * 0.75
    assert math.isclose(r.effective_monthly_price_usd, expected_price)
