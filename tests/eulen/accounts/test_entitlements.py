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
    FREE_SESSION_ACTIONS,
    MATRIX,
    DashboardAccess,
    DeepResearchAccess,
    QueuePriority,
    ReasoningCeiling,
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
    """`rank` is the only correct comparison: that the names sort into the ladder today is an
    accident a fourth plan would break. This asserts the ladder §19.2 describes."""
    assert Tier.IDLE.rank < Tier.PLUS.rank < Tier.MAX.rank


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


@pytest.mark.parametrize("tier", list(Tier))
def test_card_sets_are_included_on_every_tier(tier: Tier) -> None:
    """§16.3: flashcards, quizzes and their schedule are on every plan, Idle included — and the
    plans comparison reads that from `GET /v1/capabilities` rather than assuming it."""
    assert MATRIX[tier].card_sets is True


def test_the_matrix_matches_the_blueprint_row_by_row() -> None:
    """`EULEN_UX_BLUEPRINT.md` §10.2, transcribed and asserted.

    Written out per tier rather than as a loop over properties: the point of the table
    is the specific values, and a test that derived them from the same source it checks
    would assert nothing.
    """
    idle = MATRIX[Tier.IDLE]
    assert idle.reasoning_ceiling is ReasoningCeiling.BELOW_HIGHEST
    assert idle.queue_priority is QueuePriority.STANDARD
    assert idle.deep_research is DeepResearchAccess.NONE
    assert idle.council is False
    assert idle.agent_tasks is False
    assert idle.scheduled_tasks is False
    assert idle.study_groups is False
    assert idle.study_group_membership is False
    assert idle.weekly_recap is False
    assert idle.exam_dates is False
    assert idle.dashboard is DashboardAccess.NONE
    assert idle.writer is WriterAccess.DOCUMENT

    plus = MATRIX[Tier.PLUS]
    assert plus.reasoning_ceiling is ReasoningCeiling.ALL
    assert plus.queue_priority is QueuePriority.PRIORITY
    assert plus.deep_research is DeepResearchAccess.LIMITED
    assert plus.council is False
    assert plus.agent_tasks is False
    assert plus.scheduled_tasks is False
    assert plus.study_groups is False
    # §32.55 (founder, 2026-08-21): Plus joins by invite without being able to create.
    assert plus.study_group_membership is True
    assert plus.weekly_recap is True
    assert plus.exam_dates is True
    assert plus.dashboard is DashboardAccess.BASIC
    assert plus.writer is WriterAccess.STRUCTURED

    # §32.130 (founder, 2026-12-22): every paid plan records exam dates; preparing for one is
    # agent work and stays Max's.
    assert MATRIX[Tier.PRO].exam_dates is True

    max_plan = MATRIX[Tier.MAX]
    assert max_plan.reasoning_ceiling is ReasoningCeiling.ALL
    assert max_plan.queue_priority is QueuePriority.HIGHEST
    assert max_plan.deep_research is DeepResearchAccess.FULL
    assert max_plan.council is True
    assert max_plan.agent_tasks is True
    assert max_plan.scheduled_tasks is True
    assert max_plan.study_groups is True
    assert max_plan.study_group_membership is True
    assert max_plan.weekly_recap is True
    assert max_plan.exam_dates is True
    assert max_plan.dashboard is DashboardAccess.FULL
    assert max_plan.writer is WriterAccess.HIGH_THROUGHPUT


def test_the_plus_deep_research_allowance_carries_no_number() -> None:
    """`LIMITED` is a state, not a quantity: the enum holds no number, so it can never
    drift from the decided one. §33.2 item 2 is now closed — the enforcing number is
    `deep_research_plus_run_cap_per_5d` = 1 in `config/base.py` (founder, 2026-09-27),
    enforced in `eulen.agent.deep_research`."""
    assert MATRIX[Tier.PLUS].deep_research is DeepResearchAccess.LIMITED
    assert not hasattr(MATRIX[Tier.PLUS], "deep_research_allowance")


# ------------------------------------------------------------- computed dormancy ---


@pytest.mark.parametrize("status", ENTITLED)
@pytest.mark.parametrize("tier", list(Tier))
def test_an_entitled_status_keeps_its_tier(tier: Tier, status: SubscriptionStatus) -> None:
    assert effective_tier(subscription(tier, status)) is tier
    assert is_dormant(subscription(tier, status)) is False


@pytest.mark.parametrize("tier", [Tier.PLUS, Tier.MAX])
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
    past_due = subscription(Tier.MAX, SubscriptionStatus.PAST_DUE)
    assert entitlements_for(past_due).council is True
    assert is_dormant(past_due) is False


