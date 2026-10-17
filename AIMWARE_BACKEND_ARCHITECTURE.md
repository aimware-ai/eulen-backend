# Aimware Labs — Marketing Website Backend Architecture

**Status:** Finalized architecture specification, describing the backend as built.
**Applies to:** The Aimware Labs marketing website backend (`aimware.ai`) — Delivery Track A, as scoped in `AIMWARE_CONCEPT.md` §3.3
**Does not apply to:** The Eulen backend (Track B) — a separate system, separately architected
**Document role:** This is the authoritative, implementation-ready backend architecture specification. Where `AIMWARE_CONCEPT.md` established *what* this backend is scoped to do, this document establishes precisely *how* it is built. Where another document touches the same subject, this one governs.

### How to read this document

Every decision below is tagged **[FINALIZED]**. This document carries no unresolved items: every choice it touches is decided here, with the reasoning stated so the choice is auditable rather than arbitrary. Where a decision was made directly by the founders, that is noted; where it was proposed and adopted, that is noted too — but both carry equal authority as finalized architecture.

Decisions are stated inline in the section they govern. **§14, §15 and §16 are the decision records** behind those settled at implementation depth: each entry states the technical constraint that determines the decision and the sections it governs. A tag of the form **[FINALIZED — §14.6]** is a cross-reference into one of those records; all such decisions carry identical authority to the rest.

**The staff interface.** Wagtail remains this backend's CMS engine — content models, revisions, workflow, permissions, preview, media, and the public headless content API — but its own admin UI is not mounted and is not the interface staff use. Every administrative surface, without exception, is served by the custom-built, non-indexable internal dashboard: this Django process serves it same-origin at `/dashboard/`, and `/api/admin/` backs it. The dashboard's own code lives in `aimware-frontend` and is built on Aimware's design tokens; only the serving origin is shared. Django's own admin is unmounted too, and `config/urls.py` is the authoritative list of every mounted surface. **[FINALIZED]**

---

## 1. Scope Boundary

This backend exists to support exactly four functional areas, per `AIMWARE_CONCEPT.md` §3.3:

1. Research content management (create, edit, review, publish)
2. News content management (create, edit, review, publish)
3. Legal page management (create, edit, review, publish)
4. Analytics and reporting (website analytics, Eulen platform analytics, Stripe financial reporting)

**It explicitly does not include:** end-user authentication for Eulen, chat functionality, product feature logic, or any capability outside the four areas above. This backend has no relationship to Eulen end-users whatsoever — its only connection to Eulen is a one-way analytics/event feed (§7.2). **[FINALIZED]**

---

## 2. Architectural Overview

The backend is a **Django + Wagtail** monolith, serving three roles simultaneously:

- A **headless CMS engine** for Research, News, and Legal content, retaining Wagtail's models, revisions, workflow, per-object permissions, preview machinery, media library, and public headless API while exposing no Wagtail admin routes
- A **lightweight API backend**, via Django REST Framework, for webhook ingestion (§7.2, §7.3), the authenticated staff administration contracts under `/api/admin/`, and the public OpenAPI schema for the webhook contract. Staff authentication remains in `django-allauth` (§6.1). **[FINALIZED — §14.6]**
- A **same-origin internal dashboard**, served at `/dashboard/` and backed by `/api/admin/`, surfacing content workflows and all three reporting feeds to authorized staff

This remains a deliberately **single, unified staff surface**: all staff-facing tooling lives in the same-origin dashboard, authenticated by the existing session and gated by Wagtail/Django's established permission substrate. Wagtail's stock admin and Django's admin are both unmounted. **[FINALIZED]**

Content is served to the public-facing marketing SPA via Wagtail's built-in headless API (`wagtail.api.v2`); the SPA itself is out of scope for this document.

---

## 3. Technology Stack Summary

| Layer | Choice |
|---|---|
| Language | Python **3.13** |
| Web framework | Django **5.2 LTS** |
| CMS | Wagtail (7.4.x) |
| API layer (non-content) | Django REST Framework (DRF) |
| API schema | drf-spectacular (OpenAPI) |
| Database | PostgreSQL |
| Object storage | **Cloudflare R2** (S3-compatible), via django-storages + boto3 |
| Content languages | English only — no localization framework (§15.1) |
| Static files | whitenoise |
| Auth | django-allauth (Google Workspace SSO) |
| 2FA | Enforced at the Google Workspace identity-provider level |
| Async processing | Celery + Redis |
| Payments | Stripe (official `stripe` Python SDK) |
| Website analytics | PostHog |
| Server-side HTTP client | `requests` (PostHog dashboard queries — §7.1, §10) |
| Error monitoring | Sentry |
| Dependency management | uv |
| Linting/formatting | ruff |
| Type checking | mypy + django-stubs |
| Testing | pytest, pytest-django, factory_boy, coverage |
| Pre-commit enforcement | pre-commit |
| CI | GitHub Actions |
| Deployment | Railway (Postgres + Redis add-ons) |
| WSGI server | gunicorn |

**[FINALIZED — full stack]**

**Runtime and framework versions.** **Django 5.2** is the 5.x LTS release, and is independently the minimum Wagtail 7.4.x accepts (`Django>=5.2`), so the CMS and framework constraints resolve to the same version with no tension. Django 6.x is deliberately **not** taken — this specification commits to an LTS line. **Python 3.13** is the runtime, chosen because every dependency in §10 supports it without exception. **[FINALIZED — §14.6]**

---

## 4. Content & Workflow Model

### 4.1 Content Types

Three Wagtail `Page`-derived content types, each living under its own index page in the Wagtail page tree:

```
RootPage
├── ResearchIndexPage
│   └── ResearchArticlePage (repeatable)
├── NewsIndexPage
│   └── NewsArticlePage (repeatable)
└── LegalIndexPage
    └── LegalPage (repeatable — ToS, Privacy Policy, and any future legal documents)
```

