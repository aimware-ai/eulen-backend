"""Identity, accounts, onboarding, entitlement and metering.

§1 area 1 — §5, §18, §19 (plan state, institutional seats).

End-user auth behind the `IdentityProvider` interface, the profile and the academic catalogue it
is picked from, plan state, institutional seats, the credit engine and its ledger, and the
deny-by-default authorization dependency every other package depends on.

**Nothing outside this package knows an identity provider exists** (§5.2). Every other
package receives a resolved `user_id`. That is what makes Supabase Auth a launch choice
rather than a lock-in (§32.4, §32.67): migrating providers is one interface
implementation plus a `user_identities` backfill, not a re-keying of the database.

**Metering is here because §1 assigns §18 to this area**, and because the entitlement
resolver and the credit check answer the same question at two levels of detail. The
overage *balance* is here for the same reason: §18.7 puts it inside the enforcement check
order, so it is read on every refused request. The overage *purchase* is `billing`'s.

**What a student is told when they are refused is worded here** (`copy.py`), in both languages
(§22.1). This is the package that owns `users.preferred_language`, and `security` can then return
decisions without depending on it.
"""
