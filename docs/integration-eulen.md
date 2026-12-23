# Eulen platform analytics — webhook integration contract (v1)

**Established:** Phase 4 — Asynchronous Ingestion
**Audience:** the Track B (Eulen) backend team, and anyone extending this feed
**Authority:** `AIMWARE_BACKEND_ARCHITECTURE.md` §7.2 and §14.2 require this backend to define
and publish the complete contract, since Track B does not exist yet (`AIMWARE_CONCEPT.md` §2.1)
and this feed therefore has no counterparty to negotiate with at build time. This document *is*
that contract. Track B implements against it; this backend does not change to match Track B —
the dependency direction is deliberately one-way.

This is the one integration in this backend with no live end-to-end verification at release
(`ARCH §14.2`): it is verified here against a signed-payload test harness and a contract test
double (`tests/ingestion/test_eulen_webhook.py`) until Track B ships and can be exercised for
real.

---

## 1. Versioning

This document describes **schema version 1**. Every envelope (§2) carries `schema_version`
explicitly rather than it being implied by the endpoint URL or a header, so a future v2 can be
introduced additively — this backend can support both simultaneously for as long as needed,
and nothing about v1 senders breaks the day v2 is defined.

**Unknown event types are stored and acknowledged, never rejected** (§3). This is what lets
Track B extend the vocabulary in §4 without a corresponding change here, and without risking a
retry storm from this backend refusing a type it does not yet recognise.

---

## 2. Endpoint

```
POST /webhooks/eulen/
Content-Type: application/json
X-Aimware-Signature: t=<unix-timestamp>,v1=<hex-encoded-hmac-sha256>
```

The response is **`200 OK`** on any envelope that is correctly signed and carries a usable
`event_id` (§3) — including one whose `event_type` this backend does not recognise (§1). Any
other status means the delivery was **not** accepted and must be retried:

| Status | Meaning |
|---|---|
| `200` | Accepted. Do not retry. |
| `400` | Signature missing/invalid, or the envelope is malformed (not JSON, or no usable `event_id`: missing, not a string, empty, longer than 255 characters, or containing U+0000). Retrying with the same body will fail identically — this is a sender-side bug, not a transient condition. |
| `429` | Rate limited. Retry after a backoff; a limiter here is defensive, not expected to trigger under normal delivery volume. |
| `503` | This backend has no shared secret configured yet (pre-launch state only). Retry later. |

## 3. Envelope

Every request body is one JSON object:

```json
{
  "schema_version": 1,
  "event_id": "mvp_01J9X8Q2F6ZK3N7C4T5W6Y7B8D",
  "event_type": "usage.window_summary",
  "occurred_at": "2026-08-09T23:00:00Z",
  "data": { "...": "event-type-specific, see section 4" }
}
```

| Field | Type | Required | Notes |
|---|---|:--:|---|
| `schema_version` | integer | ✅ | `1` for this document. |
| `event_id` | string | ✅ | **Globally unique across every event this sender ever sends.** This is the idempotency key (`ARCH §8.3`) — a redelivery of the same logical event **must** reuse the same `event_id`, and a new logical event must never reuse one. Recommended: a ULID or UUIDv4, prefixed for readability (`mvp_...` above is illustrative, not required). Max length 255. |
| `event_type` | string | ✅ | One of §4's vocabulary, or a future value this backend does not yet recognise (§1). Max length 255. |
| `occurred_at` | string | ✅ | ISO-8601, UTC, e.g. `2026-08-09T23:00:00Z`. When the event happened on the Eulen side — distinct from delivery time, which this backend derives from the signature timestamp (§5) and its own receipt time. |
| `data` | object | ✅ | Event-type-specific. May be `{}` for an event type with no further detail. |

Nothing here is optional in the sense of "may be omitted" — `data` may be an empty object, but
the key itself must be present. A missing `event_id` is refused with `400` (§2); the envelope
is not stored at all in that case, because there is nothing to key the idempotency record on.

