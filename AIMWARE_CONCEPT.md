# Aimware Labs — Concept & Product Architecture Document

**Status:** Living concept document
**Prepared for:** Polaris & Mohammed ("Moe"), Co-Founders, Aimware Labs
**Scope of this document:** Company concept, phased delivery roadmap, marketing website specification, and full Eulen product architecture
**Explicitly out of scope:** Team/role structuring, internal ownership division, long-term roadmap beyond the six named deliverables

### How to read this document

Every substantive decision below is tagged so the document stays honest about what is settled versus what is still open:

| Tag | Meaning |
|---|---|
| **[DECIDED]** | Confirmed by the founders; treat as fixed unless explicitly revisited |
| **[BEST-JUDGMENT]** | Founders authorized the document to specify concrete detail using production-grade judgment; not yet founder-ratified line-by-line |
| **[OPEN]** | Explicitly unresolved; flagged for a future decision, not to be treated as settled |

No section below invents a decision that wasn't given or authorized. Where detail was not provided and judgment was not authorized, the item is marked **[OPEN]** rather than filled in.

---

## 1. Company Overview

### 1.1 Entity

**Aimware Labs** is an AI infrastructure lab, founded by **Polaris** and **Mohammed ("Moe")**. **[DECIDED]**

Aimware Labs is a **standalone entity**, run in parallel to Aura Labs — not a rename, pivot, or successor of it. The two are distinct ventures with distinct product lines. Any prior Aura Labs infrastructure research (inference providers, fine-tuning experiments, etc.) may inform Aimware's technical decisions where relevant, but Aimware's business identity, branding, and product scope are independent. **[DECIDED]**

### 1.2 Branding Architecture

Aimware Labs uses a three-layer branding model:

1. **Laboratory brand** — *Aimware* / *Aimware Labs*. This is the public-facing company identity: the entity behind the research, the products, and the marketing presence at `aimware.ai`.
2. **Model brand** — kept deliberately separate from the lab brand, following a fixed naming convention:

   > **Aimware `<Model Name>` `<Version>`**
   > i.e. *Aimware Eulen 1*

   The model name is **Eulen**, and it is settled. Because outward-facing copy may not disclose that a model layer exists at all (`AIMWARE_VOICE.md` §0.1), the full designation "Aimware Eulen 1" is used in internal and formal contexts only — never on the marketing site, in the product, or in a "powered by" line. **[DECIDED]**

3. **Product brand** — the product is **Eulen**, at **`eulen.ai`**. Product and model share the name: the public says *Eulen*, and "Aimware Eulen 1" names the model behind it. The lab is never called "Aimware" on its own when the product is meant. **[DECIDED]**

**Pronunciation:** *OY-len* (`ˈɔɪ.lən`). The name is never explained, translated, or given a stated meaning in any outward-facing copy — the same treatment given to the lab name's own edge, below. **[DECIDED]**

The name **"Aimware"** was chosen with awareness of its phonetic proximity to terms like "aim" and "malware/firmware" — this is an **intentional edge**, not an oversight, and is treated as a deliberate brand-tone choice by the founders. No trademark or domain conflict check has been completed to date; formal trademark and domain clearance for "Aimware" is being pursued, and the intentional-edge brand-tone choice is unaffected by it. **[DECIDED — clearance to be pursued]**

### 1.3 Marketing Voice & Tone Philosophy

Independent of any specific surface (website copy, in-product copy, onboarding text, announcements), Aimware operates under a defined **voice and tone philosophy**: **[DECIDED]**

- **Direct and human** — written to one person, in the situation they are actually in. Second person, warm, specific. This is what "radical" resolves to in practice: the radicalism is refusing the distance marketing copy normally keeps.
- **Anti-marketing scheme** — a deliberate rejection of conventional SaaS/AI marketing conventions (hype adjectives, empty superlatives, buzzword-stacking).
- **Consumer-perspective marketing** — copy written from the standpoint of what the user actually experiences and needs, rather than from the company's internal feature-list perspective.

Two further constraints are **absolute** and outrank everything else here where copy is concerned: no outward-facing language may disclose internal technologies, layers, methods or operations; and no outward-facing language may address any religion, gender, race, or nationality. **[DECIDED]**

**`AIMWARE_VOICE.md` is the governing specification for all of this** — it defines the prohibitions, the claims policy, register by surface, house style, and the review checklist. This section states the philosophy; that document implements it, and voice questions are settled there.

This is a **voice/tone constraint**, distinct from the **visual production-quality bar** set for the marketing website in Section 3.1 (Anthropic/Moonshot-comparable polish). The two are not in tension: a site can be visually polished to that standard while its copy stays plain-spoken, anti-hype, and user-centered — this is in fact close to Anthropic's own actual copy voice, which favors restraint over hype despite high visual production value. This philosophy governs copy across **both** Track A (the marketing website) and Track B (Eulen's own in-app language, onboarding, notifications, etc.) — it is a lab-wide identity principle, not a website-only constraint.

### 1.4 Scope Boundary for This Document

This document is a **pure product and technical concept specification**. It does not attempt to produce marketing copy, a positioning statement, or a go-to-market narrative for the lab itself — those live in `AIMWARE_VOICE.md`, the workstream this document hands off to. (That document settles the taglines: **"We'd rather be right than early."** for Aimware Labs, and **"Ask it what you'd never ask out loud."** for Eulen.) Where the marketing website's *content requirements* are specified below (Section 3), that is describing *what the site must contain and support*, not writing the actual marketing prose. The voice/tone philosophy in Section 1.3 governs how that future copy should sound; it does not itself constitute that copy.

---

## 2. Delivery Roadmap & Phasing

Two independent numbering schemes are used throughout this document and must not be conflated:

- **Delivery Tracks (A, B)** — the project-level sequencing of *what gets built and designed, and in what order*.
- **MVP Rollout Stages (1, 2, 3)** — *within* Track B only, describing the order in which Eulen ships across platforms (web, then mobile, then desktop). A "Stage 3" platform (desktop) is still part of Track B's design scope — it is not deferred, future-scope work.