All three content types are modeled as Wagtail Pages rather than Snippets — this gives all of them native URL routing, per-page revision history, and workflow participation, rather than treating any of them as flat, non-hierarchical data. **[FINALIZED]**

`ResearchArticlePage` and `NewsArticlePage` use a full **StreamField** block set (headings, rich text, images, embeds, pull quotes, code blocks where relevant to Research). `LegalPage` also uses StreamField for consistency with the rest of the content model, but its field is **configured with** a narrower block subset — rich text, headings, and a document/link block. The constraint is enforced by the schema, not left to editorial convention: widening a StreamField later is trivial, whereas narrowing one after content exists is a migration with validation risk, so the restrictive reading is also the reversible one. **[FINALIZED — §15.5]**

**Authorship.** Research and News carry a byline referencing an **Author snippet** (name, role, biography, photo), distinct from Wagtail's `owner` field. §14.1 establishes that `owner` records a page's *creator*, not its author, so the two cannot be conflated: a page drafted by one staff member on behalf of another must credit the latter. Author is modeled as a Snippet rather than a Page because it is an auxiliary entity referenced *by* content, not one of the three content types — the "Pages, not Snippets" rule above governs Research, News and Legal only. **[FINALIZED — §15.4]**

### 4.2 Content Format

**Block-based structured content via Wagtail's StreamField** — not raw Markdown, not unstructured HTML/WYSIWYG. This was the natural consequence of adopting Wagtail: StreamField gives editors flexible, validated content layouts while keeping the underlying data structured (each block is typed and independently stored/rendered), which is materially better for a headless API consumer (the marketing SPA) than parsing free-form HTML. **[FINALIZED]**

### 4.3 Editorial Workflow

A **single, uniform two-stage moderation workflow applies identically across all three content types** — Research, News, and Legal follow the same process; there is no separate or heavier process for legal content. **[FINALIZED]**

```
Draft (Editor) → Submitted for Review → Reviewer/Publisher Decision
                                              ├── Approved → Published
                                              └── Rejected → back to Draft (with comments)
```

This is implemented using Wagtail's native **Workflow / WorkflowTask** system (Settings → Workflows), configured with a single `GroupApprovalTask` assigned to the Reviewer/Publisher group. This is not a hand-rolled state machine — it uses Wagtail's built-in moderation engine directly, which was the specific reason Wagtail was chosen over vanilla Django + DRF. **[FINALIZED]**

**Preview.** Because §2 serves content headlessly, no template would otherwise exist to render a page, and a reviewer would be approving content they cannot see — unacceptable for legal documents in particular. Each page type therefore ships a **minimal server-side preview template**: plain and unstyled, rendering the real StreamField content through Wagtail's native preview mechanism. Reviewers see structure and copy, not final design, which is what an approval decision requires. These templates exist solely for the moderation workflow; they are not a public-facing rendering layer, which remains the marketing SPA's responsibility. **[FINALIZED — §15.6]**

### 4.4 Revision History & Audit Trail

Every edit to every page (Research, News, Legal) is captured via Wagtail's built-in **page revision** system — a full version history per page, independent of publish state, viewable by Reviewer/Publisher and both admin roles. This is treated as a hard requirement for Legal pages specifically, given their audit-trail sensitivity, but applies uniformly to all content as a byproduct of using Wagtail's native revisioning rather than a custom-built alternative. **[FINALIZED]**

**Legal prior versions.** Revision history alone does not satisfy the legal audit-trail requirement, because replacing a live legal page's content in place would remove the previously published version from public reach. A **`LegalPageVersion`** model therefore sits *alongside* the revision system: it captures the outgoing `effective_date`/`body` of a superseded live legal page as structured fields, and is served through a public read surface. The record is additive — Wagtail revisions are never pruned. **[FINALIZED]**

---

## 5. Roles & Permissions Model

### 5.1 Role Definitions

Four roles, mapped directly onto Wagtail Groups plus Django-level permissions for non-content functionality:

| Role | Wagtail/Django Mapping |
|---|---|
| **Editor** | Wagtail Group with Add + Edit page permissions on Research/News/Legal collections; no Publish permission |
| **Reviewer/Publisher** | Wagtail Group with Add + Edit + Publish + Lock/Unlock permissions; assigned as the approver group on the moderation `WorkflowTask` |
| **Content Admin** | Wagtail Group with full page permissions (Add/Edit/Publish/Lock/Bulk-delete) across all content types, plus permission to override or force-progress workflow tasks; **no** access to Wagtail's Settings menu (Users, Groups, Workflows, Sites, Redirects) and no access to analytics/financial dashboards |
| **System Admin** | Full Wagtail "Administrator" access (Django `is_superuser` / Wagtail Administrator group) — everything Content Admin has, plus the Settings menu (staff accounts, group/role assignment, Workflow configuration, Sites, Redirects), infrastructure/integration configuration (Stripe keys, webhook secrets, PostHog project config), and analytics/financial dashboard access |

**[FINALIZED]**

### 5.2 Permission Matrix

| Capability | Editor | Reviewer/Publisher | Content Admin | System Admin |
|---|:---:|:---:|:---:|:---:|
| Draft/edit Research, News, Legal | ✅ | ✅ | ✅ | ✅ |
| Submit content for review | ✅ | ✅ | ✅ | ✅ |
| Review, approve, or reject submissions | ❌ | ✅ | ✅ | ✅ |
| Publish / unpublish content | ❌ | ✅ | ✅ | ✅ |
| Override / force-progress workflow | ❌ | ❌ (see §14.7) | ✅ | ✅ |
| View page revision history | ✅ (pages they can edit) | ✅ | ✅ (full) | ✅ (full) |
| Bulk delete content | ❌ | ❌ | ✅ | ✅ |
| Manage staff accounts & role assignment | ❌ | ❌ | ❌ | ✅ |
| Configure Workflow definitions | ❌ | ❌ | ❌ | ✅ |
| Manage infrastructure/integration settings (Stripe keys, webhook secrets, PostHog config) | ❌ | ❌ | ❌ | ✅ |
| View website analytics dashboard (PostHog) | ❌ | ❌ | ❌ | ✅ |
| View Eulen platform analytics dashboard | ❌ | ❌ | ❌ | ✅ |
| View financial/Stripe reporting dashboard | ❌ | ❌ | ❌ | ✅ |

