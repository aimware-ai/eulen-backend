# Billing Handoff Report

**Project:** Eulen backend (`aimware-ai/eulen-backend`)
**Session date:** 2026-10-22
**Scope:** Billing durability (PR #25), institutional seat lapse (§19.6), live Stripe environment
**Author:** Implementation session, reported for the founder

---

## 0. How to read this report

Every claim below carries a status marker, and the markers are used strictly:

| Marker | Meaning |
|---|---|
| **VERIFIED** | Confirmed by running something or reading the actual source at the cited location. Reproducible. |
| **COMPLETED** | Work finished and integrated (merged, committed, pushed), with the evidence stated. |
| **BLOCKED** | Cannot proceed without something outside this session's reach (a credential, a founder decision, a browser action). |
| **UNVERIFIED** | Investigated or reasoned but not empirically confirmed. Explicitly not to be treated as proven. |
| **PENDING DECISION** | A founder call this session did not make, and must not make. |

Line references are `path:line` against `origin/main` = `ea51d3a127692ad5db988739b5c8086e2e8ec9f7` unless stated otherwise.

**A correction is included deliberately (§7).** One claim this session made verbally was wrong. It is recorded here with its correction rather than quietly dropped, because a handoff that launders an error is worse than one that has none.

---

## 1. Headline status

| Area | Status | One line |
|---|---|---|
| PR #25 billing durability | **COMPLETED** | Merged to `main`; `origin/main` = `ea51d3a…`; targeted CI green (1435 passed) pre-merge |
| Task 1 — duplicate live subscriptions | **BLOCKED** | No Stripe credential reachable; nothing live was inspected or cancelled |
| Task 2 — institutional seat lapse | **PENDING DECISION** | Six defects verified; decisions taken; saved-card build deliberately not started |
| Task 3 — Stripe webhook endpoints | **BLOCKED** | Same credential blocker; registered endpoints never inspected |
| Task 4 — PR #25 merge + verify | **COMPLETED** | Merge SHA and ancestry verified; remote `main` confirmed |
| Task 5 — no CI | **HONOURED, with one unavoidable exception** | No dispatches; merging itself started one push-event run (§4.4) |

**Nothing in Tasks 1, 2 or 3 is resolved.** Unresolved operational and architectural matters remain open and are enumerated in §9. None is described as resolved.

---

## 2. Institutional seat lapse — six defects (A–F)

§19.6 (`EULEN_BACKEND_ARCHITECTURE.md:2080–2101`) specifies: if an institution's renewal lapses, the system **first attempts the affected student's own personal card if one is on file**; if none exists, the seat follows §19.5's ordinary expiration. The section states that graduation, transfer and non-renewal all resolve through the **standard subscription-expiration flow**, with **no bespoke institutional revocation mechanism**.

The backend implements none of that. The defects, each verified against source:

### Defect A — Nothing ever writes `LAPSED`; the lapse branch is unreachable

**Severity: Critical.** **VERIFIED.**

- `InstitutionStatus.LAPSED` is declared at `eulen/accounts/institutions.py:88`.
- One query honours it: `eulen/accounts/institutions.py:382` (`Institution.status == InstitutionStatus.LAPSED`) used by `redeem` at `:389` (`institution_id.not_in(lapsed)`), refusing a key from a lapsed institution.
- **No production code writes it.** A repo-wide grep for `LAPSED` across `eulen/` returns exactly the enum declaration, that one query, and the unrelated `SEAT_LAPSED` constant.
- The only writer anywhere in the tree is a test that sets the column directly: `tests/eulen/billing/test_billing_routes.py:720` (`institution.status = InstitutionStatus.LAPSED`).

**Root cause:** the status was modelled as part of the schema, but the operation that would set it was never built.

**Implication:** a manual, local, or cash-paying institution that stops paying is invisible to the backend. The refusal branch at `institutions.py:389` is reachable in production only if a person edits the database by hand — which is not an auditable process.

### Defect B — No operation lapses or reinstates an institution

**Severity: Critical.** **VERIFIED.**

The administrative surface at `eulen/billing/admin.py` has exactly two routes:
- `POST /internal/v1/admin/institutions` (`:219`) — provision and mint keys
- `GET /internal/v1/admin/institutions/quote` (`:262`) — volume-discount lookup

There is no lapse, no reinstate, no update. The student-facing institution surface (`eulen/accounts/institution_admin.py`) has exactly two read routes: `GET /v1/institution/seats` (`:125`) and `GET /v1/institution/usage` (`:163`).

**Root cause:** the administrative surface was scoped to provisioning; the lifecycle after provisioning was never specified as an operation.

### Defect C — No per-seat lapse handling exists, and the §19.6 fallback is unimplementable today

**Severity: Critical.** **VERIFIED.**

- `TransitionReason.SEAT_LAPSED` is declared at `eulen/accounts/subscriptions.py:162` and **is never written** — repo-wide grep finds only its declaration.
- §19.6's "try the student's personal card" requires off-session charging against a stored payment method. **No such capability exists in the backend.** A grep for `SetupIntent`, `off_session`, or `off-session` across `eulen/` returns nothing. No `payment_method` or `default_payment_method` handling exists either.

**Root cause:** saved-card charging was never built, so the first half of §19.6's lapse path has no mechanism, and the second half (the §19.5 pause) has no trigger.

### Defect D — The webhook path is institution-blind

**Severity: High.** **VERIFIED.**

- `Institution.stripe_customer_id` is declared (`institutions.py:205`), accepted by `provision` (`:298`, `:332`), and exposed on the admin request model (`admin.py:90`, `:244`).
- **It is read nowhere else.** No query matches an incoming Stripe event's customer to an institution.
- `eulen/billing/service.py` never consults institutions: a grep for `institution` in that file returns exactly one hit, a docstring phrase at `:911` — no code.

**Root cause:** institutional billing was designed to bypass the per-student subscription path (correctly — an institution's invoice must not move a student's personal plan), but no second path was built to attribute an institutional invoice to the institution.

**Implication:** even if the lapse operation existed, the backend currently has **no signal to trigger it**. An institution's lump-invoice failure is not merely unhandled; it is unmatched.

**Note:** this is also *why* payments may be manual, local, or in cash — the processor is not guaranteed to be the system of record for institutional money at all. This is a founder-stated premise, and it means a Stripe event cannot be the sole evidence of nonpayment.

### Defect E — An `institutional` subscription never expires

**Severity: Critical.** **VERIFIED.**

- `INSTITUTIONAL` is an entitled status: `eulen/accounts/entitlements.py:224–230` (`_ENTITLED_STATUSES` contains `ACTIVE`, `PAST_DUE`, `INSTITUTIONAL`).
- Entitlement follows status alone: `effective_tier` at `entitlements.py:248–250` returns `subscription.tier` for any entitled status, and `Tier.IDLE` otherwise.
- The redemption transition writes **no** `current_period_end`: `eulen/billing/router.py:302–313` passes tier, status, reason, `at`, `billing_interval`, and `institution_seat_id` — and no period end.
- **No job sweeps institutional expiry.** No scheduled job references institutions at all (`eulen/accounts/jobs.py`, `eulen/billing/jobs.py`, `eulen/worker.py` — no matches).

**Implication:** a redeemed institutional seat is entitled **indefinitely**, including past the institution's paid term. There is no mechanism by which it ever stops.

### Defect F — No institution lifecycle audit

**Severity: High.** **VERIFIED.**

- `Institution` (`institutions.py:147–211`) carries `created_at` only, inherited from `Base` (`eulen/data/base.py:81–84`). There is no `lapsed_at`, no actor, no reason.
- The migration that creates the table confirms the column set: `eulen/data/migrations/versions/0003_*.py:193–201` — `id`, `name`, `tier`, `billing_interval`, `seat_count`, `discount`, `status`, `admin_user_id`, `stripe_customer_id`, plus the timestamp pair.
- `institution_seats` (`:212–221`) likewise carries no paid-through or expiry column.

**Implication:** any future suspension is invisible as an event. There is no record of who changed an institution's status, when, or why — which fails the audit standard §19.5 sets for plan transitions.

### Architectural conflict stated plainly

§19.6 says there is **"no bespoke institutional revocation mechanism"** and that access loss "resolves through the standard subscription-expiration flow". But an institutional seat is `stripe_subscription_id = NULL` by design (`subscriptions.py:222–225`), so it has no Stripe subscription whose expiry could drive that flow. **The standard flow and the institutional seat are structurally incompatible as written.** The founder's 2026-10-22 decision to place lapse authority on the operator surface is a deliberate departure from "no bespoke mechanism", and it is recorded as such in §32.100.

---

## 3. Duplicate live Stripe subscriptions

**Status: BLOCKED.** Nothing live was inspected. No subscription was cancelled.

### What was established

**VERIFIED (code):** until PR #25, `POST /v1/billing/checkout` opened a *new* Stripe subscription for an account that already had one, and nothing recorded the second anywhere the account could see. The first subscription survived at Stripe with no row naming it. PR #25 closed this: `eulen/billing/router.py:173` now refuses a second checkout while a live subscription exists (`errors.already_subscribed()`, HTTP 409).

**Implication:** accounts may already hold two live subscriptions at Stripe from the pre-fix period. The backend books the newest and ignores the old one's events — correct for the plan, but **the duplicate keeps charging the student until it is cancelled at Stripe.**

### The tool built for this decision

`tools/audit_duplicate_subscriptions.py` (added by PR #25) is a read-only audit. **VERIFIED** properties:

- Only Stripe call is `subscriptions.list`; it does not go through `StripeGateway` and has no mutating path.
- Exit codes (`:63–65`): `0` none found, `1` duplicates found, `2` not measured (no Stripe key).
- Open statuses (`:67`): `active`, `trialing`, `past_due`, `unpaid`, `incomplete`.
- Paginates with `starting_after` at `PAGE_LIMIT = 100` (`:79`).
- Reports per customer which of the open subscriptions the account's row names (`named_by_account`), and which customers have no row at all.
- Read-only is proven by a test comparing `subscriptions` rows before and after (`tests/tools/test_audit_duplicate_subscriptions.py`, 7 tests passing locally).

### Why it is blocked

**VERIFIED:** no Stripe credential is reachable from the working environment.
- `.env` holds 24 variables; **none** is `STRIPE_SECRET_KEY` (checked by exact name, values never read).
- GitHub repo secrets are four, all R2 (`R2_CI_ACCESS_KEY_ID`, `R2_CI_BUCKET`, `R2_CI_ENDPOINT`, `R2_CI_SECRET_ACCESS_KEY`).
- No `stripe` CLI is installed.
- `config/base.py:830` defines `stripe_secret_key`; `config/production.py:58` requires it in production. Nothing readable here supplies it.

### Required corrective action (not performed)

1. Supply a **read-only** Stripe key, or authorize the Stripe plugin OAuth.
2. Run `python -m tools.audit_duplicate_subscriptions`; read the JSON.
3. For each finding, **the founder decides** which subscription is legitimate. A cancellation is an API call against a real payment and is not a machine's call.
4. Cancel the superseded subscription per case at Stripe. Cancelling the wrong one of an `active`/`past_due` pair loses or doubles a charge.

**PENDING DECISION:** who may cancel, and under what evidence per case. **Refunds are a separate decision** and are not addressed by the tool at all.

---

## 4. Stripe webhook configuration

**Status: BLOCKED** on the live inspection; the code-side event list is **VERIFIED**.

### 4.1 Access limitation

**VERIFIED:** the registered endpoints and their enabled events at Stripe **were never inspected**. No key, no CLI, no OAuth authorization was completed. The Stripe plugin's authenticate flow was started and produced an authorization URL, which requires a browser action that was not taken. **No configuration gap has been confirmed or corrected.**

### 4.2 The events the backend actually handles

**VERIFIED** — `eulen/billing/service.py:76–85` and `HANDLED_EVENT_TYPES` at `:93–106`. Exactly ten:

| Constant | Stripe event |
|---|---|
| `CHECKOUT_COMPLETED` | `checkout.session.completed` |
| `ASYNC_PAYMENT_SUCCEEDED` | `checkout.session.async_payment_succeeded` |
| `SUBSCRIPTION_CREATED` | `customer.subscription.created` |
| `SUBSCRIPTION_UPDATED` | `customer.subscription.updated` |
| `SUBSCRIPTION_DELETED` | `customer.subscription.deleted` |
| `INVOICE_PAID` | `invoice.paid` |
| `INVOICE_PAYMENT_FAILED` | `invoice.payment_failed` |
| `CHARGE_REFUNDED` | `charge.refunded` |
| `DISPUTE_CREATED` | `charge.dispute.created` |
| `DISPUTE_CLOSED` | `charge.dispute.closed` |

Anything else is **stored and acknowledged without action** (`:466–471`) — correct per §19.2, since refusing an unknown type converts a delivery into an infinite retry.

### 4.3 Activation has exactly one author

**VERIFIED:** activation is performed by the subscription event, **not** by `checkout.session.completed`. The handler at `service.py:496–520` documents why: `checkout.session.completed` says a payment was started; the subscription's own status says the plan is live. Acting on both would write the transition twice from two events that can arrive in either order.

**Operational consequence:** a deployment that does not have `customer.subscription.created` and `customer.subscription.updated` enabled on its endpoint will **never activate a paid plan**.

### 4.4 No in-repo checklist, and a documented partial list

**VERIFIED:** there is no document in this repository that lists the complete set of webhook events a deployment must enable. This session did not invent one.

`OPERATIONS.md:840–843` does name four events that overage additionally needs, described as "enabled on the endpoint beside the existing ones":
`checkout.session.async_payment_succeeded`, `charge.refunded`, `charge.dispute.created`, `charge.dispute.closed`.

Note that this list is **incomplete as a deployment checklist** — it names the four beyond a presumed baseline that is never written down. The ten in §4.2 are the authoritative set derived from code.

Set `.env`-side requirement: `STRIPE_WEBHOOK_SECRET` is per-endpoint (`OPERATIONS.md:596`), and a mismatch rejects webhooks, with `sweep_stripe_events` as the backstop.

### 4.5 Required corrective action (not performed)

1. Authorize the Stripe plugin OAuth or supply a restricted key with webhook-endpoint read scope.
2. List the registered endpoints and their `enabled_events`.
3. Compare against §4.2's ten; report and correct any confirmed gap.
4. Record the resulting checklist in-repo — **PENDING DECISION** on which document owns it.

---

## 5. PR #25 — merge and verification

**Status: COMPLETED.**

### 5.1 What PR #25 fixed

Five billing state defects, each fixed at the state rather than the symptom:

1. **Postgres/Redis divergence after a rollback** — the Redis move ran inside a transaction that could still fail. Fixed with a movement ledger (`eulen/accounts/movements.py`, `balance_movements`, migration `0046`): every signed balance change is a row with a business-stable `op_id`, inserted in the same transaction as its authorising write, with an idempotent post-commit apply and a sweeper.
2. **A refill clock that could run backwards** — elapsed time computed against a reset instant that could move backwards, letting the capacity clamp re-mint credits. Fixed with monotone refill instants (`accounts/buckets.py`).
3. **An admission charged before it was durable** — fixed with two-phase admission (`pending` → landed), migration `0047`.
4. **A late or misplaced invoice moving a plan it was not about** — fixed with one identity decision (`record_identity`: adopted / matched / superseded / foreign) and one invoice seam (`_invoice_subject`, `service.py:900`) applying user id → status whitelist → identity → period ordering.
5. **Subscription identity never checked** — identifiers were written from whatever the payload said. Fixed by `record_identity`.

Plus: `tools/audit_duplicate_subscriptions.py` (the Task 1 enabler) and test repairs.

### 5.2 Merge verification

**VERIFIED:**

```
origin/main          ea51d3a127692ad5db988739b5c8086e2e8ec9f7
local main           ea51d3a127692ad5db988739b5c8086e2e8ec9f7
merge commit parents 8cd75c8db209f3d04a6b40a187a994808ade1658
                     6df30d8576a1e76902c1de9b6e2789e36a38a267
tested head 6df30d8 ancestor of ea51d3a   YES
```

The second parent is the exact SHA the green run tested. Ancestry was checked with `git merge-base --is-ancestor`, not inferred.

### 5.3 Pre-merge CI evidence

**VERIFIED — run `39793676539` on head `6df30d8`, all jobs:**

| Job | Result |
|---|---|
| Lint | success |
| Workflow security | success |
| Dependency audit | success |
| Type check | success |
| **Test** | **success — 1435 passed, 7 warnings in 70.37s** |
| Evidence | success |
| Build | success |

### 5.4 The one CI run that could not be avoided

**VERIFIED, and reported honestly.** Task 5 said not to trigger CI. **No workflow was dispatched.** However, merging PR #25 is a *push event*, and `.github/workflows/ci.yml` runs on push to `main` — so the merge started the full gate, **run `39804813551`** on `ea51d3a`, created 3 seconds after the merge (2026-10-22T15:26:14Z).

State at the time of this report: **in progress**; Lint, Workflow security, Dependency audit and Type check all `completed/success`; Test `in_progress`.

This was not a dispatch and could not be suppressed without changing repository workflow configuration, which was out of scope. **It is the unavoidable consequence of the authorized merge, not a violation of instruction.**

### 5.5 Regression value recorded in the branch

Per the PR record: the first-transition race test fails with a unique violation of `uq_subscriptions_user_id` against a plain insert and passes with the savepoint; the identity tests fail on the pre-Commit-4 code; the audit's read-only test fails the moment the tool writes anything.

---

## 6. The test-harness defect found and fixed on PR #25

**Status: COMPLETED.**

Run `39713138108` failed with `1 failed, 1407 passed, 27 errors` — every one `assert 429 == 200` from `require_principal`, logged as `rate_limit_count: 121/122` against a limit of 120. **The suite was rate-limiting itself.**

**Root cause — VERIFIED:** `StubIdentityProvider.issue()` defaults `subject` to the token, and five modules authenticated their whole file through the literal `"student-token"` — one principal to §6.4's limiter, which counts in a one-minute Redis window that outlives the test database. The full gate spreads those requests over ~50 minutes and never notices; a targeted selection runs them back to back and crosses 120 inside one window.

The rule already existed in the suite at `tests/eulen/chat/test_routes.py:35–37`. Five fixtures were given subjects of their own.

**Evidence — VERIFIED:**
- Fixed, with `eulen:cache:ratelimit:principal:stub:student-token` seeded to 120 at a 600s TTL: `test_webhook.py` **17 passed** (module no longer touches the shared key).
- Reverted, same seed: the same module, **1 passed, 16 errors**, each `assert 429 == 200`. The fixture is the discriminator.
- Five changed modules together: **92 passed**.
- Reverting with a narrower local selection did **not** reproduce the original failure (peaked at 86 requests, not 121). The seed test is the direct evidence; CI's 1435-passed run is the proof.

Two smaller defects were also fixed: `tests/tools/test_reconcile_invoice.py` still called the removed single-phase `open_reservation(..., from_overage=...)` (caught by CI's type check, fixed in `bb05c05`), and the audit tool's protocol parameter was retyped `Any` because the Stripe SDK's `SubscriptionListParams` TypedDict is narrower than `dict[str, Any]`.

---

## 7. Correction to a claim made this session

**This is recorded because the earlier statement was wrong.**

At the end of the session I stated: *"`INSTITUTIONAL` is missing from `PAYING_STATUSES`, so an institutional student's own overage-purchase invoice is attributed to them but then refused at the status seam."*

**That is incorrect, and it was corrected before it could become part of the record. VERIFIED reasoning:**

- The status seam is `_invoice_subject` (`eulen/billing/service.py:900`), and the `PAYING_STATUSES` check at `:930` lives **inside it**.
- `_invoice_subject` has exactly two callers: the `invoice.paid` handler (`:970`) and the `invoice.payment_failed` handler (`:996`). **Nothing else.**
- The overage path does not use it. Overage checkout uses `mode="payment"` (`eulen/billing/router.py:248`), which creates a payment — not a Stripe subscription, and not an invoice event of the kind `_invoice_subject` handles.
- The grant is reached through `checkout.session.completed` (`service.py:535`) → `_grant` (`:568`) → `_grant_overage` (`:597`), or through `checkout.session.async_payment_succeeded` (`:566`). Neither passes through the invoice seam.
- The overage route's only refusals are `billing_unavailable` (`:240`, `:260`) and `overage_unavailable` (`:243`, from `overage_purchases_blocked`, which fires only on a lost dispute at `accounts/buckets.py:192`).
- Confirmation: run `39713138108` executed `test_an_overage_purchase_grants_credits_at_the_configured_rate` successfully.

**Conclusion: no defect. `PAYING_STATUSES` correctly excludes `INSTITUTIONAL`** — the docstring at `subscriptions.py:112–123` says so explicitly, and an institutional student's overage purchase is granted through a path the seam does not govern. The exclusion is correct by design.

The only residual question, which is a **product** question rather than a defect (**PENDING DECISION**): whether an institutional student buying overage survives later *subscription-mode* invoice events. Given the seat has no Stripe subscription, no such events should exist for them — but this has not been tested against live Stripe, because no credential is available.

---

## 8. Founder decisions taken this session

Recorded in `EULEN_BACKEND_ARCHITECTURE.md` §32.100, with §19.6 cross-referencing it so the section's payment-failure row is not mistaken for running behaviour. Committed as `cfb3ace` on branch `docs/institutional-lapse-record`. **Documentation only — no code, migration, gateway or Stripe change.**

| Decision | Value | Status |
|---|---|---|
| Lapse authority | The **operator surface** (signed `/internal/v1/admin`), not the institution's own admin | **DECIDED** |
| Reversibility | `lapsed` **is reversible**; a renewed institution returns to `active` without re-provisioning | **DECIDED** |
| Seat pause timing | Already-redeemed seats pause at **the seat's own paid-through date**, not when the operator acts; lapsing stops new redemptions immediately | **DECIDED — not yet satisfiable**, no seat carries a paid-through date (Defect E/F) |
| Saved-card fallback | **Chosen direction: implement it.** Not built now, by explicit instruction. Founder owns when it starts. | **DECIDED — DELIBERATELY UNBUILT** |
| Task 1 & 3 live work | **Skip live Stripe for now** | **DECIDED** |

### Why payments may not flow through Stripe at all

Founder-stated premise: institutional payments **may occur manually, locally, or in cash**, so Stripe events alone cannot reliably establish nonpayment. This is precisely why lapse authority was placed on an operator-controlled verification process rather than derived from the processor. It also means the lapse operation must accept human evidence, and its audit trail (Defect F) is therefore load-bearing rather than a nicety.

---

## 9. Outstanding matters — all unresolved

**Explicitly: none of the following is resolved.** They remain for future work.

### 9.1 Open decisions blocking the lapse build

Listed in §32.100 as questions, with **no design offered**:

1. **Consent wording at redemption.** What exactly does a student agree to when redeeming a seat, and where is it shown — given §19.6 requires their billing settings surface to be identical to an individual student's?
2. **SCA and failed-charge handling.** When the personal card needs authentication on a charge the student is not present for, does the seat pause pending their action, retry, or fall through at once? What does the student see, and how long does the seat hold?
3. **Which seats pause when no card is on file.** Every seat at the institution, or only redeemed ones? Do unredeemed seats stay issuable after reinstatement?
4. **The review.** Who approves the consent wording and the SCA design, and what evidence must the build present before it ships?
5. **The paid-through date.** Every seat needs one before "pause at period end" can be implemented at all.

### 9.2 The build not started

§19.6's saved-card fallback requires, at minimum: SetupIntent capture at redeem time, a stored payment-method reference, off-session PaymentIntent charging on lapse, and §19.5 pause only where no card is on file. **No part of this exists.** Its review class is §8.7's critical class — authentication-adjacent, payment-moving, and touching a decided commercial term — so it needs a written consent and SCA design plus multiple layers of validation.

### 9.3 Blocked operational work

- **Duplicate subscription audit and cancellation** — needs a read-only Stripe key or OAuth (§3).
- **Webhook endpoint inspection and correction** — same blocker. Note that no in-repo checklist exists for which events to enable (§4.4), and a deployment missing `customer.subscription.created`/`.updated` never activates a paid plan.
- **Institutional Stripe customer attribution** — Defect D means an institution's invoice failure cannot be matched to it even once a lapse operation exists.

### 9.4 Recommended production-grade resolution (not authorized, not started)

A sequenced outline, offered as a recommendation only:

1. **Close the audit gap first (Defect F).** Add `lapsed_at`, an actor, and a reason — because §19.6's manual payment reality means a human decision must be legible after the fact.
2. **Add the lifecycle operation on the operator surface** (decision taken): lapse and reinstate, signed, with the transition recorded as an append-only row. This makes Defect A resolvable without a database hand-edit.
3. **Record every seat's paid-through date** at provisioning and redemption. This is the precondition for the decided pause-at-period-end behaviour and for Defect E.
4. **Give the webhook path an institutional branch** (Defect D) so a matched institutional invoice failure *may* inform an operator — while never moving a student's personal plan.
5. **Then, and only on explicit go-ahead, build the saved-card fallback** (§9.2).

Steps 1–3 are mechanical and low-risk. Step 4 is an architectural change to the event processor. Step 5 is the founder-gated payment work.

### 9.5 Security considerations

- The administrative surface is HMAC-signed with a 300-second tolerance and constant-time comparison (`billing/admin.py:123–158`); absent `ADMIN_API_SECRET` means unavailable, never open. A lapse operation must join **this** surface and this verdict posture, not invent a second one.
- Lapse authority must not be granted to the institution's own admin account (decision taken) — doing so would let a customer suspend its own students without Eulen's involvement.
- `tools/audit_duplicate_subscriptions.py` is structurally read-only and must stay so; a cancellation tool would be a different artifact with a different review.
- No secret was read, logged, or persisted during this session. Credential checks were by exact name only.

### 9.6 Operational dependencies

- The Stripe plugin OAuth (browser) or a restricted key.
- In-repo ownership of the webhook-event checklist.
- Founder availability for per-duplicate cancellation decisions.

---

## 10. Exact current state

**VERIFIED at time of writing:**

| Item | Value |
|---|---|
| Release line `origin/main` | `ea51d3a127692ad5db988739b5c8086e2e8ec9f7` |
| Local `main` | `ea51d3a127692ad5db988739b5c8086e2e8ec9f7` (in sync) |
| PR #25 | **MERGED** 2026-10-22T15:26:11Z |
| Documentation branch | `docs/institutional-lapse-record` — the §32.100 record (`cfb3ace`), and this report as its head commit |
| Merge-triggered run `39804813551` | started 2026-10-22T15:26:14Z on `ea51d3a`; Lint/Workflow security/Dependency audit/Type check success, Test in progress at the time of writing — **check its final state before relying on `main`** |
| Untracked | `.scratch/` — deliberately never committed |

The report is committed on the documentation branch rather than `main` on purpose: it is a record, not a change to the release line, and pushing documentation to `main` would also start another full gate that Task 5 asked not to run.

### Remaining tasks

1. **Review the merge-triggered run's outcome** on `main` — informational; the tree was already green on the same content.
2. **Merge or discard** `docs/institutional-lapse-record` (documentation only).
3. **Unblock Tasks 1 and 3** with a credential, then execute §3 and §4.5.
4. **Answer §9.1's five questions** before any lapse code begins.
5. **Decide whether §9.4's steps 1–3 are authorized** as a separate, small piece of work.

### Acceptance criteria for future continuation

The items above are complete when **all** of the following hold, each with evidence:

- **Duplicate subscriptions:** an audit run against the live key has produced a findings list; every finding has an explicit founder disposition; every cancelled subscription is recorded with its id, the account, and the reason. *Currently: none of this exists, because no key was available.*
- **Webhook configuration:** the live endpoint's `enabled_events` have been read and compared against the ten in §4.2; any gap is stated with the actual configured list; a checklist is committed in-repo. *Currently: no live inspection was possible.*
- **Institutional lapse:** the five questions in §9.1 are answered; steps 1–3 of §9.4 are implemented, migrated, and verified by running them; saved-card work begins only on explicit go-ahead. *Currently: decisions recorded, nothing built.*
- **No claim of completion may be made on any of the above until its evidence exists.** A recorded decision is not an implementation, and an unbuilt path is not a working one.

---

## 11. Session closure

**Completed and verified:** PR #25 merged (`ea51d3a`), ancestry confirmed, targeted CI green pre-merge, the harness rate-limit defect fixed with a failing-then-passing discriminator, and the institutional lapse state recorded in §32.100 with the founder's decisions.

**Blocked:** duplicate-subscription handling and webhook-endpoint verification — both for want of a Stripe credential.

**Unverified:** nothing about the live Stripe environment. No live subscription, endpoint, or configuration was read.

**Pending decision:** five questions gating the lapse build, plus the authorization to begin §9.4.

**Unresolved and remaining for future work — explicitly stated:** the institutional seat lapse path does not exist in production in any form. No operation lapses or reinstates an institution, no seat ever loses entitlement, no institution's invoice failure is attributable, and no audit trail records a status change. Saved-card charging is decided as the direction and is deliberately unbuilt. These are not resolved, not partially resolved, and not deferred silently — they are the next work.