### 2.1 Delivery Tracks

| Track | Deliverable | Status |
|---|---|---|
| **A** | Aimware Labs backend (marketing/content/analytics only) | Current focus |
| **A** | Aimware Labs frontend (`aimware.ai` marketing SPA) | Current focus |
| **B** | Eulen backend | Next |
| **B** | Eulen frontend (web) | Next |
| **B** | Eulen mobile applications — Android & iOS, end-to-end | Next |
| **B** | Eulen desktop applications — Windows & macOS, end-to-end | Next |

**Explicitly out of scope for both tracks:** team/role division between Polaris, Mohammed, and Claude; any planning beyond these six deliverables. That planning happens separately, later, and is not addressed by this document. **[DECIDED]**

### 2.2 Critical Sequencing Rule

Track A (the marketing website) is a standalone milestone. It is **not** a gateway into Eulen — the marketing site does not provide user access to the chat assistant, does not share a login system with it, and does not need to anticipate Eulen's user-facing functionality beyond describing it as a showcased product. The only functional link between Track A and Track B is the **Eulen platform analytics** feed that the Aimware Labs backend consumes for internal reporting (Section 3.3).

### 2.3 No Timeline Constraint

No launch date or deadline has been set for either track. Sequencing is prioritized by dependency and importance, not by calendar pressure. **[DECIDED]**

---

## 3. Track A — Aimware Labs Marketing Website (`aimware.ai`)

### 3.1 Purpose & Positioning

The site is the **official public marketing presence of Aimware Labs** — a laboratory-level site, not a product app. It exists to:

- Introduce Aimware Labs as an AI infrastructure lab
- Showcase the lab's product portfolio, with Eulen, the university assistant, positioned as the **current flagship product**
- Publish original Research content
- Publish News/updates
- Host the company's legal pages

**Quality bar:** comparable to `anthropic.com` and `moonshot.ai`, with **stronger stylistic emphasis on Moonshot AI's direction** as the primary aesthetic reference point. This means favoring Moonshot's more expressive, motion-forward, visually distinctive treatment over Anthropic's more restrained editorial tone — while still holding Anthropic's standard of polish, typographic discipline, and content credibility. **[DECIDED]**

This is a **visual/production** quality bar. The site's **copy voice** is governed separately by the anti-marketing, radical, consumer-perspective philosophy defined in Section 1.3 — the two operate on independent axes (how it looks vs. how it talks) and both apply simultaneously.

The site is a **polished single-page application (SPA)** — not a traditional multi-page server-rendered marketing site, though it must still be crawlable/indexable and fast (SEO and performance are implicit requirements of "comparable to Anthropic/Moonshot," even though not separately itemized by the founders).

### 3.2 Required Content Sections

| Section | Purpose |
|---|---|
| **Products** | Portfolio showcase; Eulen is presented as the current flagship, with room for future lab products |
| **Capabilities / Value Proposition** | The lab-level narrative: what Aimware Labs is, what it's capable of, why it exists |
| **Research** | Published research content, managed via the CMS (Section 3.3) |
| **News** | Company updates/announcements, managed via the CMS |
| **Legal** | Terms of Service, Privacy Policy, and other company legal pages, managed via the CMS |

### 3.3 Backend Scope — Deliberately Thin

The Aimware Labs backend is **intentionally minimal** and must not grow beyond the following four functional areas at this stage. This constraint is explicit and binding: **no additional backend functionality should be introduced beyond what is required to support the marketing website.** **[DECIDED]**