**[FINALIZED]** — **Row 5's Reviewer/Publisher cell states the *design intent*, not the runtime outcome: as actually implemented, Reviewer/Publisher ends up with the same moderation actions as Content Admin, as an accepted consequence of a single-task workflow. §14.7 records why.**

**Revision-history scope for Editors.** The Editor row reads **"✅ (pages they can edit)"** because that is Wagtail's real boundary: `PageHistoryView.get_object` gates on `perms.can_publish() or perms.can_edit()` with no authorship check (verified in Wagtail 7.4.2, `wagtail/admin/views/pages/history.py:84–86`). **No authorship filter is built** — it would place custom code on a permission-check path, and Wagtail's `owner` field records only a page's *creator*, so a page an Editor substantially revised but did not create would be wrongly excluded. Revision history is fully available to Reviewer/Publisher, Content Admin, and System Admin, so the legal audit-trail requirement of §4.4 is unaffected. **[FINALIZED — §14.1]**

### 5.3 Dashboard Access Placement — Rationale

Analytics and financial dashboard visibility is scoped to **System Admin only**, not Content Admin. This follows directly from how the two admin roles were defined: Content Admin's mandate is "full control over Research/News/Legal" — a **content**-scoped role — while System Admin's mandate covers infrastructure-level and account-level settings, which is the more natural home for business/reporting visibility (analytics and financial data are operational/business concerns, not editorial ones). This placement was proposed during architecture design and adopted without objection; it is treated as finalized, not provisional. **[FINALIZED]**

### 5.4 No Separate Viewer/Read-Only Role

A dedicated read-only "Viewer" role (e.g., for founders or stakeholders who want dashboard visibility without content-editing rights) was explicitly considered and **rejected** — dashboard access is folded into what System Admin already sees, rather than introduced as a fifth role. If a genuine need for narrower, dashboard-only access emerges later, it would be introduced as a new role at that time; it is not part of this architecture. **[FINALIZED — explicitly decided against]**

---

## 6. Authentication & Access Security

### 6.1 Staff Authentication

**SSO via Google Workspace (OAuth 2.0)**, implemented with `django-allauth`'s Google provider. No self-hosted username/password credential store exists for staff accounts. **[FINALIZED]**

Rationale: for a small, closed staff group with legal-page publish access, SSO eliminates a second credential surface to defend, and centralizes offboarding — revoking a staff member's Google Workspace access immediately and completely revokes their access to this backend, with no separate deprovisioning step.

### 6.2 Two-Factor Authentication

2FA is **enforced at the Google Workspace identity-provider level**, not implemented as an in-application feature. The backend does not manage TOTP secrets, backup codes, or any second-factor state — that responsibility sits entirely with the IdP. **[FINALIZED]**

### 6.3 Additional Access Hardening

- **`django-cors-headers`** — the marketing SPA is a separate origin from this backend; CORS is explicitly configured rather than left permissive. `CORS_URLS_REGEX` is scoped to `^/api/v2/.*$` and `CORS_ALLOW_CREDENTIALS` is `False`. The dashboard is same-origin and authenticated by session cookie, so it needs no CORS or credential mechanism and stays outside that scope; no token infrastructure is built.
- **Rate limiting** — applied to authentication endpoints and all webhook receivers, **split by view type**: DRF's built-in **throttling classes** on the DRF webhook and API views, and **`django-ratelimit`** on the non-DRF `django-allauth` authentication views. Each tool is used where it is native, rather than bolting one mechanism onto a view type it was not designed for. Limits must be set high enough not to throttle legitimate webhook burst delivery — a limiter that drops real Stripe events is worse than none, since it converts a delivery into a retry. **[FINALIZED — §14.3]**
  - Both mechanisms count requests through Django's cache framework. Django's default `LocMemCache` is per-process, so under gunicorn's multi-worker model each worker would keep an independent counter and the configured limit would not actually hold across the process as a whole — silently undermining a control this section requires. The cache backend is therefore **Django's native Redis cache backend**, pointed at the same Upstash instance used for Celery (§8.2, §12). **[FINALIZED — §16.2]**
- **Webhook authentication** — every inbound webhook (Stripe, Eulen backend) must be cryptographically verified before processing:
  - **Stripe webhooks** are verified using Stripe's native signature verification (`stripe.Webhook.construct_event`), matching Stripe's own recommended pattern.
  - **Eulen backend webhooks** are verified using **HMAC-SHA256 signed payloads with a shared secret**, mirroring Stripe's pattern for consistency. This is a necessary security requirement inherent to accepting any inbound webhook, not a matter of preference — an unauthenticated webhook receiver is a direct attack surface. **[FINALIZED]**
- **Secrets management** — `django-environ`, with actual secret values held in Railway's environment configuration, never committed to source control.

---

## 7. Analytics & Reporting Architecture

### 7.1 Website Analytics — PostHog

**PostHog** is the adopted website analytics solution for `aimware.ai`. **[FINALIZED]**

PostHog is integrated client-side on the marketing SPA (event capture) and surfaced to System Admin through the dashboard's read-only reporting API, which queries PostHog's API.

PostHog was deliberately chosen over a narrower single-purpose analytics tool because of its **extensibility path**: if Eulen later emits its own events into the same PostHog project, website analytics and Eulen platform analytics can converge onto a single analytics backbone rather than remaining two entirely separate systems. This is an option preserved by the choice, not a requirement imposed by it — Eulen can continue reporting via its own mechanism if that proves preferable when its backend is designed. **[FINALIZED]**

