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
`entitlement_snapshots`, `institutions`, `institution_seats` (§4.2). `device_signals` is
§6.3's abuse-correlation table and belongs to `security`, which produces and reads it.

**Phase 3 ships identity, the profile, the resolver and the soft delete.** Subscriptions,
tiers, the two credit pools, institutional seats and the capabilities endpoint are §18
and §19, which the plan sequences to Phase 4; Phase 4 extends `Principal` and
`Entitlements` rather than introducing a second resolver.

**This package holds every authored user-visible string this phase emits** (`copy.py`),
in both languages (§22.1). That is deliberate: it is the package that owns
`users.preferred_language`, and keeping the strings beside it means `security` can return
decisions without depending on `accounts` in the direction that would make the two
mutually dependent.
"""

from __future__ import annotations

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
from eulen.accounts.errors import ApiError, ErrorCode, ErrorResponse, handle_api_error
from eulen.accounts.identity import (
    LAUNCH_PROVIDER,
    IdentityProvider,
    IdentityProviderNotConfiguredError,
    IdentityVerificationError,
    OidcIdentityProvider,
    VerifiedIdentity,
)
from eulen.accounts.models import (
    DEFAULT_LANGUAGE,
    Language,
    Major,
    Role,
    University,
    User,
    UserIdentity,
)
from eulen.accounts.router import router

__all__ = [
    "DEFAULT_LANGUAGE",
    "LAUNCH_PROVIDER",
    "PUBLIC_PATHS",
    "AccountsRuntime",
    "ApiError",
    "ConsumingPrincipalDep",
    "Entitlements",
    "ErrorCode",
    "ErrorResponse",
    "IdentityProvider",
    "IdentityProviderNotConfiguredError",
    "IdentityVerificationError",
    "Language",
    "Major",
    "OidcIdentityProvider",
    "Principal",
    "PrincipalDep",
    "Role",
    "University",
    "User",
    "UserIdentity",
    "VerifiedIdentity",
    "handle_api_error",
    "require_credit_consumption",
    "require_principal",
    "router",
    "runtime_of",
]