def test_an_institutional_seat_is_entitled_exactly_like_any_other_student() -> None:
    """§19.6: a seat *is* a full Plus, Pro or Max subscription, and every entitlement in
    §18 applies to an institutional student exactly as it does to anyone else on that
    tier. There is no institutional row in the matrix, and that absence is the rule."""
    seat = subscription(Tier.MAX, SubscriptionStatus.INSTITUTIONAL)
    assert entitlements_for(seat) is MATRIX[Tier.MAX]


# ------------------------------------------------------------------- action gates ---


def test_deep_research_and_council_are_gated_and_everything_else_is_not() -> None:
    idle = MATRIX[Tier.IDLE]
    plus = MATRIX[Tier.PLUS]
    max_plan = MATRIX[Tier.MAX]

    assert permits(idle, Action.DEEP_RESEARCH) is False
    assert permits(plus, Action.DEEP_RESEARCH) is True
    assert permits(max_plan, Action.DEEP_RESEARCH) is True

    assert permits(idle, Action.COUNCIL_DELIBERATION) is False
    assert permits(plus, Action.COUNCIL_DELIBERATION) is False
    assert permits(max_plan, Action.COUNCIL_DELIBERATION) is True

    # §14.1: agent tasks are Max-only, the same shape as Council (§32.55, Phase 10).
    assert permits(idle, Action.AGENT_TASK) is False
    assert permits(plus, Action.AGENT_TASK) is False
    assert permits(max_plan, Action.AGENT_TASK) is True

    # Every other action is available on every paid tier — the tiers differ in how much of
    # them a window buys, not in whether they exist (§18.1's "usage window multiplier").
    gated_actions = (Action.DEEP_RESEARCH, Action.COUNCIL_DELIBERATION, Action.AGENT_TASK)
    for tier in Tier:
        if tier is Tier.IDLE:
            continue
        for action in Action:
            if action in gated_actions:
                continue
            assert permits(MATRIX[tier], action) is True


def test_idle_may_perform_only_what_its_free_session_is_made_of() -> None:
    """One chat turn, the files it reads and the searches its answer makes (§32.110)."""
    idle = MATRIX[Tier.IDLE]

    assert {action for action in Action if permits(idle, action)} == FREE_SESSION_ACTIONS
    assert {
        Action.REASONING_MESSAGE,
        Action.ATTACHMENT_PROCESSING,
        Action.LIBRARY_INDEXING,
        Action.WEB_SEARCH_CALL,
    } == FREE_SESSION_ACTIONS


# -------------------------------------------------------------------- capacities ---


def test_capacities_match_the_decided_values() -> None:
    """§18.1's `[DECIDED]` general-pool capacities, and §18.2's derived web-search ones.

    Asserted against literals rather than against the settings object they come from,
    because the point of the assertion is that the numbers are these numbers — a test
    that read the same field it checks would pass after a typo changed both.
    """
    settings = load_settings(Environment.TEST)
    # Re-decided 2026-09-27 with the fixed-dollar credit (1 credit = $0.001): the general
    # windows are sized to a paid tier's worst month costing half its price, and the
    # web-search windows keep the calls each tier bought (`tests/config/test_worst_case.py`).
    # Re-decided 2026-11-08 (§32.107): the paid windows are the largest inside the 49% ceiling
    # at the annual price, and Idle's are set where they can never be its limit.
    # Re-decided 2026-12-15: Plus's and Pro's general windows are 1.40x those, inside a 62%
    # ceiling; their web-search windows and every Max and Idle window are unchanged.
    expected = {
        Tier.IDLE: ((1500, 1500), (300, 300)),
        Tier.PLUS: ((124, 405), (14, 48)),
        Tier.PRO: ((281, 914), (28, 97)),
        Tier.MAX: ((422, 1374), (54, 181)),
    }
    for tier, ((general_5h, general_5d), (search_5h, search_5d)) in expected.items():
        general = capacities_for(settings, tier, Pool.GENERAL)
        assert (int(general.five_hour), int(general.five_day)) == (general_5h, general_5d)

        search = capacities_for(settings, tier, Pool.WEB_SEARCH)
        assert (int(search.five_hour), int(search.five_day)) == (search_5h, search_5d)


def test_refill_rate_is_capacity_over_the_window() -> None:
    """§18.4's continuous refill — not a lump at a reset instant, which is what makes
    the structure a rolling window with zero boundary effect."""
    settings = load_settings(Environment.TEST)
    capacities = capacities_for(settings, Tier.PLUS, Pool.GENERAL)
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


def test_no_plan_holds_back_any_of_eulens_skills() -> None:
    """Every plan has the whole skill library (founder decision 2026-11-12, §32.112): the matrix
    carries no skills dimension at all, so no gate can be written against one."""
    for tier in Tier:
        assert not hasattr(
            entitlements_for(Subscription(user_id=uuid.uuid4(), tier=tier)), "skills"
        )