### 7.2 Eulen Platform Analytics

Delivered to this backend via **real-time push**: the Eulen backend sends signed webhook events (§6.3) as usage/health events occur, rather than this backend polling Eulen's API on a schedule. **[FINALIZED]**

Incoming events are:
1. Received by a DRF webhook endpoint
2. Signature-verified (HMAC-SHA256, shared secret)
3. Handed to a Celery task for asynchronous processing and storage
4. Surfaced through the System-Admin-only dashboard reporting API

As noted in §7.1, this feed has a clear future path toward unification with PostHog if the Eulen backend is later configured to emit directly into the shared PostHog project instead of (or in addition to) this backend's own webhook receiver.

**Contract ownership.** The Eulen backend does not yet exist — Track B follows Track A (`AIMWARE_CONCEPT.md` §2.1) — so this feed has no counterparty to negotiate with at build time. **This backend therefore defines and publishes the integration contract**, versioned from v1: payload envelope, signature header format, timestamp semantics, and the complete event-type vocabulary. Track B implements against that published contract rather than the contract being derived from Track B later. Two consequences follow and are accepted: (1) unknown event types must be **stored and acknowledged, never rejected**, so Track B can extend the vocabulary without breaking this receiver or inducing retries; and (2) this is the one integration in this backend that cannot be verified end-to-end against a live counterparty before release — it is verified against a signed-payload harness and a contract test double until Track B ships. Every other integration (Stripe, PostHog) is verified live. **[FINALIZED — §14.2]**

### 7.3 Financial Reporting — Stripe

Delivered via **Stripe's native webhook system** — the standard, recommended integration pattern for Stripe, and the one push-based channel that was never in question. **[FINALIZED]**

- Stripe webhook events (subscriptions, invoices, payments, refunds) are received by a dedicated DRF endpoint
- Verified via `stripe.Webhook.construct_event` using the Stripe webhook signing secret
- Handed to Celery for asynchronous processing, keeping the webhook response fast and avoiding Stripe's retry-on-timeout behavior
- Aggregated and surfaced through the System-Admin-only dashboard reporting API, using the `stripe` SDK for any supplementary on-demand API calls (e.g., pulling a full invoice object beyond what a given webhook event includes)

### 7.4 Unified Ingestion Pattern

All three analytics/reporting feeds converge on the same underlying pattern: **push delivery, asynchronously processed.**

| Feed | Delivery mechanism | Verification | Processing |
|---|---|---|---|
| Website analytics | PostHog client SDK (browser-side capture) | PostHog project API key | PostHog-native; queried on-demand by dashboard panel |
| Eulen platform analytics | Webhook from Eulen backend | HMAC-SHA256 shared secret | DRF receiver → Celery task |
| Financial (Stripe) | Stripe webhook | Stripe signature verification | DRF receiver → Celery task |

Even though the architecture is push-based end-to-end, a **periodic reconciliation job** (Celery Beat, e.g. nightly) is retained as a resilience backstop for Eulen and Stripe feeds — webhooks can be missed, delayed, or fail delivery, and a scheduled reconciliation pass against each source's API catches drift without making polling the primary mechanism. This does not contradict the push-based decision; it is standard defensive practice layered underneath it. **[FINALIZED]**

---

## 8. Asynchronous Processing

### 8.1 Why Async Processing Is Required Even With a Push Architecture

Doing a webhook's *full* work synchronously — verifying its signature, parsing it, writing derived records, and running side effects before responding — risks slow responses under load, which causes the sending party (Stripe, the Eulen backend) to interpret the request as failed and retry it, compounding load and risking duplicate processing. The standard, correct pattern is: **verify → persist the raw envelope → acknowledge (HTTP 200) → hand off to a background worker for actual processing.** The middle step is one indexed insert and is what makes acceptance durable if the queue is unavailable; everything expensive happens in the worker. See §8.2. **[FINALIZED — §14.5]**

### 8.2 Architecture

- **Celery** as the task queue, **Redis** (Upstash, not a Railway add-on — §12, §16.1) as both the broker and result backend
- Webhook DRF views do two things synchronously, both cheap and fast: **signature verification**, then a **single insert persisting the raw verified envelope** keyed on the sender's event ID (§8.3). They then acknowledge with HTTP 200 and dispatch a Celery task for everything else — parsing, derived storage, aggregation, and side effects.

  **Why the raw envelope is persisted synchronously.** Assigning *all* storage to the Celery task would be unsafe: if Redis is unavailable at the moment a webhook arrives, the dispatch fails and the event is lost outright, even though it was successfully received and verified. Writing the raw envelope first makes acceptance durable independently of the queue — the event can always be reprocessed later from what was stored. It is also what makes §8.3's idempotency enforceable, since the unique constraint on the sender's event ID is what rejects a duplicate delivery, and that constraint can only do its job if the row is written on the request path. The synchronous work remains one indexed insert, which does not threaten the response-time budget this section exists to protect. **[FINALIZED — §14.5]**
- **Celery Beat** schedules the periodic reconciliation jobs described in §7.4

### 8.3 Idempotency

All webhook-triggered Celery tasks are written to be **idempotent** — processing the same event twice (which will happen under Stripe's/any webhook sender's at-least-once delivery guarantees) must not create duplicate records or double-count financial/analytics data. This is enforced by keying stored events on the sender's event ID and using upsert semantics rather than blind inserts. **[FINALIZED]**

---

## 9. Data Layer

### 9.1 Database

**PostgreSQL**, accessed via `psycopg`. This is both Django/Wagtail's standard production database and Railway's native managed Postgres offering. **[FINALIZED]**

### 9.2 Object Storage

