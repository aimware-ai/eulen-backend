"""The tier matrix, and dormancy computed at use time (§5.3, §10.2 of the blueprint,
§19.5, §32.58).

**Deny by default, and never client-trusted** (§5.3). Every capability in this module is
resolved server-side from the account's own subscription row. A client is told what it
may do so it can render honestly (§26.2's capabilities endpoint exists precisely so no
client hardcodes a tier rule) — but being told is not being granted, and every gate is
re-checked where the capability is actually used.

**Dormancy is computed, never materialised** (§32.58, §19.5). A paused Max subscriber
keeps every row they had: their scheduled tasks, their study groups, their in-flight
Deep Research. What changes is the answer this module gives. No job rewrites a
student's data on downgrade, because a resume has to be *exact* rather than
reconstructed — and a destructive write is a resume you cannot make exact afterwards.

**`past_due` is not dormant; `paused` is.** Stripe reports `past_due` while it is still
retrying a card, which is a payment in progress rather than a payment that failed — a
student mid-retry is still a paying student and cutting them off mid-essay would be a
punishment for their bank's timing. `paused` is where §19.5's graceful pause actually
lands, and it is reached both by a deliberate downgrade and by a payment that finally
gave up. The product deliberately does not distinguish those two.

**Numbers live in configuration, shapes live here.** Which tier may run Council is a
product decision and is written below; how many credits a tier's window holds is a
measured number and lives in `config/base.py` (§18.1). Mixing them would make a
recalibration a code change.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Final

from config.base import AppSettings
from eulen.accounts.buckets import Capacities
from eulen.accounts.metering import Action, Pool
from eulen.accounts.reasoning import ReasoningLevels
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier


class ReasoningCeiling(StrEnum):
    """How far up the served model's levels a tier may select (§9.5).

    Relative to the levels the served model offers rather than naming one, because the
    provider decides the set (`accounts.reasoning`): Idle gets every level but the most
    intensive, Plus, Pro and Max get them all — the same split the tiers had when the levels
    were a fixed ladder. On Idle the top level is **visible but locked**, not hidden — the API
    publishes the permitted levels beside the full set and the server refuses the parameter
    if it is sent anyway.
    """

    BELOW_HIGHEST = "below_highest"
    ALL = "all"


class DeepResearchAccess(StrEnum):
    """§10.2's "Not included / Limited / Full" split (`EULEN_UX_BLUEPRINT.md`).

    The three-way shape is economically necessary rather than a tier convention:
    simulated under heavy usage, unrestricted Deep Research on Plus costs roughly 21
    percentage points of gross margin, enough to push Plus below its target
    (`EULEN_UNIT_ECONOMICS.md` §10.2).

    **`LIMITED` carries a number, and it lives in configuration, not here.** §33.2 item 2
    is closed (founder, 2026-09-27): Plus's allowance is `deep_research_plus_run_cap_per_5d`
    = 1 run per rolling 5 days (`config/base.py`), enforced in `eulen.agent.deep_research`.
    This enum is the three-way *shape* and deliberately holds no number, so the value can
    never drift from the one place it is configured.
    """

    NONE = "none"
    LIMITED = "limited"
    FULL = "full"


class WriterAccess(StrEnum):
    """§10.2's Writer ladder: the document canvas, then spreadsheet and slide
    sub-editors, then higher throughput."""

    DOCUMENT = "document"
    STRUCTURED = "structured"
    HIGH_THROUGHPUT = "high_throughput"


class DashboardAccess(StrEnum):
    """§10.2's Dashboard ladder. Idle has none, and §17.1 makes that a 404-equivalent
    rather than an empty dashboard — an empty room is a worse answer than a closed
    door."""

    NONE = "none"
    BASIC = "basic"
    FULL = "full"


class QueuePriority(StrEnum):
    """§18.10 and §20.2's three admission classes.

    **Priority affects queue position only** — never capability, never reasoning
    quality, never tool availability (§20.2). It is published here because a client
    renders the queued state, and enforced in Phase 5's admission layer, which also
    carries the wait-time aging that stops the Standard class being starved (§32.59).
    """

    STANDARD = "standard"
    PRIORITY = "priority"
    HIGHEST = "highest"


@dataclass(frozen=True, slots=True)
class TierEntitlements:
    """What one tier may do — `EULEN_UX_BLUEPRINT.md` §10.2's matrix, as data.

    Everything §10.2 lists appears, including the rows that are identical on every
    tier. Export and reference-manager import are included on every tier by
    founder decision (§13.3: full parity, every tier), and stating them explicitly is
    the point: a matrix that only lists differences is a matrix a reader has to infer
    the defaults of.
    """

    tier: Tier
    reasoning_ceiling: ReasoningCeiling
    queue_priority: QueuePriority
    deep_research: DeepResearchAccess
    council: bool
    agent_tasks: bool
    scheduled_tasks: bool
    study_groups: bool
    """Whether this tier may **create** a study group — Max only (§16.5, §32.55)."""

    study_group_membership: bool
    """Whether this tier may **join** one, by invite — Plus, Pro and Max, never Idle
    (founder, 2026-08-21; §16.5, §32.55).

    A separate field rather than folded into `study_groups`, because the two gates differ
    by decision: a group is reachable without every member paying for the creator's tier,
    and a single flag could only ever say one of those two things."""

    weekly_recap: bool
    dashboard: DashboardAccess
    writer: WriterAccess
    export: bool
    reference_manager_import: bool
    card_sets: bool
    """Flashcards and quizzes, with their review schedule (§16.3) — on every tier. Listed rather
    than assumed, like `grounded_retrieval`, so a plans comparison reads it from here and a
    future edit that gates it is a visible change."""

    grounded_retrieval: bool
    """Baseline grounded retrieval is **universal across every tier, including Idle**,
    and cannot be tier-gated — it is core to Eulen being an academically-grounded
    assistant rather than a generic chatbot (§10.1). It is `True` on every row below,
    and it is listed rather than assumed so that a future edit setting it `False` on
    Idle is a visible contradiction rather than a quiet one."""

    kit: bool
    """The Eulen Kit (§16.7): keys that let the owner's own programs use Eulen, on every paid plan
    and never on Idle (founder, 2027-01-02). What a key may then ask for is the rest of this row."""


MATRIX: Final[dict[Tier, TierEntitlements]] = {
    Tier.IDLE: TierEntitlements(
        tier=Tier.IDLE,
        reasoning_ceiling=ReasoningCeiling.BELOW_HIGHEST,
        queue_priority=QueuePriority.STANDARD,
        deep_research=DeepResearchAccess.NONE,
        council=False,
        agent_tasks=False,
        scheduled_tasks=False,
        study_groups=False,
        study_group_membership=False,
        weekly_recap=False,
        dashboard=DashboardAccess.NONE,
        writer=WriterAccess.DOCUMENT,
        export=True,
        reference_manager_import=True,
        card_sets=True,
        grounded_retrieval=True,
        kit=False,
    ),
    Tier.PLUS: TierEntitlements(
        tier=Tier.PLUS,
        reasoning_ceiling=ReasoningCeiling.ALL,
        queue_priority=QueuePriority.PRIORITY,
        deep_research=DeepResearchAccess.LIMITED,
        council=False,
        agent_tasks=False,
        scheduled_tasks=False,
        study_groups=False,
        study_group_membership=True,
        weekly_recap=True,
        dashboard=DashboardAccess.BASIC,
        writer=WriterAccess.STRUCTURED,
        export=True,
        reference_manager_import=True,
        card_sets=True,
        grounded_retrieval=True,
        kit=True,
    ),
    # The middle plan: Plus's capabilities with about twice its usage and twice its Deep Research.
    # Everything that a third plan was added to protect stays on Max.
    Tier.PRO: TierEntitlements(
        tier=Tier.PRO,
        reasoning_ceiling=ReasoningCeiling.ALL,
        queue_priority=QueuePriority.PRIORITY,
        deep_research=DeepResearchAccess.LIMITED,
        council=False,
        agent_tasks=False,
        scheduled_tasks=False,
        study_groups=False,
        study_group_membership=True,
        weekly_recap=True,
        dashboard=DashboardAccess.BASIC,
        writer=WriterAccess.STRUCTURED,
        export=True,
        reference_manager_import=True,
        card_sets=True,
        grounded_retrieval=True,
        kit=True,
    ),
    Tier.MAX: TierEntitlements(
        tier=Tier.MAX,
        reasoning_ceiling=ReasoningCeiling.ALL,
        queue_priority=QueuePriority.HIGHEST,
        deep_research=DeepResearchAccess.FULL,
        # Council stays Max-exclusive as a **product** decision, not a cost-driven
        # one: its simulated margin impact is within ±0.1 percentage points on both Plus
        # and Max (`EULEN_UNIT_ECONOMICS.md` §10.2). Recorded so the gate is never
        # later defended as economically necessary when it is not.
        council=True,
        agent_tasks=True,
        scheduled_tasks=True,
        study_groups=True,
        study_group_membership=True,
        weekly_recap=True,
        dashboard=DashboardAccess.FULL,
        writer=WriterAccess.HIGH_THROUGHPUT,
        export=True,
        reference_manager_import=True,
        card_sets=True,
        grounded_retrieval=True,
        kit=True,
    ),
}
"""`EULEN_UX_BLUEPRINT.md` §10.2's entitlement matrix, one row per tier."""

