"""The tier matrix, computed dormancy, and the capacities behind them (§10.2, §19.5,
§32.58).

These are the rules every later phase gates on, so they are asserted against the matrix
itself rather than through a route. A test that reached them through HTTP would prove the
route works and leave the rule — which is the thing that must not drift — unchecked.
"""

from __future__ import annotations

import uuid

import pytest

from config import Environment, load_settings
from eulen.accounts.entitlements import (
    MATRIX,
    DashboardAccess,
    DeepResearchAccess,
    QueuePriority,
    ReasoningCeiling,
    SkillAccess,
    WriterAccess,
    capacities_for,
    effective_tier,
    entitlements_for,
    is_dormant,
    permits,
)
from eulen.accounts.metering import Action, Pool, Window
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier

ENTITLED = (
    SubscriptionStatus.ACTIVE,
    SubscriptionStatus.PAST_DUE,
    SubscriptionStatus.INSTITUTIONAL,
)


def subscription(tier: Tier, status: SubscriptionStatus) -> Subscription:
    """A plan row, unattached to any session."""
    return Subscription(user_id=uuid.uuid4(), tier=tier, status=status)


# ------------------------------------------------------------------- the ladder ---


def test_tiers_are_compared_by_rank_not_alphabetically() -> None:
    """`Tier` is a `StrEnum`, so `<` compares strings — and alphabetically Escape sorts
    below Idle. `rank` and `at_least` are the only correct comparison, and this asserts
    the ladder they encode is the one §19.2 describes."""
    assert Tier.IDLE.rank < Tier.MACH.rank < Tier.ESCAPE.rank
    assert Tier.ESCAPE.at_least(Tier.MACH)
    assert Tier.MACH.at_least(Tier.MACH)
    assert not Tier.IDLE.at_least(Tier.MACH)

    # The trap this exists to avoid, stated as an assertion: the inherited string
    # comparison disagrees with the ladder, so nothing may use it.
    assert Tier.ESCAPE < Tier.IDLE


# -------------------------------------------------------------- the tier matrix ---


def test_the_matrix_covers_every_tier() -> None:
    assert set(MATRIX) == set(Tier)


@pytest.mark.parametrize("tier", list(Tier))
def test_grounded_retrieval_is_universal(tier: Tier) -> None:
    """§10.1: baseline grounded retrieval is universal across every tier, including
    Idle, and cannot be tier-gated — it is core to Eulen being an academically-grounded
    assistant rather than a generic chatbot."""
    assert MATRIX[tier].grounded_retrieval is True


@pytest.mark.parametrize("tier", list(Tier))
def test_export_and_reference_import_are_included_on_every_tier(tier: Tier) -> None:
    """`EULEN_UX_BLUEPRINT.md` §13.3: export is full parity, every tier."""
    assert MATRIX[tier].export is True
    assert MATRIX[tier].reference_manager_import is True


def test_the_matrix_matches_the_blueprint_row_by_row() -> None:
    """`EULEN_UX_BLUEPRINT.md` §10.2, transcribed and asserted.

    Written out per tier rather than as a loop over properties: the point of the table
    is the specific values, and a test that derived them from the same source it checks
    would assert nothing.
    """
    idle = MATRIX[Tier.IDLE]
    assert idle.reasoning_ceiling is ReasoningCeiling.MEDIUM
    assert idle.queue_priority is QueuePriority.STANDARD
    assert idle.deep_research is DeepResearchAccess.NONE
    assert idle.council is False
    assert idle.agent_tasks is False
    assert idle.scheduled_tasks is False
    assert idle.study_groups is False
    assert idle.study_group_membership is False
    assert idle.weekly_recap is False
    assert idle.dashboard is DashboardAccess.NONE
    assert idle.skills is SkillAccess.PLATFORM
    assert idle.writer is WriterAccess.DOCUMENT

    mach = MATRIX[Tier.MACH]
    assert mach.reasoning_ceiling is ReasoningCeiling.HIGH
    assert mach.queue_priority is QueuePriority.PRIORITY
    assert mach.deep_research is DeepResearchAccess.LIMITED
    assert mach.council is False
    assert mach.agent_tasks is False
    assert mach.scheduled_tasks is False
    assert mach.study_groups is False
    # §32.55 (founder, 2026-08-21): Mach joins by invite without being able to create.
    assert mach.study_group_membership is True
    assert mach.weekly_recap is True
    assert mach.dashboard is DashboardAccess.BASIC
    assert mach.skills is SkillAccess.AGENT_CREATED
    assert mach.writer is WriterAccess.STRUCTURED

    escape = MATRIX[Tier.ESCAPE]
    assert escape.reasoning_ceiling is ReasoningCeiling.HIGH
    assert escape.queue_priority is QueuePriority.HIGHEST
    assert escape.deep_research is DeepResearchAccess.FULL
    assert escape.council is True
    assert escape.agent_tasks is True
    assert escape.scheduled_tasks is True
    assert escape.study_groups is True
    assert escape.study_group_membership is True
    assert escape.weekly_recap is True
    assert escape.dashboard is DashboardAccess.FULL
    assert escape.skills is SkillAccess.USER_CREATED
    assert escape.writer is WriterAccess.HIGH_THROUGHPUT


