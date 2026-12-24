"""Security and abuse prevention.

§1 area 10 — §6, §21. Established in Phase 3 (signup-side abuse controls),
Phase 8 (the retrieval-side choke point) and Phase 12 (review).

Free-tier integrity at signup, and adversarial resilience across the product.

All three signup controls sit at signup so the rest of the product never feels
adversarial (§6): Turnstile, the email-verification gate, and server-side device-signal
correlation. Rate limiting lives here too and is **never conflated with credit
metering** (§6.4) — metering is an entitlement mechanism with honest user-visible
exhaustion copy; rate limiting is an infrastructure control that returns a bare `429`.

§21.4's retrieval-side choke point is the single function every byte of externally
fetched content passes through before it can become model-consumable text: SSRF guard
with resolve-then-validate-then-pin, anti-bot detection, hidden-content sanitisation,
then boilerplate extraction (§32.60).

**Phase 3 ships the signup-side half.** Turnstile verification at §6.3's checkpoint,
the email-domain classification of §5.1 and its scheduled list refresh, device-signal
correlation and its escalation ladder, and the Redis-backed rate limiter. §21.4's
retrieval-side choke point shipped in Phase 8.

**Phase 12 added §21.7's transport and application hardening** — explicitly configured
CORS and a strict security-header set, in `headers.py`. The ASGI-layer request-body bound
lives beside them in `body_limit.py` (numbat F4). Both are here rather than in
`observability` for the reason this package exists: they are security controls, and
`observability` holds the layer everything emits through rather than any policy of its
own.

**Nothing here decides what a student is told.** This package returns decisions — a
ladder rung, a classification, an allow-or-not — and the `accounts` package renders the
user-visible, bilingual copy for them (§22.1). That direction is deliberate: it keeps
every authored string in the package that owns `users.preferred_language`, and it keeps
this package free of any dependency on `accounts`, which depends on it.

Owns `device_signals` and `disposable_domains` (§4.2, §5.1).
"""