_ENTITLED_STATUSES: Final[frozenset[SubscriptionStatus]] = frozenset(
    {
        SubscriptionStatus.ACTIVE,
        SubscriptionStatus.PAST_DUE,
        SubscriptionStatus.INSTITUTIONAL,
        SubscriptionStatus.GRANTED,
    }
)
"""Statuses that still carry their tier's entitlements.

`past_due` is here and `paused` is not — see this module's docstring. `institutional` is
here because §19.6 is explicit that a seat *is* a full Plus, Pro or Max subscription and
every entitlement applies to an institutional student exactly as it does to anyone else
on that tier. `granted` is here for the same reason: a plan staff gave free is that plan,
with its features and its limits, and only who pays differs (§19.7).
"""


def effective_tier(subscription: Subscription) -> Tier:
    """The tier whose entitlements currently apply — §19.5's dormancy, computed.

    A paused subscription keeps `subscription.tier` untouched in the database and
    resolves to Idle here. That single asymmetry is the whole of §32.58: re-activating
    is a status change, and everything the student had comes back exactly as it was
    because nothing ever went away.
    """
    if subscription.status in _ENTITLED_STATUSES:
        return subscription.tier
    return Tier.IDLE


def entitlements_for(subscription: Subscription) -> TierEntitlements:
    """What this account may do right now."""
    return MATRIX[effective_tier(subscription)]