**Ordering is `occurred_at`, then `event_id`.** Where this backend reports the *current* value of
something (a user's plan, a component's health, an institution's seats), the event with the
latest `occurred_at` wins. When two events for the same user, component or institution carry the
same `occurred_at` instant, the one whose `event_id` sorts later wins. Delivery order never decides,
because this backend does not assume events arrive in order. If the order of two same-instant
changes matters, either give them distinct `occurred_at` values with sub-second precision, or use
time-ordered `event_id`s (a ULID, not a UUIDv4).

---

## 4. Event-type vocabulary (v1)

Derived from what `AIMWARE_CONCEPT.md` §3.3 item 4 requires this backend to report on: Eulen
**usage and health**, not product/feature content. Nothing here carries chat messages,
attachment content, or anything else that would make this backend a second store of product
data — that is explicitly out of Track A's scope (`CLAUDE.md` §3).

| `event_type` | Fires when | `data` shape |
|---|---|---|
| `user.registered` | A new Eulen account is created. | `{"user_id": str, "role": "student" \| "lecturer" \| "researcher" \| null, "university": str \| null, "major": str \| null, "institutional_email_detected": bool}` |
| `user.plan_changed` | A user's plan tier changes on the Eulen side. | `{"user_id": str, "previous_plan": "idle" \| "plus" \| "pro" \| "max" \| null, "new_plan": "idle" \| "plus" \| "pro" \| "max"}` |
| `usage.window_summary` | Periodic rollup of the dual rolling usage windows (`CONCEPT §4.6`). | `{"user_id": str, "window": "5h" \| "5d", "credits_used": number, "credits_limit": number, "overage_credits_used": number}` |
| `abuse.flag_raised` | A free-tier abuse control fires (`CONCEPT §4.8`: CAPTCHA, email verification, device fingerprinting, rate limiting). | `{"user_id": str \| null, "signal": "captcha_failed" \| "email_verification_failed" \| "device_fingerprint_reuse" \| "rate_limit_exceeded", "detail": str \| null}` |
| `system.health_snapshot` | Periodic platform health telemetry the Eulen backend wants surfaced on this backend's dashboard (Phase 5). | `{"component": str, "status": "ok" \| "degraded" \| "down", "detail": str \| null}` |
| `institution.license_activated` | An institutional/bulk license becomes active (`CONCEPT §4.6`; the licensing *mechanics* are still `[OPEN]` in the concept document, but this backend needs to know an activation happened regardless of how it was arranged). | `{"institution_id": str, "seats": number}` |

**Revenue and billing are not in this vocabulary.** Financial reporting is Stripe's feed
(`ARCH §7.3`), received directly from Stripe, not relayed through the Eulen backend. If a future
event type is added that duplicates a Stripe-sourced figure, this backend's aggregation
(Phase 5) treats Stripe as the sole source of truth for money — this vocabulary should not grow
a type that competes with it.

**This list is not closed.** Track B may need event types this document does not anticipate.
Per §1, an unrecognised `event_type` is stored and acknowledged, not rejected — add new types
to this table when they are defined, as an additive change to this document, without needing a
corresponding code change to the receiver itself.

---

## 5. Signature scheme

Mirrors Stripe's own webhook signature scheme byte-for-byte (`ARCH §6.3`: "mirroring Stripe's
pattern for consistency"). Implemented in `aimware.ingestion.eulen_signature`.

**Header:** `X-Aimware-Signature: t=<timestamp>,v1=<signature>`

- `t` — the Unix timestamp (seconds, integer) at which the sender computed the signature.
- `v1` — lowercase hex-encoded HMAC-SHA256, computed as below. The scheme name `v1` identifies
  the *signature scheme* (as Stripe's does) and is unrelated to this document's own `v1`
  versioning of the envelope schema (§1) — the two are independent numbers that happen to
  coincide today.

**Signed payload:** the ASCII string `f"{t}."` concatenated with the **raw request body bytes**
exactly as sent — not a re-serialization of the JSON, which could reorder keys or change
whitespace and produce a different signature for semantically identical content.

**Computation:**

```python
import hmac, hashlib

signed_payload = f"{timestamp}.".encode() + raw_body_bytes
signature = hmac.new(shared_secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
header = f"t={timestamp},v1={signature}"
```

**Verification (this backend's side):**

1. Parse `t` and every `v1=...` value from the header (more than one may be present, e.g.
   during a secret rotation window — the request is accepted if *any* matches).
2. Recompute the expected signature the same way, using the shared secret.
3. Compare using a **constant-time** comparison (`hmac.compare_digest` /
   `stripe.util.secure_compare`) — never `==`, which leaks timing information proportional to
   the number of matching leading bytes.
4. Reject if the timestamp is more than **300 seconds** (`DEFAULT_TOLERANCE_SECONDS`) in the
   past or the future. This bounds replay of a captured request and bounds how long clock skew
   between the two backends can be tolerated.

Any failure at any step is refused with `400` (§2), and **no event record is created** — a
rejected signature never touches the event store.

**Secret provisioning.** The shared secret is generated by whichever side stands up the
integration first and shared out of band (never over this webhook channel itself, and never
committed to source control in either repository). This backend reads it from
`EULEN_WEBHOOK_SHARED_SECRET` (`docs/conventions.md` §2.3).

---

## 6. Idempotency

At-least-once delivery is assumed, per standard webhook practice — this backend does not
promise to reject a truly duplicate delivery any differently from processing it once: it
promises the **effect** is the same either way (`ARCH §8.3`).

- `event_id` is a database-level unique constraint. A redelivery of the same `event_id` is
  acknowledged (`200`) without creating a second row or redispatching processing.
- Deliver events **at least once**, not exactly once, on your side too — if delivery fails or
  times out, retry the same `event_id` rather than fabricating a new one for what is logically
  the same event. Reusing the id is what makes the retry safe rather than a duplicate.
- There is no upper bound on how long after `occurred_at` a redelivery may arrive; this
  backend's retention has no scheduled purge tied to event age.

---

## 7. What this backend does **not** do with this feed

Recorded so the boundary reads as a decision, not an oversight (`CLAUDE.md` §3, §6.2):

- **No acknowledgement beyond the HTTP response.** There is no callback, no "processed"
  webhook sent back to Track B. A `200` response is the complete acknowledgement.
- **No request for missed events over this channel.** `ARCH §7.4`'s reconciliation job (Phase 5)
  is the resilience backstop for missed deliveries, and it works against Track B's own API —
  it does not ask this webhook receiver to resend anything, because this receiver never
  initiates outbound requests.
- **No synchronous response body beyond a status code.** The `200`/`400`/`429`/`503` status is
  the entire contract; do not parse the response body for anything.
