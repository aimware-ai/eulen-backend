"""The tier matrix, and dormancy computed at use time (§5.3, §10.2 of the blueprint,
§19.5, §32.58).

**Deny by default, and never client-trusted** (§5.3). Every capability in this module is
resolved server-side from the account's own subscription row. A client is told what it
may do so it can render honestly (§26.2's capabilities endpoint exists precisely so no
client hardcodes a tier rule) — but being told is not being granted, and every gate is
re-checked where the capability is actually used.

**Dormancy is computed, never materialised** (§32.58, §19.5). A paused Escape subscriber
keeps every row they had: their scheduled tasks, their user-created skills, their
in-flight Deep Research. What changes is the answer this module gives. No job rewrites a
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
from eulen.accounts.models import ReasoningTemperature
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier


class ReasoningCeiling(StrEnum):
    """The highest reasoning setting a tier may select (§9.5).

    Idle gets Low/Medium; Mach and Escape get the full range. On Idle, High is
    **visible but locked**, not hidden — the API returns the option with an entitlement
    flag and the server refuses the parameter if it is sent anyway. Phase 5 owns the
    dial and the refusal; this is the entitlement the capabilities endpoint publishes so
    the client can render the lock rather than guess at it.
    """

    MEDIUM = "medium"
    HIGH = "high"


class DeepResearchAccess(StrEnum):
    """§10.2's "Not included / Limited / Full" split (`EULEN_UX_BLUEPRINT.md`).

    The three-way shape is economically necessary rather than a tier convention:
    simulated under heavy usage, unrestricted Deep Research on Mach costs roughly 21
    percentage points of gross margin, enough to push Mach below its target
    (`EULEN_UNIT_ECONOMICS.md` §10.2).

    **`LIMITED` deliberately carries no number.** §33.2 item 2 still defers Mach's numeric
    allowance, and the implementation plan places the enforcing number in Phase 10 "ships
    configurable". Publishing an invented allowance here would make a deferred decision
    look like a made one.

    **What it is no longer waiting on is Elicit.** The founder removed Elicit as a
    dependency and as a candidate on 2026-09-18, which closes §33.2 item 1 and with it the
    reason item 2 was pending. The number now waits on a re-derived Deep Research cost —
    the weight was amortising an Elicit seat nobody is buying — rather than on a
    vendor's answer. The shape of this enum is unaffected either way.
    """

    NONE = "none"
    LIMITED = "limited"
    FULL = "full"


class SkillAccess(StrEnum):
    """§10.2's skills ladder: platform-provided, then agent-created, then user-created
    and shareable."""

    PLATFORM = "platform"
    AGENT_CREATED = "agent_created"
    USER_CREATED = "user_created"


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

    Everything §10.2 lists appears, including the rows that are identical across all
    three tiers. Export and reference-manager import are included on every tier by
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
    """Whether this tier may **create** a study group — Escape only (§16.5, §32.55)."""

    study_group_membership: bool
    """Whether this tier may **join** one, by invite — Mach and Escape, never Idle
    (founder, 2026-08-21; §16.5, §32.55).

    A separate field rather than folded into `study_groups`, because the two gates differ
    by decision: a group is reachable without every member paying for the creator's tier,
    and a single flag could only ever say one of those two things."""

    weekly_recap: bool
    dashboard: DashboardAccess
    skills: SkillAccess
    writer: WriterAccess
    export: bool
    reference_manager_import: bool
    grounded_retrieval: bool
    """Baseline grounded retrieval is **universal across every tier, including Idle**,
    and cannot be tier-gated — it is core to Eulen being an academically-grounded
    assistant rather than a generic chatbot (§10.1). It is `True` on every row below,
    and it is listed rather than assumed so that a future edit setting it `False` on
    Idle is a visible contradiction rather than a quiet one."""


MATRIX: Final[dict[Tier, TierEntitlements]] = {
    Tier.IDLE: TierEntitlements(
        tier=Tier.IDLE,
        reasoning_ceiling=ReasoningCeiling.MEDIUM,
        queue_priority=QueuePriority.STANDARD,
        deep_research=DeepResearchAccess.NONE,
        council=False,
        agent_tasks=False,
        scheduled_tasks=False,
        study_groups=False,
        study_group_membership=False,
        weekly_recap=False,
        dashboard=DashboardAccess.NONE,
        skills=SkillAccess.PLATFORM,
        writer=WriterAccess.DOCUMENT,
        export=True,
        reference_manager_import=True,
        grounded_retrieval=True,
    ),
    Tier.MACH: TierEntitlements(
        tier=Tier.MACH,
        reasoning_ceiling=ReasoningCeiling.HIGH,
        queue_priority=QueuePriority.PRIORITY,
        deep_research=DeepResearchAccess.LIMITED,
        council=False,
        agent_tasks=False,
        scheduled_tasks=False,
        study_groups=False,
        study_group_membership=True,
        weekly_recap=True,
        dashboard=DashboardAccess.BASIC,
        skills=SkillAccess.AGENT_CREATED,
        writer=WriterAccess.STRUCTURED,
        export=True,
        reference_manager_import=True,
        grounded_retrieval=True,
    ),
    Tier.ESCAPE: TierEntitlements(
        tier=Tier.ESCAPE,
        reasoning_ceiling=ReasoningCeiling.HIGH,
        queue_priority=QueuePriority.HIGHEST,
        deep_research=DeepResearchAccess.FULL,
        # Council stays Escape-exclusive as a **product** decision, not a cost-driven
        # one: its simulated margin impact is within ±0.1 percentage points on both Mach
        # and Escape (`EULEN_UNIT_ECONOMICS.md` §10.2). Recorded so the gate is never
        # later defended as economically necessary when it is not.
        council=True,
        agent_tasks=True,
        scheduled_tasks=True,
        study_groups=True,
        study_group_membership=True,
        weekly_recap=True,
        dashboard=DashboardAccess.FULL,
        skills=SkillAccess.USER_CREATED,
        writer=WriterAccess.HIGH_THROUGHPUT,
        export=True,
        reference_manager_import=True,
        grounded_retrieval=True,
    ),
}
"""`EULEN_UX_BLUEPRINT.md` §10.2's entitlement matrix, one row per tier."""