def is_dormant(subscription: Subscription) -> bool:
    """Whether the account holds a tier it is not currently drawing on (§19.5).

    True for a paused Plus, Pro or Max subscriber, and false for a student who is
    genuinely on Idle. The distinction is what lets a client say "your tasks are paused,
    not gone" to the first and say nothing to the second.
    """
    return effective_tier(subscription) is not subscription.tier


_GENERAL_CAPACITY: Final[dict[Tier, tuple[str, str]]] = {
    Tier.IDLE: ("credits_idle_5h", "credits_idle_5d"),
    Tier.PLUS: ("credits_plus_5h", "credits_plus_5d"),
    Tier.PRO: ("credits_pro_5h", "credits_pro_5d"),
    Tier.MAX: ("credits_max_5h", "credits_max_5d"),
}

_WEB_SEARCH_CAPACITY: Final[dict[Tier, tuple[str, str]]] = {
    Tier.IDLE: ("web_search_credits_idle_5h", "web_search_credits_idle_5d"),
    Tier.PLUS: ("web_search_credits_plus_5h", "web_search_credits_plus_5d"),
    Tier.PRO: ("web_search_credits_pro_5h", "web_search_credits_pro_5d"),
    Tier.MAX: ("web_search_credits_max_5h", "web_search_credits_max_5d"),
}
"""Which configuration field holds each tier's capacity, per pool.

A lookup table rather than a formatted attribute name. `getattr(settings, f"credits_
{tier}_5h")` would be shorter and would turn a renamed field into a runtime
`AttributeError` on a student's request instead of a failure anything can see; every
field this module reads is named here in full, so a rename breaks the import rather than
the metering path.
"""


def capacities_for(settings: AppSettings, tier: Tier, pool: Pool) -> Capacities:
    """The two window capacities this tier's `pool` refills to (§18.1, §18.2).

    Read from the configuration surface every time rather than cached on the
    subscription: a recalibration is a configuration change (§18.1), and a value cached
    at signup would mean the change only reached students who registered after it.
    """
    fields = _GENERAL_CAPACITY if pool is Pool.GENERAL else _WEB_SEARCH_CAPACITY
    five_hour, five_day = fields[tier]
    return Capacities(
        five_hour=Decimal(str(getattr(settings, five_hour))),
        five_day=Decimal(str(getattr(settings, five_day))),
    )


def deep_research_run_cap(settings: AppSettings, tier: Tier) -> int:
    """How many Deep Research runs a `LIMITED` tier may start per rolling 5 days (§12.4).

    Here, beside `capacities_for`, because two packages read it and must read the same number:
    `eulen.agent.deep_research` refuses the run past it, and the capabilities endpoint publishes
    it so the plan comparison can say what `LIMITED` means (§26.2).
    """
    if tier is Tier.PRO:
        return settings.deep_research_pro_run_cap_per_5d
    return settings.deep_research_plus_run_cap_per_5d


def permitted_levels(entitlements: TierEntitlements, levels: ReasoningLevels) -> tuple[str, ...]:
    """The levels this tier may select, least to most intensive (§9.5's tier gate).

    The most intensive level is the one Idle does without; a served model with a single level
    leaves Idle that one, because a tier that could select nothing could not send a turn.
    """
    if entitlements.reasoning_ceiling is ReasoningCeiling.ALL or len(levels.levels) == 1:
        return levels.levels
    return levels.levels[:-1]