1. **Research management** — admin/staff CRUD, drafting, and publish/unpublish workflow for Research entries.
2. **News management** — admin/staff CRUD, drafting, and publish/unpublish workflow for News entries.
3. **Legal page management** — admin/staff CRUD and publish workflow for legal documents (ToS, Privacy Policy, and any future legal pages), with version history implied by the nature of legal content (a legal page's prior versions should remain auditable — this is a **[BEST-JUDGMENT]** addition given the nature of legal documents, not a separately stated requirement, but a reasonable production-grade inference from "manage legal pages").
4. **Analytics & reporting**, which itself covers three distinct feeds:
   - **Website analytics** — traffic, engagement, and conversion metrics for `aimware.ai` itself.
   - **Eulen platform analytics** — usage and health metrics *about* Eulen, surfaced here for internal visibility (this backend does not run Eulen; it only reports on it, via a feed from the Eulen backend).
   - **Financial reporting & statistics (Stripe)** — comprehensive revenue, subscription, and billing reporting sourced from Stripe.

**What this backend explicitly does NOT include:** end-user authentication for Eulen, chat functionality of any kind, product feature logic, or any capability beyond the four items above. If a future requirement emerges that isn't one of these four, it belongs to a different system, not this one.

### 3.4 Frontend Notes

The marketing frontend is a separate design/build effort from Eulen's frontend, and does not need to share Eulen's component library or stack decisions, though reusing the same general frontend conventions (TypeScript, component-driven architecture) is a reasonable default absent any stated reason to diverge.

---

## 4. Track B — Eulen Product Concept

### 4.1 Product Identity & Framing

Eulen is an **AI chatbox assistant for university students**, developed by Aimware Labs and powered by a large language model served through a managed third-party inference provider (Section 4.2, Section 4.14) — not a self-hosted, Aimware-trained fine-tune — designated **Aimware Eulen 1** in internal and formal contexts (Section 1.2). It is the lab's flagship product, and it carries its own product-level branding, separate from "Aimware Labs" as a company and separate from the "Aimware `<Model>` `<Version>`" model-naming convention: the product is **Eulen**, at **`eulen.ai`**. **[DECIDED]**

The **initial release ships as a single model** — Aimware Eulen 1 alone, with no multi-model selector, no model picker in the UI, and no parallel model variants at launch. Anything resembling a model lineup (additional models, specialized variants) is future scope (Section 6.1), not part of the MVP. **[DECIDED]**

### 4.2 Model Layer

#### 4.2.1 Base Model

Eulen runs on a **managed third-party inference provider serving an existing model — not a self-hosted, Aimware-trained fine-tune.** No training of any kind occurs, and no training infrastructure exists. **[DECIDED]** The basis is the calculations, financial analysis, and figures established across the usage-limit and unit-economics report rounds (`eulen-backend/EULEN_UNIT_ECONOMICS.md`, `eulen-backend/economics/`): a self-hosted GPU deployment of a fine-tuned checkpoint runs roughly **16× more expensive per message** than serving an existing, off-the-shelf model through a managed inference provider — with no compensating benefit large enough to justify carrying that cost, a training pipeline, and the self-hosting infrastructure it would require.

The pairing is **DeepInfra serving DeepSeek-V4-Flash-0731** (`eulen-backend/economics/eulen_economics/providers.py`), and the founders have elevated this specific pairing to a fixed architectural commitment: Eulen runs on DeepInfra serving DeepSeek-V4-Flash-0731. Full derivation, pricing, and the provider-switching mechanism documented in that repository remain in place as engineering infrastructure — the technical capability to swap providers or models if ever required for ordinary vendor reasons — but the pairing itself is no longer treated as a routinely-revisited operational detail. **[DECIDED — DeepInfra serving DeepSeek-V4-Flash-0731 is the fixed provider/model pairing]**

#### 4.2.2 Single Experience, Bilingual by Design

Eulen presents **one unified experience** serving both English and Arabic, rather than separate language-specific variants or a language picker. A single coherent bilingual experience, not routed language-specific variants, is delivered by the serving model's own native multilingual capability plus Eulen's own prompt-layer and retrieval-layer localization work (Section 4.16). **[DECIDED — requirement; achieved by prompt/retrieval-layer design]**

#### 4.2.3 Context Window & Budget Model

The base model's effective context window is fixed at **exactly 256K tokens**, budgeted as **one shared total**, not as fixed per-layer allocations. **[DECIDED]**

The **budgeting philosophy** below (dynamic shared allocation, prioritization, safety-content preservation guarantees) is a provider-independent product requirement and holds regardless of which model serves Eulen. The **256K ceiling** is a deliberate conservative floor: the model actually serving Eulen (DeepSeek-V4-Flash-0731 via DeepInfra) offers a substantially larger native context window — 1,048,576 tokens, per `eulen-backend/economics/eulen_economics/providers.py` — but the founders have fixed Eulen's working budget at 256K rather than the model's full native window. **[DECIDED — 256K token ceiling, fixed below the serving model's native window]**

Practically, this means the context-assembly logic (Section 4.5) must implement **dynamic budget allocation** across:

- System prompt
- User-specific prompt
- Retrieved context knowledge (RAG passages)
- Contextual memory layer output
- Conversation history

rather than reserving a fixed token count for each. The assembly layer needs a prioritization/truncation strategy (e.g., recency-weighted history truncation, relevance-ranked retrieval capping, and preservation guarantees for system-level safety instructions) so that no single layer can starve the others under load — this prioritization logic is a **required design component**, not optional polish, given that a total-budget model without prioritization risks silently dropping safety-critical system content in long conversations. **[BEST-JUDGMENT — prioritization strategy required, mechanism to be engineered]**

#### 4.2.4 Reasoning Temperature Controls

Eulen exposes user-facing **reasoning temperature controls**: **Low / Medium / High**. **[DECIDED]**

- Implemented as a **user-controllable toggle**, not a hidden backend parameter.
- The selected setting **persists as a per-user default**, carried across sessions until the user changes it.
- Changing this setting must **never disable, remove, or degrade** any surrounding tool or infrastructure (web search, Elicit integration, memory layer, attachments, etc.). It exclusively adjusts the model's reasoning intensity and response weighting — nothing else in the stack is permitted to be gated behind it.

This constraint has direct implications for implementation: temperature must be wired as an isolated parameter to the model/inference layer, architecturally decoupled from tool-availability flags, so that a future engineer cannot accidentally couple "High reasoning" to "web search enabled" or similar entanglements.

### 4.3 Book Library — Sourcing & Retrieval-Ingestion Pipeline

The book library exists to feed Eulen's **retrieval/knowledge layer** (Section 4.4.4), serving the same functional role there as Elicit and Firecrawl-sourced content: a retrieval source the assistant grounds answers against. **[DECIDED]**

#### 4.3.1 Data Sourcing Pipeline

Sourcing is a concrete, sequential process:

1. **Physical textbook acquisition** — sourced from Jordanian universities.
2. **Manual scanning** — performed **university by university**, in-house, by the Aimware team (not outsourced, not automated document capture at this stage).
3. **OCR text extraction** — converting scanned page images into raw text.
4. **Text cleaning** — normalization, artifact removal, encoding correction.
5. **Chunking and filtering** — segmenting cleaned text and **discarding low-value material** (e.g., front matter, indices, boilerplate, page furniture) while **retaining core academic content**.
6. **Retrieval-index ingestion** — transforming filtered, chunked text into the same indexed, retrievable format the rest of the knowledge layer uses (Section 4.4.4's per-university / per-major / global index).

**[DECIDED]**

#### 4.3.2 Copyright Risk — Resolved

Scanning copyrighted university textbooks and **serving retrieved excerpts of that text to users through a commercial product** would carry real legal exposure if the underlying material were not properly cleared. The founders have resolved this with a standing sourcing principle: **Eulen will not scan, ingest, retrieve, or use any textbook for commercial purposes unless that material has already been legally cleared for such use, with no outstanding copyright or licensing issues.** Under this principle the exposure does not arise for material that fails the clearance test, so no separate legal review of the exposure itself is required. **[DECIDED — book-library sourcing is gated on prior legal clearance; no general legal review required]**

#### 4.3.3 Specialization Strategy: Retrieval-Time

Per-university and per-major specialization is handled **entirely at retrieval time**, via a single served model plus Retrieval-Augmented Generation (RAG) — scoped to the student's declared university and major — drawing on both the book library above and Elicit/Firecrawl (Section 4.4). This is the **only** mode of specialization Eulen has; no training-time customization of any kind occurs. **[DECIDED]**

### 4.4 Core Layer — Knowledge Base & Elicit Integration

#### 4.4.1 What "Elicit" Means Here

The Elicit integration refers specifically to the **actual Elicit product** (elicit.org / elicit.com), the research-paper assistant API — not an internally-built analog carrying the same name. **[DECIDED]**

#### 4.4.2 Mandatory but Conditional Invocation

Elicit is a **mandatory, native component of the response pipeline**, not an optional tool a user manually enables — but it is only **invoked** on responses that the model's own evaluation determines require a knowledge-retrieval path. Purely conversational turns (greetings, casual exchange, clarifying questions) do not trigger it. This requires an internal **routing/classification step** ahead of generation: the model (or a lightweight classifier ahead of it) determines whether a given user turn needs grounded retrieval, and only then does Elicit (plus the internal knowledge base) get engaged. **[DECIDED — invocation is conditional on need, not conditional on user toggle]**

This baseline layer is **universal across all tiers**, including Idle (free) — it is core to what makes the product an academically-grounded assistant rather than a generic chatbot, so it cannot be tier-gated without undermining the product's core value proposition. This is distinct from the **"deep research" escalation** referenced in the Section 4.9.2 tier matrix: that refers to a heavier, multi-step, more exhaustive research mode (broader Elicit querying, longer synthesis) layered *on top of* the always-on baseline retrieval — the escalation is what's tier-gated, not baseline grounded retrieval itself. **[BEST-JUDGMENT — reconciles "mandatory for all" with the tier matrix's "deep research" row]**

#### 4.4.3 Knowledge Base Infrastructure

- **Data layer:** Supabase and Tinybird are retained as the backing infrastructure.
- **API layer preference:** a **Python-based API interface/backend**, hosted on **Railway** where feasible. **[DECIDED, with Railway marked as preferred-if-feasible rather than absolute]**

#### 4.4.4 Indexing Strategy

**"Textbook content" here is the book library** (Section 4.3) — the scanned, OCR'd, cleaned, chunked Jordanian-university corpus, feeding this index as its sole purpose. It is indexed across **three simultaneous layers**, prioritized dynamically based on whatever onboarding information the student has actually provided (since onboarding fields are optional — Section 4.6):

1. **Per-university silo** — content scoped to the student's declared university.
2. **Per-major silo** — content scoped to the student's declared major/field of study.
3. **Global index with metadata filtering** — the fallback/backstop layer covering everything, filterable by whatever metadata is available.

Retrieval logic should prefer the most specific available silo (university + major) and gracefully fall back toward the global index as onboarding data becomes sparser, rather than requiring complete onboarding to function at all. **[DECIDED — three-tier structure; fallback behavior is a direct, necessary consequence of optional onboarding, not a separate invented feature]**

### 4.5 Context & Memory Architecture

The stack above the model consists of four layers: **system prompt → user-specific prompt → context knowledge → contextual memory layer.**

#### 4.5.1 Precedence Rule

When the user's stored preferences conflict with the system prompt, the **user's stored preference takes precedence** — **unless** doing so would violate or contradict safety guardrails, in which case the safety constraint wins outright. This is a strict two-tier precedence: safety first, user preference second, default system behavior third. **[DECIDED]**

#### 4.5.2 User-Specific Prompt

Auto-generated from a combination of onboarding data, explicit user preferences, and accumulated interaction history — not manually authored by the student, and not a static template. **[DECIDED]**

#### 4.5.3 Contextual Memory Layer — Architectural Pattern, Not Code Reuse

The earlier reference to "Bluud" as the contextual memory layer was a reference to **Bluud's architectural pattern and design philosophy**, not an instruction to literally reuse the Bluud codebase/platform. The actual requirement is broader: the entire infrastructure surrounding the model must be **designed around understanding and retaining the user's history, memory, context, and conversations**, in service of the best possible user experience. This is a design principle that should shape a purpose-built memory layer for Eulen, built independently of Bluud as a system. **[DECIDED — clarified as principle, not code dependency]**

Practically, this means the memory layer needs to persist and retrieve:
- Long-term user facts and preferences (distinct from any single conversation)
- Relevant history across conversations
- Enough signal to keep responses consistent with what the platform already "knows" about the student

The persistence mechanism is **[DECIDED]**: a structured-fact-primary, vector-secondary hybrid, built directly on the already-committed Supabase Postgres instance rather than a new database or a third-party memory framework. One row per fact (plain-language content, a category field distinguishing ordinary preference from anything safety-relevant, provenance, and status), with a pgvector embedding column generated from each fact purely to rank relevance at retrieval time — never the primary record of truth. Lifecycle is LLM-mediated (add/update/delete/no-op per turn, run asynchronously), with an explicit precedence field closing the gap that no evaluated external system (TencentDB-Agent-Memory, LangChain/LangGraph, LlamaIndex) solves on its own: Section 4.5.1's guardrails-then-preference-then-default hierarchy is enforced deterministically at the point memory is applied, not left to the extraction step's own judgment. Full architecture, the evidence base (five independent research passes), and the reasoning for not adopting any evaluated third-party framework as a direct dependency are recorded in the `eulen-backend` repository's `EULEN_MEMORY_ARCHITECTURE.md` and its supporting research (`MEMORY_BEST_PRACTICES_RESEARCH.md` and `docs/evaluations/memory/MEMORY_EVAL_*.md`). **[DECIDED]**

**Revisitable on proven benefit, by Founder decision (clarification of 2026-10-20).** The persistence mechanism above, including its exclusion of a new database and of a third-party memory framework, stands as written until the Founder decides otherwise. It is a trade-off weighed against demonstrated benefit to Eulen, not a bar: a third-party memory system may be evaluated self-hosted, or its ideas reimplemented natively on Postgres, and adopting either is the Founder's decision on the evidence. **[DECIDED — revisitable]**

### 4.6 Authentication & Onboarding

#### 4.6.1 Registration Methods

Email/password plus OAuth providers (Gmail, Facebook, and similar), with institutional (university) email addresses accepted through **generic pattern matching** rather than a curated allowlist of specific university domains. **[DECIDED]**

The primary purpose of this validation is **not** to verify institutional affiliation — it is to **reject disposable/temporary email addresses** used for spam or abuse. Institutional email detection itself is **purely informational**: it does not unlock features, change tier access, or grant any special status. **[DECIDED]**

#### 4.6.2 Onboarding Fields (All Optional)

- Role: teacher or student
- First name or full name
- Residence
- University
- Major

#### 4.6.3 Role Behavior

The teacher/student distinction affects **tone and explanatory framing only** — e.g., how the assistant phrases or contextualizes an answer. It carries **no permission or access differences** at the MVP stage (no admin visibility, no elevated capability for teachers). **[DECIDED]**

#### 4.6.4 Onboarding Completeness & Retrieval Quality

Skipping onboarding fields — particularly university and major — **measurably degrades retrieval quality**, since the retrieval system (Section 4.4.4) depends on that data to scope its per-university/per-major silos. The product should **nudge** students toward completing onboarding without making any field mandatory or blocking. **[DECIDED]**

### 4.7 Conversation System

#### 4.7.1 Language & Context Handling

The conversation system supports **any language** for input, and treats conversation history, retrieved context knowledge, and user-specific context as **critically important to every response** — not just the triggering turn. This is a standing design constraint across the entire conversation pipeline, not a feature limited to any one component.

#### 4.7.2 Message Editing → Branching

Editing a past message **forks the conversation**, producing a new branch from that point forward (the same pattern used by Claude and ChatGPT), rather than silently overwriting or linearly truncating history. **[DECIDED]**

#### 4.7.3 Message Deletion → Soft Delete

Deleting a message is a **soft delete**: hidden from the user-facing UI but retained in backend storage for abuse investigation and audit purposes. **[DECIDED]**

#### 4.7.4 Resending Messages

Resending re-submits a prior message as a new generation request. Combined with the branching model above, a resend on a non-latest message produces a fork; a resend on the latest message simply regenerates in place.

#### 4.7.5 Alternative Responses

Generating an alternative response uses **automatic sampling/temperature variation** on regeneration — the system does not require the user to manually change any setting to get a materially different alternative. **[DECIDED]**

#### 4.7.6 Attachments

**Policy model:** capability- and risk-based, evaluated per file type against two concrete criteria — not a blanket "allow everything" or "allow only X" list:

1. Can the model/infra **actually and reliably** process this file type (parse, transcribe, OCR, or otherwise extract usable content from it)?
2. Does this file type pose a **client-side or server-side risk** (e.g., executable payloads, formats capable of smuggling executables, or types with no safe, verified handling path)?

A type is accepted only if it passes both tests: real processing capability **and** no unmanaged risk. This explicitly rules out flat allow/deny-by-category shortcuts (e.g., "images are always fine," "archives are always risky") in favor of type-by-type, capability-verified decisions made by the engineering team building the ingestion pipeline. The founders have confirmed this ownership explicitly: the literal per-type allowlist is the implementation team's call to make, applying the test above, not a founder-authored list. **[DECIDED — policy mechanism and ownership; the literal type-by-type allowlist is delegated to the implementation team]**

**Size caps [BEST-JUDGMENT, production-standard]:**
- Per-file cap: **25 MB** for documents, images, and spreadsheets/slides; a higher cap (e.g., **200 MB**) for audio/video where such attachments are supported, consistent with common production practice among comparable chat products.
- Per-conversation aggregate attachment budget: a capped multiple of the per-file limit (e.g., a bounded total per conversation) to prevent unbounded storage growth per thread, with tier-based multipliers applied on top (Section 4.9).

**Storage & feeding into the model [BEST-JUDGMENT, production-standard]:**
- Attachments are stored in **object storage** (S3-compatible), not database blobs.
- Before entering the model's context, attachments go through a **type-appropriate ingestion pipeline** — OCR for scanned documents/images containing text, transcription for audio, frame/scene extraction plus transcription for video, direct parsing for structured formats (spreadsheets, presentations) — and are converted into **model-consumable extracted content**, not fed to the model as raw bytes.

### 4.8 Usage Limits

#### 4.8.1 Rolling Window Model

Limits operate on a **dual rolling-window** structure: a shorter window and a longer window, specifically **5 hours** and **5 days** — e.g., a credit allotment per 5-hour window and a separate, larger credit allotment per 5-day window. **[DECIDED — window structure]**

**The numeric credit values are set. [DECIDED]** Derived by an executable, tested simulation package (`eulen-backend/economics/`, 30/30 tests passing) built specifically for this purpose, calibrated against real external comparable-product benchmarks (`eulen-backend/COMPARABLE_USAGE_BENCHMARKS.md` — two large real-traffic conversation-log datasets, controlled tutoring studies, and, most load-bearing, OpenAI's own real telemetry-tuned ChatGPT Plus rolling-window rate limit), not from arbitrary placeholders. Full derivation and decision record: `eulen-backend/EULEN_UNIT_ECONOMICS.md` §10.

| Tier | 5-hour window (credits) | 5-day window (credits) |
|---|---|---|
| Idle | 292 | 950 |
| Mach | 731 | 2,376 |
| Escape | 1,754 | 5,702 |

1 credit = 1 Low-reasoning message (≈1,500 tokens at DeepInfra's DeepSeek-V4-Flash-0731 pricing). The 5-day:5-hour ratio is **3.25×**, deliberately widened from a naive 5× (or a first-pass 2.22× split found too tight by the benchmark research) to absorb a realistic multi-day exam-period usage pattern without granting five independent maximal days. **Priced at DeepInfra's current economics and re-derivable at any time** via the same package's provider-switching mechanism, kept as general configurable-infrastructure flexibility.

**Guiding principle honored by this calibration [DECIDED]:** limits should be **more generous than typical market limits, but not excessively so** — flexible enough to avoid frustrating genuine student usage, without being uncapped or so loose that they undermine the cost model. Verified directly against the benchmark research: the 5-hour window sits at roughly 2.7–4.5× a directly comparable real competitor limit (OpenAI ChatGPT Plus, rate-scaled), and the 5-day window's ratio was widened specifically because the unwidened version would have undermined genuine multi-day exam-period usage, not because it was undercalibrated against the cost model.

**Real Eulen-specific traffic remains deliberately deferred, not a blocker.** Per explicit founder direction (`EULEN_UNIT_ECONOMICS.md` §11.1), this stays a reasonable-benchmarks-and-modeled-assumptions basis until Eulen is live and generating real usage — its absence is not a reason to hedge or delay any pricing/financial decision. Recalibration trigger unchanged: first 30 days of production traffic, or first 1,000 active users, whichever comes first.

**The aggregate/concurrent capacity risk** (many students hitting peak simultaneously during exam periods) has a real growth model behind it — `EULEN_UNIT_ECONOMICS.md` §11.2 anchors it to Jordan's actual tertiary-student population (480,009 total enrolled, Ministry of Higher Education via Petra, 2026-05-14) and three named adoption scenarios (conservative/base/optimistic) built from real external benchmarks. Full milestone-by-milestone concurrency sizing: `eulen-backend/economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md` §9. **DeepInfra's concurrency capacity has since been confirmed by the founders**, closing the gap `eulen-backend/INFERENCE_PROVIDER_COMPARISON.md` had flagged as unconfirmed provider-side capacity. **[DECIDED — DeepInfra concurrency capacity confirmed]**

#### 4.8.2 Role-Independence

Usage limits do **not** differ between student and teacher roles — the role field affects tone only (Section 4.6.3), never quota. **[DECIDED]**

#### 4.8.3 Exhaustion Behavior

On hitting a limit: **hard block**, unless the user has **paid overage credits** available, in which case usage continues by drawing against purchased overage (the same pattern used by Claude's API/consumer overage model). **[DECIDED]**

#### 4.8.4 Quota Pooling

- **Attachments and text messages share the same credit pool.**
- **Web search draws from a separate, distinct quota.**

**[DECIDED]**

### 4.9 Subscription Plans & Monetization

#### 4.9.1 Plan Names & Prices

| Plan | Price |
|---|---|
| **Idle** | Free |
| **Mach** | $10 / month |
| **Escape** | $30 / month |

**[DECIDED]**

#### 4.9.2 Feature Differentiation Matrix

The founders authorized best-judgment design of the actual per-tier differentiation across a defined set of axes. The following matrix is a production-grade first pass, intended as a working baseline for further calibration — not a locked pricing spec:

| Feature Axis | Idle (Free) | Mach ($10) | Escape ($30) |
|---|---|---|---|
| Usage limit multiplier | Baseline | Elevated multiplier over Idle | Highest multiplier |
| Priority queue | Standard queue | Priority queue | Highest priority queue |
| Attachment size / count | Base caps (Section 4.7.6) | Increased caps | Highest caps |
| Web search quota | Included, capped | Higher cap | Highest cap |
| Deep research escalation *(beyond the always-on baseline retrieval described in Section 4.4.2)* / extended reasoning | Not included | Limited access | Full access |
| Document / spreadsheet / slide working support | Document canvas only (prose/academic writing) | Full — adds spreadsheet and slide sub-editors | Full, with higher throughput |
| Agent multi-tasking | Not included | Not included | Included |
| Personalized dashboard with task widgets | Not included | Basic dashboard | Full dashboard |
| Scheduled/automated tasks with push results | Not included | Not included | Included |
| Reasoning behavior headroom | Low/Medium only | Low/Medium/High | Low/Medium/High, prioritized compute |
| Plugin/skill support (platform-provided, agent-created, user-created) | Platform-provided skills only | Platform-provided + agent-created skills | Full support including user-created skills |

**[BEST-JUDGMENT — matrix content; tier names and prices are DECIDED]**

#### 4.9.3 Institutional / Bulk Licensing

Institutional licensing — a university purchasing seats for its student body — is **in scope for the MVP**, not deferred. This is a fourth commercial track alongside Idle/Mach/Escape, and its mechanics are founder-decided:

- **Sign-up: sales-assisted only.** No self-serve institutional purchase flow — a university reaches an agreement through a salesperson, not a checkout page. **[DECIDED]**
- **Seat provisioning: unique activation keys.** Each purchased seat is a single-use activation key. A student redeems a key as part of account creation — possessing a valid key is itself the proof of eligibility; no separate university-email verification step is required for institutional activation. **[DECIDED]**
- **Seat entitlement: a full annual subscription, one tier per institution.** A seat is an annual **Mach** or **Escape** subscription (the institution picks one tier for the whole purchase, not a mix) — not a separate institutional-only tier. Pricing is the existing annual sticker price times seat count, **with a volume discount**:

  | Seats | Discount |
  |---|---|
  | 10–49 | 10% |
  | 50–199 | 20% |
  | 200–499 | 30% |
  | 500+ (flagship/anchor deals) | up to 35–40%, negotiable |

  Derived directly from Mach/Escape's own already-decided pricing and this economics model's own completed margin simulations, not further external research (per explicit founder direction) — full derivation in `eulen-backend/EULEN_UNIT_ECONOMICS.md` §11.3. The finding behind the schedule: at current DeepInfra economics, cost is **not** the binding constraint on institutional discounting — Mach clears a 50%-true-margin floor up to a 90% discount, Escape at every level tested up to 90% — so this schedule is set by market/positioning judgment (avoiding undervaluing the product), not by what the unit economics would technically allow. It should be re-checked if the underlying provider or model is ever changed for ordinary vendor reasons, the same way any cost-derived pricing decision would be. **[DECIDED]**
- **Billing: institutional invoice as primary, individual Stripe as fallback, in two distinct cases.** The institution is billed as one lump invoice covering the seat pool. Individual Stripe billing applies in two separate situations: (1) **overage** — a student on an institutional seat who wants usage beyond what the seat includes pays for it individually, via their own card, exactly like the overage-credit mechanic that already applies to individual subscribers; (2) **institutional payment failure** — if the institution's renewal lapses (non-renewal, contract expiry, delayed or failed payment), the system first attempts to charge the affected student's own personal card if one is on file; if none is available, the seat follows the same expiration/downgrade handling as any other subscription. This means a student on an institutional seat must still be able to add a personal payment method in their own account settings, purely as a standing fallback, even while their access is fully covered by the institution. **[DECIDED]**
- **Access loss: the standard subscription-expiration flow, not a bespoke institutional one.** Graduation, transfer, or the institution simply not renewing all resolve the same way — the seat expires like any other subscription lapse, using the same paused/resumable entitlement handling already decided for individual downgrades. No separate institutional-specific access-revocation mechanism is needed. **[DECIDED]**
- **Admin visibility: one designated admin account per institution**, with a dashboard showing seats used, who holds each seat, and usage statistics. No multi-admin or role-based permission system at MVP. **[DECIDED]**

**[DECIDED — mechanics and volume-discount schedule both specified above]**

#### 4.9.4 Payment Processing

**Stripe** is the sole payment processor. No MENA/regional-specific payment rails are required. **[DECIDED]**

#### 4.9.5 Pricing Fairness

There is **no student-verification discount tier** — pricing is flat across Idle/Mach/Escape regardless of institutional email verification status. Verified institutional email remains purely informational (Section 4.6.1). **[DECIDED]**

### 4.10 Web Search, Elicit & Agentic Tooling

#### 4.10.1 Two Distinct Categories of Tooling

It's important to distinguish two categories that behave differently:

1. **User-toggleable capability: Web Search.** Web search is **always available** to the user as a capability that can be **enabled or disabled** (e.g., a setting or per-conversation toggle). Once enabled, its actual **invocation is agentic** — the model decides, per turn, whether a web search call is warranted; the user does not manually fire individual search queries.
2. **Native, non-toggleable infrastructure: Elicit and Firecrawl.** These operate as **native components of the model's own tool-use/knowledge layer**, invoked automatically per Section 4.4.2's routing logic. They are not user-facing toggles — they are core infrastructure that exists "underneath" the assistant's responses whenever the model determines they're needed.

**[DECIDED — reconciles the "toggleable" and "native, not toggleable" framing: the toggle governs whether web search as a capability is available in the conversation at all; invocation timing within that capability, and Elicit/Firecrawl invocation entirely, are model-driven]**

#### 4.10.2 Scraped Content Caching

Content retrieved via Firecrawl-powered web scraping is **cached and stored for reuse across users** — a shared cache rather than a fetch-per-user-per-query model, reducing redundant scraping cost and latency. **[DECIDED]**

### 4.11 Future Tools (Flagged for Later, Not MVP)

**Connectors** and **MCP (Model Context Protocol) integrations** are acknowledged as directionally planned but are **not** part of Eulen's initial tool surface. See Section 6.

### 4.12 Platform Rollout

| Stage | Platform | Technology |
|---|---|---|
| **1 (MVP launch)** | Web | TypeScript + Vite + shadcn/ui |
| **2** | Mobile — Android & iOS | Fully native (Swift for iOS, Kotlin for Android) |
| **3** | Desktop — Windows & macOS | Tauri |

**[DECIDED]**

Notes:
- Eulen **launches web-only**; mobile and desktop are explicitly sequenced after, in that order.
- Mobile is **fully native** rather than a cross-platform framework — a deliberate choice over something like React Native, despite the web stack being TypeScript-based.
- Desktop uses **Tauri**, favoring its lighter footprint and native-adjacent performance over Electron.
- All three platform builds (mobile and desktop included) remain part of the **Track B design scope** now, even though their market rollout happens in stages — see the Section 2 distinction between Delivery Tracks and Rollout Stages.

### 4.13 Technology Stack

**Frontend (web):**
- **TypeScript**, built with **Vite**
- **shadcn/ui** as the exclusive component library — **no native/raw HTML elements**; every UI element is a customized shadcn/ui component. This is a hard constraint on how the frontend is built, not a stylistic suggestion.

**Backend:**
- **Python**, framework: **FastAPI**
- Held to a **production-grade, dependency-first standard** — deliberately excluding "manual sloppy work." This is an explicit quality bar set by the founders for the backend implementation, to be enforced during the Eulen backend design phase.

### 4.14 Infrastructure & Inference

**No training infrastructure is required. [DECIDED]** Eulen's inference infrastructure is a **managed third-party provider serving an existing model** — the current pairing (DeepInfra serving DeepSeek-V4-Flash-0731) and its full economics live in `eulen-backend/economics/`, not hardcoded here (Section 4.2.1).

**Expected MVP scale:** hundreds of concurrent users at launch. **[DECIDED]**

**Saturation handling:** a **queueing** mechanism absorbs load beyond available inference capacity, rather than hard-failing requests outright. **[DECIDED]**

### 4.15 Security, Abuse Prevention & Adversarial Resilience

Given the founders' security/reverse-engineering background, this section is treated as first-class product scope, not an afterthought.

**Required protections [DECIDED — in MVP scope]:**
- **API key extraction protection** — safeguarding backend credentials and inference API keys from client-side or infrastructure-level exposure.
- **Anti-scraping / anti-cloning protection** — preventing competitors from systematically extracting the assistant's prompts, behavior, or knowledge-base structure through automated interrogation of the product.
- **Prompt injection / jailbreak defense** — explicitly in scope for the MVP, not deferred to a later phase.

**Free-tier abuse prevention [DECIDED — in MVP scope]:**
- **CAPTCHA** at signup and/or suspicious-activity checkpoints
- **Email verification gate** before full account activation
- **Device fingerprinting** to detect and throttle scripted/bot signup abuse

The specific technical mechanisms for each (e.g., which prompt-injection defense architecture, which fingerprinting provider) are implementation decisions for the Eulen backend design phase and are not resolved in this concept document.

### 4.16 Localization & Dialect Behavior

#### 4.16.1 Languages

- **English** — UI and chat, primary from launch.
- **Arabic** — chat first, with **full right-to-left (RTL) UI support required at MVP** (not deferred to a later phase — the RTL UI requirement stands as an MVP-level requirement independent of Arabic chat's own sequencing behind English). **[DECIDED]**

#### 4.16.2 Dialect Behavior

Eulen is steered toward a **Jordanian Arabic (Northern Levantine)** dialect preference, expressed as a system-prompt/inference-time instruction, but at inference time it **detects the dialect present in the user's input and mirrors it**, rather than always defaulting to Jordanian regardless of how the student writes. A Gulf-dialect speaker writing in Khaleeji should receive Khaleeji-inflected responses, not forced Jordanian phrasing. **[DECIDED — dialect-adaptive, not dialect-fixed]**

**Implication:** dialect-mirroring quality across dialects depends entirely on the **served model's own general Arabic dialect competence** — Eulen has no training of its own with which to extend or narrow it. Dialect-mirroring quality is therefore a **model-selection consideration** (Section 4.2.1), not something Eulen can tune itself. **[BEST-JUDGMENT — technical implication]**

### 4.17 Legal, Data & Compliance Posture

- **Compliance framework:** none specifically targeted at this stage (no FERPA-equivalent, no GDPR-specific program); the founders have explicitly confirmed this posture, to be revisited only if the user base scales beyond Jordan or into more regulated markets. **[DECIDED — no framework targeted; revisit trigger is scale beyond Jordan or entry into regulated markets]**
- **Data retention:** conversations and attachments are retained **indefinitely**. **[DECIDED]**
- **Age minimum:** no minimum age is enforced or verified at registration. **[DECIDED]**

---

## 5. Future Scope (Beyond the Six Named Deliverables)

This section is intentionally exhaustive, covering everything discussed or implied that falls outside Track A and Track B as currently scoped. Nothing here is scheduled — it exists to make sure no idea from the broader concept gets silently dropped.

### 5.1 Product & Tooling Expansion

- **Connectors** — third-party service integrations for the assistant (analogous to how modern AI assistants connect to calendars, task managers, docs, etc.)
- **MCP (Model Context Protocol) support** — allowing the assistant to interoperate with external MCP-compliant tools and servers
- **Continuous book-library ingestion** — expanding the one-time scan-and-index pass (Section 4.3) into an ongoing pipeline: new textbook scans → new retrieval-index updates, on some future cadence not yet designed
- **Additional languages** beyond English and Arabic
- **Additional Arabic dialects**, beyond relying on the served model's own dialect competence outside Jordanian/Levantine (Section 4.16.2)
- **Teacher-specific functionality** — moving beyond Eulen's tone-only role distinction toward actual permissioned capability for teachers (e.g., class-level visibility, uploading supplementary materials, moderating student use)
- **Institutional/LMS integrations** — deeper ties into university learning-management systems, beyond Eulen's seat-licensing model
- **Student-verification discount tier** — reconsidering flat pricing (Section 4.9.5) if verified-student pricing becomes strategically useful
- **Regional payment method expansion** — beyond Stripe-only, if MENA-specific rails become necessary for conversion or compliance reasons
- **Model lineage expansion** — future "Aimware `<Model>` `<Version>`" releases beyond Eulen 1, potentially including specialized or higher-capability variants
- **Multi-product lab portfolio** — Aimware Labs shipping additional products beyond the flagship university assistant, each represented on the marketing site's Products section (Section 3.2) as the portfolio grows

### 5.2 Compliance & Legal

- Evaluation of whether a FERPA-equivalent or GDPR-aligned compliance posture becomes necessary as the user base grows or expands geographically (Section 4.17's confirmed revisit trigger)
- Data retention policy review — the current indefinite-retention stance (Section 4.17) is a reasonable default at this stage but is a candidate for future revisiting as data volume and regulatory exposure grow
- Execution of the trademark/domain clearance for "Aimware" the founders have now initiated (Section 1.2) — the clearance outcome and any resulting brand/naming implications are not yet known

### 5.3 Organizational

- Team and role structuring between Polaris, Mohammed, and any future hires or collaborators — explicitly deferred, to be planned separately outside this document (Section 1.4, Section 2.1)
- Ownership/responsibility framing for the six deliverables and beyond — explicitly left to the founders to determine independently

---

## 6. Glossary

| Term | Definition |
|---|---|
| **Aimware Labs** | The parent AI infrastructure lab entity; standalone, parallel to Aura Labs |
| **Aimware `<Model>` `<Version>`** | The model-naming convention (e.g., "Aimware Eulen 1") |
| **Eulen** | The product, served by a managed third-party inference provider — not an Aimware-trained fine-tune (Section 4.2.1). `eulen.ai`; pronounced *OY-len* |
| **Track A / Track B** | This document's project-level delivery sequencing: marketing site, then Eulen |
| **Rollout Stage 1/2/3** | Within Track B: web → mobile → desktop, in that order |
| **Elicit** | The third-party research-paper assistant product (elicit.org/elicit.com), integrated as a native, conditionally-invoked knowledge component |
| **Firecrawl** | Web scraping infrastructure powering the assistant's web-search/retrieval capability |
| **Book library** | The scanned/OCR'd Jordanian-university textbook corpus (Section 4.3); a retrieval source in the knowledge layer (Section 4.4.4) |
| **RAG** | Retrieval-Augmented Generation — the *only* mechanism for per-university/per-major specialization, since no training-time customization occurs (Section 4.3.3) |
| **Bluud** | An unrelated prior platform (FastAPI + Vite/React) referenced only as an *architectural pattern* for Eulen's contextual memory layer — not reused as code |
| **Idle / Mach / Escape** | Eulen's three subscription tiers: Free / $10 / $30 |
| **Rolling window (5h/5d)** | The dual usage-limit structure governing credit consumption |
| **Anti-marketing voice** | The lab-wide copy philosophy (radical, anti-hype, consumer-perspective) governing both the marketing site and in-product language — distinct from, and independent of, the site's Anthropic/Moonshot-referenced visual quality bar |

---

*End of document.*