def test_the_mach_deep_research_allowance_carries_no_number() -> None:
    """§33.2 item 2 defers Mach's numeric Deep Research allowance pending a Deep Research
    cost re-derived now that Elicit is removed (§10.8), and the plan places the enforcing
    number in Phase 10. `LIMITED` is a state, not a quantity — publishing an invented
    allowance would make a deferred decision look like a made one."""
    assert MATRIX[Tier.MACH].deep_research is DeepResearchAccess.LIMITED
    assert not hasattr(MATRIX[Tier.MACH], "deep_research_allowance")


# ------------------------------------------------------------- computed dormancy ---


@pytest.mark.parametrize("status", ENTITLED)
@pytest.mark.parametrize("tier", list(Tier))
def test_an_entitled_status_keeps_its_tier(tier: Tier, status: SubscriptionStatus) -> None:
    assert effective_tier(subscription(tier, status)) is tier
    assert is_dormant(subscription(tier, status)) is False


@pytest.mark.parametrize("tier", [Tier.MACH, Tier.ESCAPE])
def test_a_paused_subscription_resolves_to_idle_without_losing_its_tier(tier: Tier) -> None:
    """§19.5's graceful pause, and §32.58's rule that dormancy is computed.

    The row still says which plan the student had — that is what a resume restores — and
    only the *answer* changes.
    """
    paused = subscription(tier, SubscriptionStatus.PAUSED)
    assert effective_tier(paused) is Tier.IDLE
    assert entitlements_for(paused) is MATRIX[Tier.IDLE]
    assert is_dormant(paused) is True
    assert paused.tier is tier


def test_a_paused_idle_account_is_not_dormant() -> None:
    """Dormant means holding a tier you are not drawing on. A student who is simply on
    Idle holds nothing extra, so there is nothing for a client to say to them."""
    assert is_dormant(subscription(Tier.IDLE, SubscriptionStatus.PAUSED)) is False


def test_past_due_is_still_entitled() -> None:
    """Stripe reports `past_due` while it is still retrying a card, which is a payment in
    progress rather than one that failed. Cutting a student off mid-essay for their
    bank's timing is a punishment for something they did not do."""
    past_due = subscription(Tier.ESCAPE, SubscriptionStatus.PAST_DUE)
    assert entitlements_for(past_due).council is True
    assert is_dormant(past_due) is False


def test_an_institutional_seat_is_entitled_exactly_like_any_other_student() -> None:
    """§19.6: a seat *is* a full Mach or Escape subscription, and every entitlement in
    §18 applies to an institutional student exactly as it does to anyone else on that
    tier. There is no institutional row in the matrix, and that absence is the rule."""
    seat = subscription(Tier.ESCAPE, SubscriptionStatus.INSTITUTIONAL)
    assert entitlements_for(seat) is MATRIX[Tier.ESCAPE]


# ------------------------------------------------------------------- action gates ---