def permits_reasoning(entitlements: TierEntitlements, level: str, levels: ReasoningLevels) -> bool:
    """Whether this tier may select `level` (§9.5's tier gate).

    On Idle, the most intensive level is **visible but locked, never hidden** — the
    capabilities endpoint publishes the permitted levels beside the full set so a client can
    render the lock honestly, and the server refuses the parameter if it is sent anyway. Both
    halves are required: publishing the lock without enforcing it would make the gate
    client-trusted (§5.3), and enforcing it without publishing it would make a locked option
    look like a bug.

    Deliberately separate from `permits` below. That one answers "may this tier perform this
    metered action"; this one answers "may this tier select this intensity of the action it
    is already entitled to". Folding them together would make an Idle student's attempt at
    the top level indistinguishable from an Idle student's attempt at Deep Research, and the
    two are different refusals with different remedies.
    """
    return level in permitted_levels(entitlements, levels)


def permitted_level(
    entitlements: TierEntitlements, stored: str | None, levels: ReasoningLevels
) -> str:
    """The level a student's own chat turn runs at: their stored choice, never above what their
    plan permits now (§9.5's tier gate, §32.58's computed dormancy).

    The stored value is first read as the served model reads it (`ReasoningLevels.resolve`: none,
    or one the model no longer offers, is the default), then held to the plan. A level the plan
    does not permit — a Plus student's top level after their plan paused — runs at the plan's
    highest instead, the nearest level the student may select to the one they chose. The stored
    value itself is never rewritten, so a resume restores it.

    **The one answer a turn asks for** (`chat.turn.TurnRunner.level_of`): the turn is sent at
    this level, so a stored preference never reaches above the plan. `permitted_levels` is the
    plan's ladder from the bottom, so a level outside it is above all of it.
    """
    level = levels.resolve(stored)
    permitted = permitted_levels(entitlements, levels)
    return level if level in permitted else permitted[-1]


FREE_SESSION_ACTIONS: Final[frozenset[Action]] = frozenset(
    {
        Action.REASONING_MESSAGE,
        Action.ATTACHMENT_PROCESSING,
        Action.LIBRARY_INDEXING,
        Action.WEB_SEARCH_CALL,
    }
)
"""What Idle's one free session is made of: one chat turn, the files it reads and the
searches its answer makes (founder, 2026-11-11; §32.110). The turn's post-turn work takes no
hold of its own (`CreditService.charge_post_turn`). Every other metered action is a paid
plan's."""


class AllowanceKind(StrEnum):
    """What a tier's usage is limited by (§18.1, §32.110).

    Published per tier (`allowances` on `GET /v1/plans`), so a plan comparison never presents a
    tier's windows as its allowance where they are not one.
    """

    WINDOWS = "windows"
    """The tier's 5-hour and 5-day windows in both pools are its limit (§18.1, §18.2)."""

    FREE_SESSION = "free_session"
    """One free session per account (`FREE_SESSION_ACTIONS`), under a lifetime dollar cap
    (`idle_lifetime_*`). The tier has windows too, but they are not its limit: the session is."""


def allowance_kind(tier: Tier) -> AllowanceKind:
    """What `tier`'s usage is limited by: Idle's one free session, every paid plan's windows
    (founder, 2026-11-11; §32.110).

    Read by `permits` below, which holds a free-session tier to the session's actions, and by
    the capabilities endpoint, which publishes it — so what a client is told is what the gate
    enforces.
    """
    return AllowanceKind.FREE_SESSION if tier is Tier.IDLE else AllowanceKind.WINDOWS


def permits(entitlements: TierEntitlements, action: Action) -> bool:
    """Whether this tier may perform `action` at all (§5.3's deny-by-default gate).

    Distinct from whether the student can *afford* it, and the two must not be
    conflated: a tier gate and a usage block are different facts with different copy and
    different remedies (§18.8), and telling an Idle student they are "out of credits"
    when Deep Research was never theirs would be the dishonest version of both.

    Idle may perform only what its one free session is made of (`FREE_SESSION_ACTIONS`).
    Whether that session is still unused is a usage fact, and is answered at admission.
    """
    if (
        allowance_kind(entitlements.tier) is AllowanceKind.FREE_SESSION
        and action not in FREE_SESSION_ACTIONS
    ):
        return False
    if action is Action.DEEP_RESEARCH:
        return entitlements.deep_research is not DeepResearchAccess.NONE
    if action is Action.COUNCIL_DELIBERATION:
        return entitlements.council
    if action is Action.AGENT_TASK:
        return entitlements.agent_tasks
    return True
