"""Identity, accounts, onboarding and entitlement.

§1 area 1 — §5, §18, §19 (plan state, institutional seats). Established in Phase 3;
the entitlement resolver and the credit system in Phase 4.

End-user auth behind the `IdentityProvider` interface, the optional non-blocking
profile, plan state, institutional seats, and the deny-by-default authorization
dependency every other package depends on.

**Nothing outside this package knows an identity provider exists** (§5.2). Every other
package receives a resolved `user_id`. That is what makes Supabase Auth a launch choice
rather than a lock-in (§32.4, §32.67): migrating providers is one interface
implementation plus a `user_identities` backfill, not a re-keying of the database.

Owns `users`, `user_identities`, `universities`, `majors`, `subscriptions`,
`entitlement_snapshots`, `institutions`, `institution_seats`, `institution_events` (§4.2),
and §18's metering tables — `credit_buckets`, `web_search_quota`, `credit_ledger`,
`ledger_lines` and `overage_balances`.
`device_signals` is §6.3's abuse-correlation table and belongs to `security`, which
produces and reads it.

**Metering is here because §1 assigns §18 to this area**, and because the entitlement
resolver and the credit check answer the same question at two levels of detail. The
overage *balance* is here for the same reason: §18.7 puts it inside the enforcement check
order, so it is read on every refused request. The overage *purchase* is `billing`'s.

**Phase 3 shipped identity, the profile, the resolver and the soft delete. Phase 4 adds
what a plan permits and what it costs**: the tier matrix (§10.2 of the blueprint), the
two token-bucket pools (§18.2, §18.4), reserve-then-settle and the cost ledger (§18.5,
§18.6, §25.2), institutional seats (§19.6), and §26.2's capabilities and usage endpoints.
`Principal` and `Entitlements` were extended rather than joined by a second resolver —
two answers to "what may this request do" is one answer too many.

**This package holds every authored user-visible string this phase emits** (`copy.py`),
in both languages (§22.1). That is deliberate: it is the package that owns
`users.preferred_language`, and keeping the strings beside it means `security` can return
decisions without depending on `accounts` in the direction that would make the two
mutually dependent.
"""

from __future__ import annotations

from eulen.accounts.buckets import BucketEngine, Capacities, Outcome, PoolState, SpendResult
from eulen.accounts.credits import (
    Admission,
    Budget,
    CreditService,
    Refusal,
    Usage,
    refusal_error,
)
from eulen.accounts.dependencies import (
    PUBLIC_PATHS,
    AccountsRuntime,
    ConsumingPrincipalDep,
    Entitlements,
    Principal,
    PrincipalDep,
    require_credit_consumption,
    require_principal,
    runtime_of,
)
from eulen.accounts.entitlements import (
    MATRIX,
    DashboardAccess,
    DeepResearchAccess,
    QueuePriority,
    ReasoningCeiling,
    SkillAccess,
    TierEntitlements,
    WriterAccess,
    capacities_for,
    effective_tier,
    entitlements_for,
    is_dormant,
    permits,
    permits_reasoning,
)
from eulen.accounts.errors import ApiError, ErrorCode, ErrorResponse, handle_api_error
from eulen.accounts.identity import (
    LAUNCH_PROVIDER,
    IdentityProvider,
    IdentityProviderNotConfiguredError,
    IdentityVerificationError,
    OidcIdentityProvider,
    VerifiedIdentity,
)
from eulen.accounts.institutions import (
    VOLUME_SCHEDULE,
    Institution,
    InstitutionSeat,
    InstitutionStatus,
    SeatStatus,
    discount_for,
    hash_key,
    mint_key,
    normalise_key,
    provision,
    redeem,
)
from eulen.accounts.ledger import Line, ModelCall, Purpose, Reservation
from eulen.accounts.metering import (
    ACTION_POOL,
    MESSAGE_ACTION,
    Action,
    CreditBucket,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
    OverageBalance,
    Pool,
    WebSearchQuota,
    Window,
)
from eulen.accounts.models import (
    DEFAULT_LANGUAGE,
    DEFAULT_REASONING_TEMPERATURE,
    Language,
    Major,
    ReasoningTemperature,
    Role,
    University,
    User,
    UserIdentity,
)
from eulen.accounts.router import router
from eulen.accounts.subscriptions import (
    BillingInterval,
    EntitlementSnapshot,
    PlanOffer,
    PlanSource,
    Subscription,
    SubscriptionStatus,
    Tier,
    TransitionReason,
)

__all__ = [
    "ACTION_POOL",
    "DEFAULT_LANGUAGE",
    "DEFAULT_REASONING_TEMPERATURE",
    "LAUNCH_PROVIDER",
    "MATRIX",
    "MESSAGE_ACTION",
    "PUBLIC_PATHS",
    "VOLUME_SCHEDULE",
    "AccountsRuntime",
    "Action",
    "Admission",
    "ApiError",
    "BillingInterval",
    "BucketEngine",
    "Budget",
    "Capacities",
    "ConsumingPrincipalDep",
    "CreditBucket",
    "CreditLedgerEntry",
    "CreditService",
    "DashboardAccess",
    "DeepResearchAccess",
    "EntitlementSnapshot",
    "Entitlements",
    "ErrorCode",
    "ErrorResponse",
    "IdentityProvider",
    "IdentityProviderNotConfiguredError",
    "IdentityVerificationError",
    "Institution",
    "InstitutionSeat",
    "InstitutionStatus",
    "Language",
    "LedgerLine",
    "LedgerStatus",
    "Line",
    "Major",
    "ModelCall",
    "OidcIdentityProvider",
    "Outcome",
    "OverageBalance",
    "PlanOffer",
    "PlanSource",
    "Pool",
    "PoolState",
    "Principal",
    "PrincipalDep",
    "Purpose",
    "QueuePriority",
    "ReasoningCeiling",
    "ReasoningTemperature",
    "Refusal",
    "Reservation",
    "Role",
    "SeatStatus",
    "SkillAccess",
    "SpendResult",
    "Subscription",
    "SubscriptionStatus",
    "Tier",
    "TierEntitlements",
    "TransitionReason",
    "University",
    "Usage",
    "User",
    "UserIdentity",
    "VerifiedIdentity",
    "WebSearchQuota",
    "Window",
    "WriterAccess",
    "capacities_for",
    "discount_for",
    "effective_tier",
    "entitlements_for",
    "handle_api_error",
    "hash_key",
    "is_dormant",
    "mint_key",
    "normalise_key",
    "permits",
    "permits_reasoning",
    "provision",
    "redeem",
    "refusal_error",
    "require_credit_consumption",
    "require_principal",
    "router",
    "runtime_of",
]