**S3-compatible object storage**, via `django-storages` + `boto3`, for all Research/News media (cover images, inline images, any embedded documents). This mirrors the S3-compatible storage architecture already established for Eulen attachments (`AIMWARE_CONCEPT.md` §4.7.6), keeping storage architecture consistent across both backends rather than introducing a second, different storage pattern for this one. **[FINALIZED]**

**Provider: Cloudflare R2.** Chosen for S3 API compatibility (so `django-storages` + `boto3` are unchanged), zero egress fees, and a native public bucket URL. Because it is S3-compatible, the provider is a configuration concern — endpoint and credentials — and can be changed without touching application code. **[FINALIZED — §15.3]**

**Access policy: public-read.** Marketing media is served to an anonymous public audience, and `AIMWARE_CONCEPT.md` §3.3 requires the site remain crawlable, indexable and fast. Signed expiring URLs would defeat all three — they are uncacheable, uncrawlable, and expire out of any syndicated copy — so media objects are publicly readable and no signing is performed. This is not a relaxation of a security control: nothing non-public is ever placed in this bucket. **[FINALIZED — §15.3]**

### 9.3 Static Files

**`whitenoise`** — serves Django/Wagtail's static assets (admin UI CSS/JS, etc.) directly from the application process, avoiding the need for a separate static-file CDN layer given this backend's intentionally small footprint.

---

## 10. Dependency Manifest

Organized by function. This is the complete, categorized library list for the backend. Version targets match §3, and the exact pinned versions are frozen in `uv.lock`.

**Framework & CMS**
- `django` (5.2 LTS)
- `wagtail` (7.4.x)
- `djangorestframework`
- `drf-spectacular`

**Database & Storage**
- `psycopg`
- `django-storages`
- `boto3`
- `whitenoise`

**Authentication**
- `django-allauth`

**Async & Background Processing**
- `celery`
- `redis`
- `django-celery-beat` (for scheduled reconciliation jobs, §7.4)

**Integrations**
- `stripe`
- `posthog` (official Python client) — **event capture only**. This package sends events; it does not query analytics.
- `requests` — the server-side HTTP client used for PostHog **query** API calls backing the dashboard panel (§7.1), which `posthog` cannot perform. `requests` is chosen because it is already a hard, non-extra dependency of both `posthog` (`requests<3.0,>=2.7`) and `stripe` (`requests>=2.20`) — it is present in the dependency tree whether or not it is declared, so naming it adds no transitive weight. `httpx` is ruled out as a genuinely new dependency whose principal advantage, async support, is unusable here given §12's commitment to gunicorn/WSGI. All calls must set explicit connect/read timeouts — an un-timed call would let a hung upstream block a gunicorn worker. **[FINALIZED — §14.4]**

PostHog is integrated client-side on the SPA for capture (§7.1) and server-side via `requests` for dashboard queries.

**Security & Operations**
- `django-cors-headers`
- `django-ratelimit`
- `sentry-sdk`
- `django-environ`

**Testing**
- `pytest`
- `pytest-django`
- `factory_boy`
- `coverage`

**Code Quality**
- `ruff`
- `mypy`
- `django-stubs`
- `pre-commit`

**Dependency & Packaging**
- `uv` — chosen over Poetry/pip-tools for dependency management and lockfile generation, both for its speed and for its ecosystem coherence with `ruff` (both from Astral), keeping the tooling chain internally consistent. **[FINALIZED]**

**Deployment / Runtime**
- `gunicorn`

---

## 11. Testing, Quality & CI

- **`pytest` + `pytest-django` + `factory_boy`** for the test suite, with `coverage` tracking enforced in CI
- **`ruff`** for linting and formatting (single tool covering both)
- **`mypy` + `django-stubs`** for static type checking against Django/Wagtail's ORM and class-based patterns
- **`pre-commit`** wiring ruff, mypy, and basic hygiene checks (trailing whitespace, merge conflict markers, etc.) into commit-time enforcement, so issues are caught before CI rather than only in CI
- **GitHub Actions** as the CI pipeline: lint → type-check → test → build, gating merges

**[FINALIZED]**

---

## 12. Deployment & Infrastructure

- **Railway** as the deployment target — consistent with the preference already established for Eulen's knowledge-base API backend, keeping infrastructure vendor choices aligned across Aimware's systems where reasonable
- **Railway Postgres add-on** for the primary database
- **Upstash Redis** for the Celery broker/result backend and the Django cache backend, **not** a Railway Redis add-on. A Railway add-on does not exist independently of a Railway project, and no live Railway deployment exists yet, so a Railway-specific Redis could be neither developed nor tested against. Upstash is reached over the standard Redis protocol (TLS-only, `rediss://`), so `redis`, `celery`, and Django's own Redis cache backend are all unchanged — the provider is purely a connection string, exactly as §9.2 treats the Cloudflare R2 vendor choice for object storage. **[FINALIZED — §16.1]**
- **`gunicorn`** as the WSGI application server — Django/Wagtail is a synchronous-first framework, so no ASGI server is required for this backend
- Environment/secrets managed via Railway's environment variable configuration, read into the application via `django-environ`. The Upstash connection string is a secret and follows the same handling.

**[FINALIZED]**

---

## 13. Consolidated Decision Log

Every architectural decision covered by this document, in one place, all finalized:

