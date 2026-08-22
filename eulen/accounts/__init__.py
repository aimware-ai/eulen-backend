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
`entitlement_snapshots`, `institutions`, `institution_seats`, `device_signals` (§4.2).

No code yet: Phase 1 establishes the boundary, not the contents.
"""