_ENTITLED_STATUSES: Final[frozenset[SubscriptionStatus]] = frozenset(
    {
        SubscriptionStatus.ACTIVE,
        SubscriptionStatus.PAST_DUE,
        SubscriptionStatus.INSTITUTIONAL,
    }
)
"""Statuses that still carry their tier's entitlements.

`past_due` is here and `paused` is not — see this module's docstring. `institutional` is
here because §19.6 is explicit that a seat *is* a full Mach or Escape subscription and
every entitlement applies to an institutional student exactly as it does to anyone else
on that tier.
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

    True for a paused Mach or Escape subscriber, and false for a student who is
    genuinely on Idle. The distinction is what lets a client say "your tasks are paused,
    not gone" to the first and say nothing to the second.
    """
    return effective_tier(subscription) is not subscription.tier


_GENERAL_CAPACITY: Final[dict[Tier, tuple[str, str]]] = {
    Tier.IDLE: ("credits_idle_5h", "credits_idle_5d"),
    Tier.MACH: ("credits_mach_5h", "credits_mach_5d"),
    Tier.ESCAPE: ("credits_escape_5h", "credits_escape_5d"),
}

_WEB_SEARCH_CAPACITY: Final[dict[Tier, tuple[str, str]]] = {
    Tier.IDLE: ("web_search_credits_idle_5h", "web_search_credits_idle_5d"),
    Tier.MACH: ("web_search_credits_mach_5h", "web_search_credits_mach_5d"),
    Tier.ESCAPE: ("web_search_credits_escape_5h", "web_search_credits_escape_5d"),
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


_REASONING_CEILING: Final[dict[ReasoningCeiling, frozenset[ReasoningTemperature]]] = {
    ReasoningCeiling.MEDIUM: frozenset({ReasoningTemperature.LOW, ReasoningTemperature.MEDIUM}),
    ReasoningCeiling.HIGH: frozenset(
        {ReasoningTemperature.LOW, ReasoningTemperature.MEDIUM, ReasoningTemperature.HIGH}
    ),
}
"""Which dial positions each ceiling admits (§9.5).

A table rather than an ordering comparison. The three positions have a natural order and
a `>=` would read fine today, but the gate is about *which settings a plan includes*
rather than about how intense they are — and a table is what keeps a future fourth
position from silently becoming available to Idle because it sorted low.
"""


def permits_reasoning(entitlements: TierEntitlements, temperature: ReasoningTemperature) -> bool:
    """Whether this tier may select `temperature` (§9.5's tier gate).

    Idle gets Low and Medium; Mach and Escape get the full range. On Idle, High is
    **visible but locked, never hidden** — the capabilities endpoint returns the ceiling
    so a client can render the lock honestly, and the server refuses the parameter if it
    is sent anyway. Both halves are required: publishing the lock without enforcing it
    would make the gate client-trusted (§5.3), and enforcing it without publishing it
    would make a locked option look like a bug.

    Deliberately separate from `permits` above. That one answers "may this tier perform
    this metered action"; this one answers "may this tier select this intensity of the
    action it is already entitled to". Folding them together would make an Idle student's
    attempt at High reasoning indistinguishable from an Idle student's attempt at Deep
    Research, and the two are different refusals with different remedies.
    """
    return temperature in _REASONING_CEILING[entitlements.reasoning_ceiling]


def permits(entitlements: TierEntitlements, action: Action) -> bool:
    """Whether this tier may perform `action` at all (§5.3's deny-by-default gate).

    Distinct from whether the student can *afford* it, and the two must not be
    conflated: a tier gate and a usage block are different facts with different copy and
    different remedies (§18.8), and telling an Idle student they are "out of credits"
    when Deep Research was never theirs would be the dishonest version of both.
    """
    if action is Action.DEEP_RESEARCH:
        return entitlements.deep_research is not DeepResearchAccess.NONE
    if action is Action.COUNCIL_DELIBERATION:
        return entitlements.council
    if action is Action.AGENT_TASK:
        return entitlements.agent_tasks
    return True