| # | Decision | Outcome |
|---|---|---|
| 1 | Web framework | Django |
| 2 | CMS approach | Wagtail (native workflow, revisions, headless API) |
| 3 | Content format | Wagtail StreamField (block-based structured content) |
| 4 | Editorial workflow | Uniform 2-stage moderation (Draft → Review → Publish) across Research, News, and Legal |
| 5 | Role count & structure | 4 roles: Editor, Reviewer/Publisher, Content Admin, System Admin |
| 6 | Separate read-only Viewer role | Rejected — folded into System Admin |
| 7 | Dashboard/analytics access placement | System Admin only |
| 8 | Staff authentication | SSO via Google Workspace (django-allauth) |
| 9 | Two-factor authentication | Enforced at the Google Workspace IdP level, not in-app |
| 10 | Analytics/reporting ingestion model | Real-time push (webhooks) for Eulen and Stripe; client-side capture for website analytics |
| 11 | Website analytics tool | PostHog, with an open extensibility path to unify Eulen analytics onto the same platform |
| 12 | Task queue necessity | Required — Celery + Redis, for async webhook processing and scheduled reconciliation, independent of the push-based ingestion decision |
| 13 | Webhook authentication | Stripe: native signature verification. Eulen backend: HMAC-SHA256 shared-secret signing |
| 14 | Reconciliation strategy | Push is primary; periodic reconciliation jobs retained as a resilience backstop |
| 15 | Database | PostgreSQL |
| 16 | Object storage | S3-compatible (django-storages + boto3), consistent with Eulen attachment storage architecture |
| 17 | Deployment target | Railway (Postgres add-on). Redis is **not** a Railway add-on — see decision 37 (§16.1) |
| 18 | Dependency management | uv |
| 19 | Linting/formatting | ruff |
| 20 | Type checking | mypy + django-stubs |
| 21 | Testing stack | pytest + pytest-django + factory_boy + coverage |
| 22 | CI | GitHub Actions |
| 23 | Error monitoring | Sentry |
| 24 | Staff interface | A separate, same-origin internal dashboard backed by `/api/admin/`; Wagtail's own admin UI and Django's admin are both unmounted |
| 25 | Editor revision-history scope | "Pages they can edit" — Wagtail's native boundary; no authorship filter built (§5.2, §14.1) |
| 26 | Eulen integration contract ownership | Defined and published by **this** backend, versioned from v1; Track B implements against it (§7.2, §14.2) |
| 27 | Rate limiting mechanism | Split by view type: DRF throttling on DRF views, `django-ratelimit` on allauth views (§6.3, §14.3) |
| 28 | Server-side HTTP client | `requests`, for PostHog query API calls; `posthog` is capture-only (§10, §14.4) |
| 29 | Webhook synchronous work | Verify **and persist the raw envelope**, then acknowledge; parsing and side effects go to Celery (§8.1, §8.2, §14.5) |
| 30 | Runtime & framework versions | Python 3.13, Django 5.2 LTS, Wagtail 7.4.x (§3, §14.6) |
| 31 | Marketing site languages | English only; no localization framework (§3, §15.1) |
| 32 | Staff user model | Django's default `auth.User`; no custom user model (§15.2) |
| 33 | Object storage provider & access policy | Cloudflare R2, public-read, no signed URLs (§9.2, §15.3) |
| 34 | Research/News authorship | Author snippet with bio and photo, distinct from Wagtail `owner` (§4.1, §15.4) |
| 35 | LegalPage block set | StreamField **restricted** by schema to the narrow subset (§4.1, §15.5) |
| 36 | Editorial preview | Minimal server-side preview templates inside this backend (§4.3, §15.6) |
| 37 | Redis provider | Upstash, not a Railway add-on — reachable from any environment without a Railway project (§8.2, §16.1) |
| 38 | Cache backend | Django's native Redis cache backend, same Upstash instance, backing both DRF throttling and `django-ratelimit` (§6.3, §16.2) |

**Zero items remain open.** Every decision required to implement this backend is made and recorded above, and all carry equal authority. Decisions 25–30 have their records in §14, 31–36 in §15, and 37–38 in §16.

---

## 14. Decision Record — Implementation-Depth Decisions I

Six decisions settled at implementation depth, each recorded with the technical constraint that determines it and the alternatives ruled out. All are applied inline in the sections named.

| # | Subject | Governs | Outcome |
|---|---|---|---|
| 14.1 | Editor revision-history scope | §5.2 | "Pages they can edit" — Wagtail's native boundary |
| 14.2 | Eulen integration contract ownership | §7.2 | This backend defines and publishes it |
| 14.3 | Rate limiting mechanism | §6.3 | Split by view type |
| 14.4 | Server-side HTTP client | §3, §10 | `requests`; `posthog` is capture-only |
| 14.5 | Webhook synchronous persistence | §8.1, §8.2 | Raw envelope persisted before acknowledgement |
| 14.6 | DRF's role and runtime versions | §2, §3 | DRF scoped to webhook ingestion; Python 3.13 / Django 5.2 LTS / Wagtail 7.4.x |
| 14.7 | Reviewer/Publisher and Content Admin's workflow-override parity | §5.2 | Both roles end up with identical moderation actions; accepted, not a defect |

### 14.1 Editor revision-history scope

**Decision.** Editor's revision-history access is "✅ (pages they can edit)" — Wagtail's native semantics.

**Constraint.** Wagtail cannot express authorship-scoped revision history: `PageHistoryView.get_object` gates on `perms.can_publish() or perms.can_edit()` with no authorship check (verified in Wagtail 7.4.2, `wagtail/admin/views/pages/history.py:84–86`).

**Ruled out.** Overriding the history view to filter by page owner — it would place custom code on a permission-check path, and `owner` records only a page's creator, so the resulting boundary would itself be incorrect. **No authorship filter is built**, and no code is written against this.

**Effect.** §4.4's legal audit trail is unaffected, since the roles that audit legal content retain full history access.

### 14.2 Eulen integration contract ownership

**Decision.** This backend defines and publishes the full v1 contract; Track B implements against it.

**Constraint.** §7.2 has the Eulen backend pushing signed events here, but Track B does not exist yet, so the contract has no second party to negotiate with and no live verification path.

**Ruled out.** Deferring the receiver until Track B fixes the vocabulary, which would leave the Eulen analytics feed incomplete at release.

**Effect.** §7.2's "Contract ownership" clause. Two consequences accepted explicitly: unknown event types are stored and acknowledged rather than rejected, and this is the one integration with no live end-to-end verification before release.

### 14.3 Rate limiting mechanism

