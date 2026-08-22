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

No code yet: Phase 1 establishes the boundary, not the contents.
"""