def test_deep_research_and_council_are_gated_and_everything_else_is_not() -> None:
    idle = MATRIX[Tier.IDLE]
    mach = MATRIX[Tier.MACH]
    escape = MATRIX[Tier.ESCAPE]

    assert permits(idle, Action.DEEP_RESEARCH) is False
    assert permits(mach, Action.DEEP_RESEARCH) is True
    assert permits(escape, Action.DEEP_RESEARCH) is True

    assert permits(idle, Action.COUNCIL_DELIBERATION) is False
    assert permits(mach, Action.COUNCIL_DELIBERATION) is False
    assert permits(escape, Action.COUNCIL_DELIBERATION) is True

    # §14.1: agent tasks are Escape-only, the same shape as Council (§32.55, Phase 10).
    assert permits(idle, Action.AGENT_TASK) is False
    assert permits(mach, Action.AGENT_TASK) is False
    assert permits(escape, Action.AGENT_TASK) is True

    # Every other action is available on every tier — the tiers differ in how much of
    # them a window buys, not in whether they exist (§18.1's "usage window multiplier").
    gated_actions = (Action.DEEP_RESEARCH, Action.COUNCIL_DELIBERATION, Action.AGENT_TASK)
    for tier in Tier:
        for action in Action:
            if action in gated_actions:
                continue
            assert permits(MATRIX[tier], action) is True


# -------------------------------------------------------------------- capacities ---


def test_capacities_match_the_decided_values() -> None:
    """§18.1's `[DECIDED]` general-pool capacities, and §18.2's derived web-search ones.

    Asserted against literals rather than against the settings object they come from,
    because the point of the assertion is that the numbers are these numbers — a test
    that read the same field it checks would pass after a typo changed both.
    """
    settings = load_settings(Environment.TEST)
    # Rescaled 2026-09-22 when the credit was re-pegged to measured cost. The decided fact
    # is what a window *delivers*, and that is unchanged -- these numbers are the same
    # allowances counted in a truthful unit (`eval/economics/REPORT.md` §5).
    expected = {
        Tier.IDLE: ((166, 541), (18, 61)),
        Tier.MACH: ((416, 1353), (47, 152)),
        Tier.ESCAPE: ((999, 3248), (112, 366)),
    }
    for tier, ((general_5h, general_5d), (search_5h, search_5d)) in expected.items():
        general = capacities_for(settings, tier, Pool.GENERAL)
        assert (int(general.five_hour), int(general.five_day)) == (general_5h, general_5d)

        search = capacities_for(settings, tier, Pool.WEB_SEARCH)
        assert (int(search.five_hour), int(search.five_day)) == (search_5h, search_5d)


def test_the_five_day_to_five_hour_ratio_is_the_decided_one() -> None:
    """`EULEN_UNIT_ECONOMICS.md` §10.3: 3.25x across every tier and both pools,
    deliberately widened to absorb a realistic multi-day exam-period pattern."""
    settings = load_settings(Environment.TEST)
    for tier in Tier:
        for pool in Pool:
            capacities = capacities_for(settings, tier, pool)
            ratio = capacities.five_day / capacities.five_hour
            assert 3.2 < float(ratio) < 3.3


def test_refill_rate_is_capacity_over_the_window() -> None:
    """§18.4's continuous refill — not a lump at a reset instant, which is what makes
    the structure a rolling window with zero boundary effect."""
    settings = load_settings(Environment.TEST)
    capacities = capacities_for(settings, Tier.MACH, Pool.GENERAL)
    assert capacities.refill_per_second(Window.FIVE_HOURS) == capacities.five_hour / (5 * 60 * 60)
    assert capacities.refill_per_second(Window.FIVE_DAYS) == capacities.five_day / (
        5 * 24 * 60 * 60
    )


def test_the_web_search_pool_is_smaller_than_the_general_one_on_every_tier() -> None:
    """§18.2's separate quota is a budget beside the general one, not a second copy of
    it. If they were ever equal, one of the two derivations has been wired to the wrong
    configuration field."""
    settings = load_settings(Environment.TEST)
    for tier in Tier:
        general = capacities_for(settings, tier, Pool.GENERAL)
        search = capacities_for(settings, tier, Pool.WEB_SEARCH)
        assert search.five_hour < general.five_hour
        assert search.five_day < general.five_day