**Decision.** Split by view type — DRF throttling on DRF webhook/API views, `django-ratelimit` on the non-DRF allauth authentication views.

**Constraint.** Each tool is used where it is native. Both are sanctioned by §6.3, so nothing new is introduced.

**Ruled out.** Either single-tool option, each of which requires bolting one mechanism onto a view type it was not designed for.

**Effect.** No dependency change.

### 14.4 Server-side HTTP client

**Decision.** `requests`, declared explicitly in the §10 manifest. `posthog` is a capture client and cannot query analytics.

**Constraint.** §7.1 requires the admin panel to query PostHog's API server-side, which needs an HTTP client. `requests` is already a hard, non-extra dependency of both `posthog` and `stripe`, so declaring it adds no transitive weight.

**Ruled out.** `httpx` — a genuinely new dependency whose async advantage is unusable under §12's WSGI commitment.

**Effect.** §3 carries an HTTP-client row; §10's Integrations section names `requests`. All calls must set explicit timeouts.

### 14.5 Webhook synchronous persistence

**Decision.** The receiver synchronously verifies the signature and persists the **raw verified envelope** — one indexed insert — then acknowledges and dispatches. Parsing, derived storage, aggregation, and side effects remain in the Celery task.

**Constraint.** §8.3 enforces idempotency through a unique constraint on the sender's event ID. If nothing is written on the request path, that constraint cannot reject a duplicate delivery, and an event arriving while Redis is unavailable is lost outright despite having been received and verified.

**Effect.** Preserves the intent of §8 — keep the request path fast so senders do not retry — while making acceptance durable and idempotency enforceable.

### 14.6 DRF's role and runtime versions

**Decision.** §2 scopes DRF to webhook ingestion and its OpenAPI schema; staff authentication belongs to `django-allauth`'s own views (§6.1), and staff administration to the same-origin dashboard backed by `/api/admin/` (§2). §3 specifies Python 3.13 / Django 5.2 LTS / Wagtail 7.4.x.

**Constraint.** Django 5.2 is the 5.x LTS release and independently the minimum Wagtail 7.4.x accepts; Python 3.13 is supported by every dependency in §10 without exception.

**Effect.** No behavioural change — both are statements of what the rest of the document already requires.

### 14.7 Reviewer/Publisher and Content Admin's workflow-override parity

**Decision.** Accept Wagtail's native behaviour: `provision_roles.py` adds Content Admin to the editorial workflow task's approver groups alongside Reviewer/Publisher. As implemented, this means Reviewer/Publisher and Content Admin end up with the *same* moderation action set — both can approve, reject, and (as a practical consequence) act on a submission with no "ordinary review" vs. "override" distinction between them. §5.2 row 5's table cells state the *design intent* (Reviewer/Publisher: ❌, Content Admin: ✅); this entry states the *runtime reality* they resolve to, and both are correct at their own level — intent and accepted implementation outcome are not required to print identically in a table cell.

**Constraint.** Verified directly against Wagtail's actual permission primitives (`AbstractGroupApprovalTask.get_actions`, `WorkflowState.user_can_cancel`, both in `wagtail/models/workflows.py`): each reduces to the same task-approver-group membership test, and this backend's editorial workflow has exactly one task (`roles.py:55-56`, `provision_roles.py:235-251`), so Wagtail has no native concept of "force past an intermediate task" for a single-task workflow, and no mechanism to grant two groups identical ordinary review/publish rights while letting only one of them additionally "override."

**Ruled out.** Bespoke code on the workflow/permission-check path to enforce a distinction Wagtail has no native concept for — the highest-diligence category CLAUDE.md §6.7 names, for a distinction that changes nothing about either role's actual authority (Reviewer/Publisher already holds full ordinary approve/reject/publish rights under row 3, so this grants no capability beyond what row 3 already gives them).

**Effect.** The workflow reports and the Groups page present this as-implemented reality rather than the row-5 prose distinction, and `aimware/accounts/roles.py` carries the full reasoning.

---

## 15. Decision Record — Implementation-Depth Decisions II

Six decisions covering the content model and headless API, each recorded with the constraint that determines it and the alternatives ruled out. All are applied inline in the sections named.

| # | Subject | Governs | Outcome |
|---|---|---|---|
| 15.1 | Marketing site languages | §3 | English only; no localization framework |
| 15.2 | Staff user model | — (this record) | Django's default `auth.User` |
| 15.3 | Object storage provider & access policy | §9.2, §3 | Cloudflare R2; public-read, no signed URLs |
| 15.4 | Research/News authorship | §4.1 | Author snippet, distinct from Wagtail `owner` |
| 15.5 | LegalPage block set | §4.1 | Field **restricted** by schema |
| 15.6 | Editorial preview | §4.3 | Minimal server-side preview templates |

### 15.1 Marketing site languages

**Decision.** **English only.** No `wagtail-localize`, no locale-aware tree, no localization package in the §10 manifest.

**Constraint.** Wagtail internationalization is a page-tree structure fixed at model-design time; retrofitting it means restructuring the tree and re-keying every page, so it must be decided before the content model ships.

**Effect.** §3 carries a content-languages row. This is a Track A decision only, and does not bear on Eulen's Arabic and RTL requirements (`AIMWARE_CONCEPT.md` §4.16), which belong to Track B. Adding Arabic to the marketing site later is a recognised migration, accepted knowingly.

### 15.2 Staff user model

**Decision.** Django's default **`auth.User`**. No custom user model.

**Constraint.** Staff authenticate through Google Workspace SSO (§6.1), roles map to Wagtail Groups (§5.1), and no staff profile fields are foreseen; Wagtail supplies its own `UserProfile` for admin preferences. The default model carries the full requirement.

**Effect.** None on code. Recorded explicitly because `AUTH_USER_MODEL` becomes expensive to change once roles and production data exist, so the choice must read as a decision rather than a default.

### 15.3 Object storage provider and access policy

**Decision.** **Cloudflare R2**, **public-read**, no signed URLs.

**Constraint.** R2 speaks the S3 API, so `django-storages` + `boto3` are unchanged and the provider stays a configuration concern (endpoint and credentials). Signed expiring URLs are uncacheable and uncrawlable, which contradicts `AIMWARE_CONCEPT.md` §3.3's requirement that the site stay crawlable, indexable and fast. Nothing non-public is ever placed in this bucket.

**Effect.** §9.2 and §3 name the provider and the access policy.

### 15.4 Research/News authorship

**Decision.** An **Author snippet** carrying name, role, biography and photo, referenced by Research and News.

**Constraint.** Wagtail's `owner` records a page's creator, not its author (§14.1), so a byline cannot be derived from it. The snippet is reusable across articles, supports the author pages a research lab site expects, and avoids coupling published attribution to staff accounts — so offboarding an author through Google Workspace does not disturb historical credit, and guest authors can be credited at all.

**Effect.** §4.1 carries an authorship clause. Modeling Author as a Snippet does not weaken the "Pages, not Snippets" rule, which governs the three content types only.

### 15.5 LegalPage block set

**Decision.** `LegalPage`'s StreamField is **configured with** rich text, headings, and a document/link block — a hard schema constraint, not editorial guidance.

**Constraint.** Widening a StreamField later is trivial; narrowing one after content exists is a migration with validation risk. The restrictive reading is therefore also the reversible one. It additionally prevents an editor placing a pull quote or media embed inside the Terms of Service.

**Effect.** §4.1 states the same constraint.

### 15.6 Editorial preview

**Decision.** **Minimal server-side preview templates** in this backend: plain, unstyled templates per page type that render real StreamField content through Wagtail's native preview.

**Constraint.** §4.3 specifies a Draft → Review → Publish workflow and §5.2 grants Reviewer/Publisher approval authority, but §2 serves content headlessly, so without these templates no template exists to render a page and a reviewer would approve content without being able to see it assembled — most serious for legal documents. Reviewers see structure and copy rather than final design, which is what approval actually requires.

**Ruled out.** A signed-token preview API for the SPA: it would couple this backend's release to frontend work it does not control. The chosen approach is self-contained and introduces no new package.

**Effect.** §4.3 carries the preview obligation. The custom dashboard reaches the same machinery through authenticated `GET /api/admin/pages/<id>/preview/`; the endpoint renders the latest saved revision as private/no-store bare HTML and permits only same-origin framing by the dashboard.

---

## 16. Decision Record — Asynchronous Ingestion Infrastructure

Two decisions governing the Redis dependency, each recorded with the constraint that determines it. Both are applied inline in the sections named.

| # | Subject | Governs | Outcome |
|---|---|---|---|
| 16.1 | Redis provider | §8.2, §12 | Upstash, not a Railway add-on |
| 16.2 | Cache backend for rate limiting | §6.3 | Django's native Redis cache backend, same Upstash instance |

### 16.1 Redis provider

**Decision.** **Upstash**, a hosted Redis-protocol-compatible provider reachable from any
environment — developer machines, CI, and a Railway service alike — without requiring a Railway
project to exist first. A database is provisioned for this project (`aimware-backend`,
`us-east-1`, free tier) and its `rediss://` connection string is `REDIS_URL` wherever this
document says Redis.

**Constraint.** A Railway Redis add-on does not exist independently of a Railway project, and no
live Railway deployment exists yet. Unlike the Postgres and
object-storage dependencies — each satisfied by a real, independently reachable service — Celery
cannot be built, exercised, or verified *at all* without a real broker, so a Railway-specific
Redis would leave Celery untestable in CI.

**Rationale.** Upstash speaks the standard Redis wire protocol over TLS, so `redis`, `celery`,
and Django's cache framework are all unchanged — provider choice is purely a connection string,
the same reasoning §15.3 applies to Cloudflare R2 for object storage. TLS is mandatory on
Upstash (`rediss://`, not `redis://`), which every consumer here supports natively. The same
`REDIS_URL` value works unchanged whether the application process runs on a developer's machine,
a GitHub Actions runner, or a Railway service. Railway's own Redis add-on remains available
later if preferred; the two are interchangeable through the same environment variable.

**Effect.** `REDIS_URL` is a generic, provider-agnostic variable
name — never `RAILWAY_REDIS_URL` or similar — so the provider choice costs no rename anywhere in
the configuration surface.

### 16.2 Cache backend for rate limiting

**Decision.** Django's native Redis cache backend
(`django.core.cache.backends.redis.RedisCache`, built into Django since 4.0), pointed at the
same Upstash instance as §16.1. No new dependency: this backend runs on `redis-py`, already a
manifest dependency as Celery's client library.

**Constraint.** §6.3's rate limiting is enforced through DRF's throttling classes and
`django-ratelimit`, both implemented on top of Django's cache framework
(`django.core.cache`). Django's implicit default, `LocMemCache`, is local to a single process:
under `gunicorn` (§12) running more than one worker, each worker holds its own counter for the
same rate-limit key, so a limit stated as, say, 300 requests/minute would in practice permit
roughly `300 × worker_count` — the control §6.3 requires would not hold in production, silently.
A shared, process-independent counter is the only way a per-minute limit means what §6.3 says it
means.

**Ruled out.** A second stateful service (e.g. Memcached) — reusing the already-required Redis
instance keeps the infrastructure footprint unchanged.

**Effect.** §6.3 carries a cache-backend clause. `CACHES["default"]` falls back to `LocMemCache`
whenever `REDIS_URL` is unset (a fresh checkout with no Redis configured at all), so the
application still boots and the test suite still runs without it — mirroring the fallback
pattern established for object storage (§9.2) — but `production.py` requires `REDIS_URL`, so a
real deployment can never silently take that fallback.

---

*End of document.*
