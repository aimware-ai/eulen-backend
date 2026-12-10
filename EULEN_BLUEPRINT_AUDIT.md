# Eulen UX Blueprint — Audit

**Purpose.** A skeptical, evidence-based audit of `EULEN_UX_BLUEPRINT.md`, classifying every substantive claim in it against what's genuinely settled, what's a reasonable but unconfirmed inference, what was a real fork the blueprint picked a side of silently, what needs research rather than a founder vote, and what can safely wait for the implementation phase. It exists so the founder can see, in one place, everywhere the blueprint might be dressing up a guess as a decision.

**Authority.** `EULEN_UX_BLUEPRINT.md` is the authoritative product/UX spec; this document is the audit of it, not a competing source. Every fork it surfaced carries the founder's resolution and the blueprint section that specifies it, **including alternate-modality outputs (item 14), resolved by founder decision on 2026-08-21**.

**Method.** Full read of `EULEN_UX_BLUEPRINT.md`, `EULEN_VOICE.md`, the eulen-backend `CLAUDE.md`, `APP_RETENTION_PSYCHOLOGY_PLAYBOOK.md`, `PRICING_PSYCHOLOGY_REPORT.md`, `AIMWARE_CONCEPT.md` (with full attention to its `[DECIDED]`/`[BEST-JUDGMENT]`/`[OPEN]` tags), `AIMWARE_VOICE.md`, `EULEN_COMPETITIVE_LANDSCAPE.md`, and all six underlying competitor reports (Perplexity, Elicit, Anara, SciSpace, Consensus, Paperguide). Every finding below is tagged with exactly one label:

- **DECIDED** — genuinely fixed by the founders, traceable to a `[DECIDED]` tag in `AIMWARE_CONCEPT.md` or to a founder choice the blueprint explicitly attributes to the session (unified Writer, full-workspace IA, auto-suggested-confirmed deep research, etc.).
- **INFERRED, CAN CONFIRM** — a reasonable, uncontroversial extrapolation the blueprint states with more confidence than it's earned. Likely fine as written; flagged so it gets an explicit nod rather than riding on unexamined momentum.
- **RESOLVED BY FOUNDER DECISION** — a genuine fork with defensible options on more than one side and real product consequences, which the blueprint had picked silently. Each carries the decision and the blueprint section that now specifies it.
- **REQUIRES EXTERNAL RESEARCH** — the right answer depends on facts not yet gathered, not on founder preference.
- **DEFER TECHNICALLY ONLY** — a real open question that doesn't need to reshape this blueprint; any reasonable backend can satisfy it later without a UX rewrite.

---

## Summary — every founder-decision item, in one place

| # | Question | Resolution |
|---|---|---|
| 1 | **Does Idle (free) get Writer at all?** The blueprint put Writer in Idle's baseline in two places (§7.1, §10.2 — "at base throughput" / "Base") while the concept doc's tier matrix said "Not included" on Idle. Two documents claiming authority over the same fact, disagreeing. | **Idle gets the document canvas only** — the student's own prose and academic writing, with **no Eulen drafting** (founder decision, 2026-12-10, consistent with `EULEN_BACKEND_ARCHITECTURE.md` §32.110: Idle's one free session is a chat turn, so a draft is a paid plan's action); the spreadsheet and slide sub-editors start at Mach. Both documents now say this (`EULEN_UX_BLUEPRINT.md` §4.3, §10.2; `AIMWARE_CONCEPT.md` §4.9.2). |
| 2 | **What does "spreadsheet/slide working support" mean inside a "rich-text document canvas"?** A rich-text canvas is not a spreadsheet grid or a slide editor — they're different UI paradigms entirely. | **Three sub-editors sharing one shell** — a rich-text document canvas, a lightweight spreadsheet grid, and a simple slide editor, sharing one navigation shell, one citation/grounding plumbing, and one drafts-with-you interaction model (`EULEN_UX_BLUEPRINT.md` §4.3). |
| 3 | **What can a student export, and to what formats?** No export capability was specified anywhere for Writer documents, Library items, Deep Research results, or agent-task outputs — a category every competitor researched treats as table stakes (DOCX/PDF/CSV/BibTeX/RIS). | **Full export parity from day one, every tier** — DOCX/PDF for documents, CSV/XLSX for tables and spreadsheets, PPTX for slides, BibTeX/RIS for citations (`EULEN_UX_BLUEPRINT.md` §13.1, §13.3). |
| 4 | **Is there a self-service account deletion / data export path, and is deletion soft or a real purge?** The blueprint's journeys contained no such flow. Message deletion is soft and retained indefinitely (`AIMWARE_CONCEPT.md` §4.7.3, §4.17) — does account deletion inherit that same indefinite-retention default, or does a user get an actual purge? | **Self-service soft delete, mirroring message deletion** — hidden immediately from the student's view and from Eulen's future responses, data retained on the existing indefinite-retention posture rather than a second, separately-invented one (`EULEN_UX_BLUEPRINT.md` §9.9). |
| 5 | **What happens to a user's stuff on downgrade or payment failure?** Scheduled/recurring agent tasks, in-flight deep research, agent-created and user-created skills, and Dashboard state would all disappear or become inaccessible if a user dropped from Escape/Mach to Idle — an outcome the blueprint never designed. | **Paused, resumable on re-upgrade — nothing is lost.** Scheduled agent tasks, in-flight deep research, skills, and Council/study-group access all go dormant rather than being deleted, and a lapsed card is handled the same way as a deliberate downgrade (`EULEN_UX_BLUEPRINT.md` §10.8). |
| 6 | **Should skills be reviewable/moderated, given they're persistent, user-authored instruction content?** `AIMWARE_CONCEPT.md` §4.15 names prompt-injection/jailbreak defense as explicit MVP security scope. A user-created skill is functionally close to a small, persistent system-prompt fragment the student writes once and it fires automatically forever after. Nothing in the blueprint or concept doc connected Skills to this security requirement. | **Structurally limited privilege, not review.** Running a skill is architecturally identical to the student typing its instruction directly — no elevated tool access, no bypass of the prompt-injection defenses already in MVP scope (`EULEN_UX_BLUEPRINT.md` §7.5). |
| 7 | **Can skills be shared between students, or are they strictly private to their author?** Not addressed anywhere upstream, and not in the blueprint's original Skills specification. | **A shareable community library.** A student can publish a user-created skill for others to discover; published skills pass a lightweight review for content quality and appropriateness before public listing, private ones need none (`EULEN_UX_BLUEPRINT.md` §7.5). |
| 8 | **Should a student be able to explicitly scope a question** ("using only this file," "just my Bio 301 notes"), the way Anara's Library/Web/Auto toggle + @-mention pattern works — or does Eulen always auto-scope invisibly, with no manual override, as the blueprint originally implied? | **An explicit per-turn scope control, layered on top of automatic scoping.** An @-mention or attach-scoped picker points a single turn at a Library item, an upload, or the declared course context; automatic scoping stays the default for any turn the student doesn't scope, and the RAG silo mechanism underneath is never exposed (`EULEN_UX_BLUEPRINT.md` §6.7). |
| 9 | **What does the "queued" state (`EULEN_UX_BLUEPRINT.md` §12.3) actually show — an ETA/position, or just an honest "you're queued"?** A real product-trust decision: false-precision ETAs erode trust when wrong, but a bare "queued" with no signal is close to the SciSpace "Coffee Break" pattern the blueprint elsewhere holds up as a negative example. | **No estimate, ever** — "you're queued, I'll start as soon as I can," with a visible status and never a number or countdown. Never wrong, because it never claims anything specific (`EULEN_UX_BLUEPRINT.md` §12.3). |
| 10 | **Should Eulen ever offer annual billing?** Not decided in `AIMWARE_CONCEPT.md`, left undesigned by the blueprint, and absent from its open-items table — a gap in that table itself. | **Annual at launch, alongside monthly**, with the toggle defaulting to annual and monthly demoted to the secondary option (`EULEN_UX_BLUEPRINT.md` §10.1). |
| 11 | **Should Eulen ship reference-manager round-tripping** (Zotero/Mendeley/EndNote import, `.bib`/`.ris` export)? Every one of the six competitors researched ships this; it's cheap, high-goodwill, and the audience (Jordanian/Levantine university students and academics) plausibly already uses this tooling. It was absent from the blueprint entirely. | **In MVP scope.** Zotero/Mendeley/EndNote library import is a Library capability included on every tier, and BibTeX/RIS export is part of the export taxonomy (`EULEN_UX_BLUEPRINT.md` §4.2, §10.2, §13.1). |
| 12 | **Does a flashcard/quiz output get a dedicated review UI, or does it just render as chat text?** Flashcards are named as an example Skill (§7.5) and practice questions as an agent-task output (§7.4), but no artifact format, review surface, or (e.g. spaced-repetition) interaction pattern was defined anywhere for either. | **A lightweight, purpose-built review surface** — flip/reveal for flashcards, multiple-choice or short-answer for quizzes — living inside Library or Writer rather than rendering as chat text (`EULEN_UX_BLUEPRINT.md` §13.2). |
| 13 | **When a student's university or major changes mid-use** (transfer, new major declaration, graduation), does Eulen do anything explicit, or is it a silent Settings field edit with retrieval scope simply following the new value? What happens to memory entries anchored to the old context? | **Eulen acknowledges the change conversationally**, in character, rather than the retrieval scope silently following the new value. What happens to memory entries anchored to the old context was left a `[BEST-JUDGMENT]` implementation detail (`EULEN_UX_BLUEPRINT.md` §5.10) and is resolved as of 2026-09-29: kept distinguishable, never blended (`EULEN_BACKEND_ARCHITECTURE.md` §11.7). |
| 14 | **Should audio-summary or other alternate-modality outputs (podcast-style summaries, generated diagrams/visuals) be in scope?** A direct competitor (SciSpace) ships audio summaries; it's a clean fit for exam-cram/commute use cases specific to this audience, and nothing anywhere rules it in or out. | **Resolved by founder decision, 2026-08-21 — diagrams in scope as validated code; audio summaries out of MVP scope** (`EULEN_UX_BLUEPRINT.md` §13.1, `EULEN_BACKEND_ARCHITECTURE.md` §16.4.1, §32.70). Diagrams cost only output tokens from the model already serving every turn and require no vision-capable model; audio would add a TTS vendor, a per-minute cost line and an Arabic-parity problem against §22.1. |
| 15 | **Does the entitlement matrix (§10.2) intend export-capability differences by tier**, the way most competitors gate export formats (e.g. CSV/BibTeX behind a paid tier)? The matrix had no export row at all — tied to #3, but a distinct tier-design question once export exists. | **Export parity across all tiers** — not tier-gated, matching the baseline every competitor researched ships and the "you own your work" expectation the competitive research flagged (`EULEN_UX_BLUEPRINT.md` §13.3). |

---

## 1. Overview & Positioning

### 1.1 "What Eulen is," one paragraph (§1.1)

**DECIDED**, in substance. The core claims — bilingual English/Arabic, university-coursework-scoped corpus rather than open web, memory across sessions, doing "the unglamorous parts of academic work" — all trace directly to `AIMWARE_CONCEPT.md` §4.1–4.4 and the founder's stated product framing. The specific sentence-level phrasing is the blueprint's own composition, but nothing in it asserts anything beyond what's already fixed upstream.

### 1.2 Vision (§1.2)

**INFERRED, CAN CONFIRM.** The claim that every researched competitor "was built for researchers first and adapted, awkwardly, for students" is a synthesis of the competitive research (Paperguide's audience drift, SciSpace's persona sprawl, Anara's elite-institution social proof — all independently documented in the six reports), not a founder statement. It's an accurate reading of the source material and a defensible rhetorical frame for positioning Eulen, but it is the blueprint constructing a narrative from research, not relaying a founder decision. Worth a quick founder nod since it's the load-bearing frame for the whole positioning section, but it isn't itself a fork — nobody researching this space would draw a materially different conclusion from the same six reports.

### 1.3 Positioning table (§1.3)

Row by row:

- **"Who it's built for"** — DECIDED (Jordanian/Levantine students is the stated audience per `AIMWARE_CONCEPT.md` §4.1/§4.6, with the Jordanian/Levantine focus following from §4.3.1 and §4.16.2).
- **"Trust mechanism... as a personality trait"** — INFERRED, CAN CONFIRM. The underlying fact (citation grounding, always-on) is DECIDED (§4.4.2). The framing of it as "a personality trait... because that's who it is" is the blueprint's own rhetorical construction, borrowing from `EULEN_VOICE.md`'s "precision as a form of respect" language. Reasonable, but it's editorial synthesis, not a cited decision.
- **"Reasoning control... A real, user-facing Low/Medium/High dial"** — DECIDED (§4.2.4). The claim that "none found anywhere in the category" is externally verified — every one of the six competitor reports independently confirms this absence (see §"What the whole category has already converged on," point 3, in `EULEN_COMPETITIVE_LANDSCAPE.md`). This is one of the strongest-evidenced claims in the whole blueprint.
- **"Language... Bilingual by design, full RTL at MVP, dialect-mirroring"** — DECIDED (§4.16). Also externally validated: the competitive landscape doc found this gap unclaimed by every competitor researched, including a well-funded one (Perplexity) that answers in Arabic but keeps an English-only interface.
- **"Relationship... A character with memory... a streak"** — DECIDED in the "character" half (per `EULEN_VOICE.md` §1, a founder-authorized override). See §1.4 below for a real tension this creates.
- **"Pricing shape... Three flat, disclosed tiers"** — DECIDED (§4.9.1, §4.9.5).

### 1.4 "What Eulen explicitly is not" (§1.4)

- **"Not a general-purpose chatbot"** — DECIDED, directly from §4.4.2's mandatory baseline grounding.
- **"Not a systematic-review or professional-research tool"** — INFERRED, CAN CONFIRM. `AIMWARE_CONCEPT.md` never states this explicitly; it's the blueprint's own boundary-drawing, built by contrast against Elicit/Anara/Paperguide's audience drift toward pharma/HEOR/enterprise buyers. Given Track B's stated audience is university students and the concept doc's Track A boundary discipline (§3 of `aimware-backend`'s `CLAUDE.md`) sets a precedent for guarding against scope creep, this is a sound inference — but it is worth naming as an inference rather than a citation, because it's the sentence that rules out an entire category of features audited in §4 below (PRISMA workflows, systematic-review screening, data-extraction tables).
- **"Not a plagiarism-writing shortcut"** — DECIDED at the voice level (`EULEN_VOICE.md` §7's worked example, "It won't write your paper for you," is an explicit founder-ratified line). The specific claim that "the Writer surface drafts *with* the student" as the mechanism proving this is the blueprint's own interpretation of what "unified writing support" (a `[BEST-JUDGMENT]` line in `AIMWARE_CONCEPT.md` §4.9.2) should mean in practice — reasonable, but see the Writer-scope findings in §3 and §6 below for how underspecified the actual mechanism still is.
- **"Not a companion/entertainment product"** — **Worth flagging as a real tension, not a settled fact.** `EULEN_VOICE.md` §1 states plainly: "Eulen is not a company talking about a product. Eulen is the thing the student is talking *to*. It has a stable, describable personality, and it speaks as itself, in first person." That is about as strong a definition of a companion-style character as exists short of literally naming it one. The blueprint's own §1.3 positioning table calls the user relationship "a character with memory, a visible sense of your history, and a streak that reflects real use" — again, textbook companion-product language. §1.4 then asserts Eulen is explicitly *not* a companion/entertainment product, with the justification "every feature still points back at coursework getting done." That justification may well be the correct line to draw (a companion product optimizes for its own engagement; Eulen's character serves an external task) — but the blueprint asserts the distinction exists without ever stating *where* the line is, and a first-person, memory-holding, streak-tracking, personality-bearing product is genuinely close to the category it's disclaiming. This is not a request to change anything — EULEN_VOICE's personification is DECIDED and outside this audit's scope to relitigate — but the "not a companion" claim in §1.4 is an assertion, not a demonstrated boundary, and deserves the founders' eyes if the product ever drifts toward more companion-shaped retention mechanics (see the Retention section, §11 of the blueprint, and the still-undecided weekly-recap artifact).

---

## 2. Audience & Messaging

### 2.1 The needs/motivations/problems table (§2.1)

The "moment" and "what they need" columns are well-grounded:

- **"Staring at 400 pages before an exam"** — DECIDED. This is drawn almost verbatim from `AIMWARE_VOICE.md`'s founder-ratified hero-copy example ("there are four hundred pages you haven't read").
- **"A question they'd never ask in a lecture hall"** — DECIDED. Directly sourced to Eulen's own tagline ("Ask it what you'd never ask out loud").
- **"A confusing paragraph in a required text," "A paper or assignment due soon," "Managing five courses at once"** — INFERRED, CAN CONFIRM. None of these three trace to a specific founder statement; they're plausible, uncontroversial scenarios constructed to round out the table. Reasonable, low-risk, but genuinely invented rather than sourced.

The **"What they're afraid of"** and **"What 'done well' looks like"** columns are the least evidence-based part of the whole blueprint — every entry in both columns is narrative texture invented to make the table feel complete, not traced to any founder statement, competitive finding, or design principle. None of it is objectionable, but it's worth naming explicitly as the part of §2 built purely for narrative completeness rather than derived from anything: **INFERRED, CAN CONFIRM**, with the caveat that "can confirm" here means "plausible and harmless," not "evidenced."

### 2.2 Secondary user: the educator (§2.2)

**DECIDED.** Directly sourced to `AIMWARE_CONCEPT.md` §4.6.3 (tone/framing only, no capability difference) and §6.1 (teacher-specific capability is explicit future scope).

### 2.3 Tertiary user: the institutional buyer (§2.3)

**Correctly and deliberately light.** The blueprint kept this section to needs and register rather than inventing mechanics it wasn't authorized to invent; the mechanics and volume-discount schedule are specified upstream in `AIMWARE_CONCEPT.md` §4.9.3 and reflected in the blueprint's §5.9 and §10.6. No finding here.

---

## 3. UX & User Journey

This is the area with the most quiet assumptions, as the task anticipated. Findings below follow the blueprint's own structure (§5 journeys, §6 interaction patterns), then name journeys/states missing entirely.

### 3.1 Onboarding shape — "contextual nudge, not a wizard" (§5.3)

**INFERRED, CAN CONFIRM — but genuinely not a cited founder decision, worth naming precisely because the blueprint's own framing implies more authority than it has.** The blueprint's introduction explicitly lists examples of things that *were* founder decisions in-session (full-workspace IA, auto-suggested-confirmed deep research). Onboarding-as-inline-nudge is not among them. Its actual grounding is: (a) `AIMWARE_CONCEPT.md` §4.6.2's "all fields optional, non-blocking" `[DECIDED]` constraint, plus (b) the eulen-backend `CLAUDE.md` §2/§3's "best interface is no interface" design philosophy. Both are real and DECIDED in their own right, but "therefore the shape must be a single inline nudge inside empty Chat, not a skippable multi-screen sequence" is an inference the blueprint draws, not a decision it was handed. The inference is sound — a blocking wizard would violate the optional/non-blocking constraint outright — but a *skippable, multi-field, dismissible* wizard-style flow (still fully optional, still non-blocking) would equally satisfy the same upstream constraint and is exactly the model several competitors use for lighter-weight preference capture. The specific choice of *where* the nudge lives (inline in Chat vs. a separate one-time skippable screen) is a UX decision the blueprint made, not one it was given. Low-risk to leave as written; worth a quick confirm rather than treating as closed.

The specific mechanic details layered on top — the nudge resurfaces "later, once," triggered by "a course-specific question with no university/major on file" — are `[BEST-JUDGMENT]`-grade product decisions with no meaningful downside either way; not worth escalating to a founder-decision item on their own.

### 3.2 Empty states (§9.8)

**Mixed.** Empty Chat's copy ("What are we working on?") is **DECIDED** — it's the literal worked example in `EULEN_VOICE.md` §7. The other three (Library, Dashboard, memory panel) are **INFERRED, CAN CONFIRM** — constructed by extension of the same "situational and warm" principle (`EULEN_VOICE.md` §4.3, `AIMWARE_VOICE.md` §5.6), not independently sourced, but low-risk and consistent with the pattern that is genuinely decided.

### 3.3 The "queued" state (§12.3)

**RESOLVED BY FOUNDER DECISION** — summary table item 9. The blueprint correctly identified that a genuine queued state is *needed* (a direct, sound inference from `AIMWARE_CONCEPT.md` §4.14's queueing-under-saturation requirement) without specifying what it shows. That mattered because the blueprint elsewhere (§10.3) treats SciSpace's undisclosed mid-task cliff as the cardinal sin to avoid, and the same honesty standard applies: a queued state with no information is close to that failure mode in miniature, while a queued state with a fabricated-feeling ETA risks the "never fabricate" line running through `EULEN_VOICE.md` §2.3. The decision splits that difference by refusing to estimate at all — visible honest status, never a number (`EULEN_UX_BLUEPRINT.md` §12.3).

### 3.4 Branch-indicator UI for message editing (§6.1)

**INFERRED, CAN CONFIRM.** The underlying behavior (editing forks, "2/3 with arrows" affordance) is DECIDED at the behavioral level (`AIMWARE_CONCEPT.md` §4.7.2) and the specific UI affordance is explicitly modeled on a well-established, low-risk precedent (Claude/ChatGPT). Nothing here rises to a real fork.

### 3.5 Lifecycle states the journeys did not cover

The task asked whether the journeys cover every lifecycle state a real product needs. Three real gaps, in order of consequence, each now closed by a founder decision, plus two that genuinely don't need one:

1. **Account deletion and data export.** No user-initiated account-deletion or data-export flow existed anywhere in the journeys. `AIMWARE_CONCEPT.md` §4.17 sets indefinite retention and no targeted compliance framework, and message deletion is explicitly soft (retained for abuse/audit) — so the live question was whether account deletion inherits that same soft-delete-and-retain model, and whether a self-service button exists at all. **RESOLVED BY FOUNDER DECISION** (summary table item 4; `EULEN_UX_BLUEPRINT.md` §9.9).

2. **Entitlement loss on downgrade or payment failure.** The blueprint designed what each tier includes (§10.2) without designing what happens to a student's *existing* work when they lose a tier — a recurring-monitoring task mid-cycle, an incomplete deadline-prep plan, a user-created skill, Dashboard state. Not a hypothetical edge case: overage/downgrade is a first-class part of the pricing model the blueprint designs around (§10.4, §10.5). **RESOLVED BY FOUNDER DECISION** (summary table item 5; `EULEN_UX_BLUEPRINT.md` §10.8).

3. **University/major change mid-use** (transfer, new declared major, graduation). The mechanism to *change* the field existed (Settings → Account, §9.5); the *experience* of that change did not. **RESOLVED BY FOUNDER DECISION** (summary table item 13; `EULEN_UX_BLUEPRINT.md` §5.10) — with the memory-retention mechanic underneath deliberately left as implementation detail.

4. **Multi-device behavior.** Not mentioned anywhere. Given Rollout Stage 1 is web-only, "multi-device" reduces to multi-session/multi-browser sync, which most SaaS products handle as a backend concern without a distinct UX. **DEFER TECHNICALLY ONLY** — flagged for completeness, but this one genuinely doesn't need to reshape the blueprint; call out if the founders want an explicit "continue on another device" affordance, otherwise safe to leave implicit.

A fifth, minor gap: **password reset / account recovery** is never mentioned. **DEFER TECHNICALLY ONLY** — standard auth-flow territory, no product-shaping decision required.

---

## 4. Features, Capabilities, Tools & Workflows — the full option space

Per the instruction to build the complete inventory rather than just audit the current list. Organized as: (a) in the blueprint today, (b) in competitors but absent from the blueprint, (c) named in the concept doc's tier matrix but still underspecified, (d) plausible audience-specific extensions found in no competitor.

### 4.1 Currently in the blueprint

Chat (grounded, forking, soft-delete, alt-responses) · Library (uploads + saved sources) · Writer (unified doc/spreadsheet/slide + academic writing) · Dashboard (streak, usage, threads, deadlines, recurring-task results, suggested skill) · Settings · Reasoning temperature (Low/Med/High) · Deep research escalation (auto-suggested, confirmed) · Memory panel · Web search (toggleable capability, agentic invocation) · Firecrawl (native, cached) · Agent tasks (recurring monitoring, deadline/exam prep, parallel multi-part research) · Skills (platform/agent-created/user-created) · Streak · Notifications (4 categories) · Institutional/bulk tier (lightly specified, correctly so).

No new findings here beyond what's already covered in §1–3 and §6.

### 4.2 In competitors, absent from the blueprint

For each: what it is, fit assessment, and classification.

**Strong fit — worth serious consideration:**

- **Reference-manager round-tripping** (Zotero/Mendeley/EndNote import, `.bib`/`.ris` export). Shipped by every one of the six competitors researched (Elicit §8, Anara §8, SciSpace §5/§8, Consensus §5/§8, Paperguide §5/§8). Cheap, high-goodwill, and the competitive landscape doc names it directly as low-cost/high-value (item 7 of "Concrete ideas worth carrying forward"). It was absent from the blueprint entirely, including from its own Library/Writer discussion. **RESOLVED BY FOUNDER DECISION** (summary table item 11; `EULEN_UX_BLUEPRINT.md` §4.2, §13.1) — in MVP scope, on every tier.
- **Lecture material as a first-class, named ingestion type** (not "generic audio files"). Already *partially* present — the blueprint's Library section (§4.2) does name "lecture recordings" as an example personal upload, echoing Anara's explicit framing (competitive landscape item 6). This is a case where the blueprint got it right; flagged here only to confirm it, not to raise a new gap.
- **Explicit per-turn retrieval-scope control** (Anara's Library/Web/Auto toggle + @-mention). **RESOLVED BY FOUNDER DECISION** — see summary table item 8.

**Plausible fit — worth the founder's consideration:**

- **Flashcard / quiz generation as a defined artifact type**, not just a named example. Anara reportedly has this (unconfirmed on its live product page, flagged in that report as secondary-source-only); it's exactly the kind of output a study-focused audience wants. Eulen half-committed to this — "Turn this into flashcards" is a named example skill (§7.5) and "practice questions" a named agent-task output (§7.4) — without defining what a flashcard/quiz *artifact* looks like as a thing a student reviews. **RESOLVED BY FOUNDER DECISION** — see summary table item 12.
- **Podcast-style audio summaries.** SciSpace ships this (§5, §9 of that report). A clean fit for an exam-cram, commute-friendly use case specific to this audience; not specified anywhere in the blueprint's output taxonomy. **Resolved 2026-08-21: out of MVP scope**, named explicitly rather than ruled out silently — the other alternate modality, generated diagrams, is in scope as validated code (summary table item 14).
- **Data-extraction tables** (structured, per-paper, cited extraction across multiple sources into user-defined columns — Elicit's Extract Data, Paperguide's Extract Data, SciSpace's LR Matrix). This sits close to the systematic-review territory the blueprint explicitly excludes (§1.4), but a *lighter* version — e.g. comparing three assigned readings side-by-side on a student-defined axis — is plausibly inside scope for coursework rather than professional research. Worth the founders' explicit call on where this line sits, since "not a systematic-review tool" doesn't automatically mean "no structured comparison of any kind."
- **A genuine plagiarism/originality *checker*** (distinct from an AI-detector-*evasion* tool) — flags issues in the student's own draft before submission, consistent with (not contradicting) "it won't write your paper for you." SciSpace and Paperguide both ship something in this shape. Worth naming as a plausible, voice-compatible fit, distinct from the poor-fit items below.
- **Citation graph** (Consensus's visual paper/concept-interconnection map). Plausible for thesis-writing/graduate users, likely a poor fit for the median undergrad user this product is built around. Named so it isn't silently proposed later without this context.

**Poor fit — worth naming explicitly so it isn't silently reconsidered:**

- **AI paraphraser / AI-detector-evasion tooling** (SciSpace). Directly contradicts the "won't write your paper for you" academic-integrity positioning the blueprint itself states in §1.4 and `EULEN_VOICE.md` §7. A clean poor fit, worth stating plainly rather than leaving as an unstated absence.
- **Systematic-review / PRISMA workflows, dual-reviewer screening, risk-of-bias assessment** (Elicit, SciSpace, Paperguide). The blueprint already correctly excludes this at the positioning level (§1.4) — noted here only to confirm the exclusion is well-reasoned and should stay.
- **Journal auto-formatting / manuscript-to-submission-template reformatting** (SciSpace's original core product). Built for publishing researchers, not coursework; poor fit for the primary undergraduate audience, though a plausible (not decided) fit for a thesis-writing graduate-student subset. Named explicitly rather than left ambiguous.
- **GPT-Store / ChatGPT-app-style distribution, MCP server exposing Eulen as a callable tool inside other AI products** (Elicit, Consensus, Paperguide all ship this). Directly in tension with `AIMWARE_CONCEPT.md` §4.11/§6.1's explicit "Connectors and MCP are future scope, not MVP" and with the no-internal-disclosure voice constraint (participating as a tool inside another company's product line is a different disclosure posture than a standalone product). Correctly absent from the blueprint by omission — confirmed compliant, see §5 below — but named here explicitly per the instruction not to let it get silently reconsidered.
- **Shopping/commerce, agentic-browser-with-purchasing, publisher content-licensing bundles** (Perplexity's Buy with Pro, Comet, Comet Plus). No plausible relevance to Eulen's scope; named only for completeness per the instruction to be exhaustive.
- **A literal multi-agent "council" / ensemble-deliberation pattern.** Checked specifically per the task's example list — **not found in any of the six competitors researched.** Perplexity's own report explicitly states no evidence of this pattern exists anywhere in that product. Consensus's four-agent Planning→Search→Reading→Analysis pipeline (§6 of that report) is the closest analog in the whole category, and it's a sequential retrieval pipeline, not a deliberation/voting mechanism. This is a category-wide absence, not a gap unique to Eulen — worth noting that it isn't a market-validated pattern to reach for, and that if it were ever considered, it would be an internal architecture question (invisible to the user per the no-internal-disclosure rule) rather than a UX-blueprint-level decision at all.

### 4.3 Concept-doc tier-matrix items still underspecified after the blueprint's own definitions

- **"Agent tasks" (§7.4).** The blueprint's three-shape definition (recurring monitoring, deadline-prep, parallel multi-part research) is a genuinely good-faith reconciliation of the concept doc's two separately-named tier-matrix rows ("agent multi-tasking" and "scheduled/automated tasks with push results") — **INFERRED, CAN CONFIRM**, reasonably mapped (parallel multi-part research ≈ multi-tasking; the other two ≈ scheduled tasks). What's still missing: any numeric cap on how many concurrent recurring monitors or deadline-preps a student can run. **DEFER TECHNICALLY ONLY** — the same shape of question as the per-tier credit sizing, answerable against the same cost model (`EULEN_UNIT_ECONOMICS.md`) at implementation time rather than needing separate escalation now.
- **"Skills" (§7.5).** See §5 below — the provenance-tier definition is solid, but sharing/moderation are real, unaddressed gaps.

### 4.4 Plausible extensions specific to Eulen's audience, found in no competitor

Built from the job-to-be-done, not from the market — per the instruction to think past what's already out there:

- **Catch-up mode for a missed lecture** — combine lecture-recording transcription (already in scope via Library) with the memory layer's record of what's already been covered in that course, to produce "here's what you missed, in the shape of what we've already covered together." A genuinely audience-specific idea (nothing in the competitive set is built around a student's own attendance/coverage history) and consistent with the core value proposition (§3.1). Not evaluated further here — a founder-consideration item, not a finding with a verdict.
- **Study-group / shared-thread features** — students studying together is a real behavior this audience exhibits that no competitor product is built around. Flagged explicitly as a **plausible fit worth consideration, but a significant scope expansion** (multi-user threads, sharing/permissions, moderation) that deserves the same discipline Track A's four-function ceiling models for this repository — i.e., don't let it in "just to unblock" something without an explicit founder call.
- **Deadline/exam-calendar auto-import** (pulling dates from a university's LMS/calendar rather than manual entry into the deadline-prep agent task). This is architecturally a Connector, which `AIMWARE_CONCEPT.md` §4.11/§6.1 already places firmly in future scope — named here only to confirm it's correctly out of MVP reach, not as a live option.
- **Instructor-emphasis / "likely exam topics" inference.** Deliberately named here as a **poor fit worth flagging rather than silently proposed later** — inferring what's "likely to be on the exam" from course-material emphasis patterns risks exactly the false-confidence problem `EULEN_VOICE.md` §2.3's "never fabricate" line and the competitive research's point 7 (never imply a grounded answer is comprehensive) are both built to prevent. A tempting feature that conflicts with a hard voice constraint.

---

## 5. Skills & user-integrable tools

`EULEN_UX_BLUEPRINT.md` §7.5 defines a **skill** as a reusable, named, internal instruction bundle — never an external tool/service connection. This is the correct category boundary: `AIMWARE_CONCEPT.md` §4.11/§6.1 explicitly places Connectors and MCP integrations in future scope, not MVP, and the blueprint respects that boundary **by correct omission** — no mention of external tool-connection, plugin ecosystems, or third-party service linking appears anywhere in the product surface. **Confirmed compliant.**

The provenance taxonomy (platform-provided / agent-created / user-created, mapped to Idle+/Mach+/Escape) is a clean, well-reasoned refinement of the concept doc's tier-matrix row and is **DECIDED-adjacent** in the sense that it's a faithful, non-scope-expanding elaboration of an authorized `[BEST-JUDGMENT]` line.

Two real gaps, both unaddressed anywhere upstream or in the blueprint:

1. **Moderation / security.** A user-created skill is persistent instruction content that fires automatically on future turns without the student re-stating it. `AIMWARE_CONCEPT.md` §4.15 places prompt-injection and jailbreak defense in explicit MVP security scope. Nothing connects these two facts — the blueprint doesn't note that user-authored skills are a plausible vector worth designing around, and the security section of the concept doc doesn't anticipate skills as a surface at all (skills postdate that section conceptually, since they're a `[BEST-JUDGMENT]` addition the blueprint itself introduced). This was the closest thing in this audit to an actual security gap rather than a UX one. **RESOLVED BY FOUNDER DECISION** (summary table item 6; `EULEN_UX_BLUEPRINT.md` §7.5) — privilege is capped by construction, so no review step is needed for security purposes.

2. **Sharing / distribution.** Is a user-created skill private to its author, or can it be shared, published, or discovered by other students? A real fork with real consequences: a shareable skill library is genuinely differentiated (nothing in the competitive set has an equivalent — user-authored, shareable "recipes" for how the AI should behave), but it introduces a content-distribution surface into a product whose scope has otherwise been kept tight. **RESOLVED BY FOUNDER DECISION** (summary table item 7; `EULEN_UX_BLUEPRINT.md` §7.5) — shareable, with a lightweight content review before public listing.

**Core vs. extensible:**

| | Core (Aimware-built, always available) | Extensible (student- or system-assisted) |
|---|---|---|
| Always present | Baseline grounded retrieval, Firecrawl (native), Chat/Library/Writer/Dashboard surfaces, platform-provided skills | — |
| Semi-extensible | — | Agent-created skills (system proposes, student accepts/edits) |
| Fully extensible | — | User-created skills (Escape), publishable to a shared community library after a lightweight review (#7 above) |
| Not present at any tier | Third-party connectors, MCP tool access | — |

---

## 6. Artifacts & Outputs

The single largest hole this audit found: outputs were produced in five separate places with no taxonomy, no defined formats, and no export policy anywhere. `EULEN_UX_BLUEPRINT.md` §13 is the section that answers it, and the analysis below is what drove that section's shape.

### 6.1 Where outputs come from

Outputs are produced in at least five places: Writer documents (§4.3), Library saves (§4.2), Deep Research results (§6.3), agent-task results (§7.4 — "material, practice questions, or a study plan," recurring-monitoring summaries), and the weekly recap (§11.4). `EULEN_UX_BLUEPRINT.md` §13 is where they are assembled into one taxonomy, given formats, and given export rules.

### 6.2 Taxonomy

`EULEN_UX_BLUEPRINT.md` §13.1 is the authoritative output taxonomy — every output type, the surface that produces it, its format, and its export formats. Three output types this audit surfaced as absent from the blueprint entirely resolved as follows:

- **Bibliography / citation export** — included, BibTeX/RIS, compiled from any conversation or document (§13.1).
- **Flashcards / quizzes** — a real artifact with a dedicated review surface, not chat text (§13.2).
- **Audio summaries and presentation-ready visuals/diagrams** — **resolved 2026-08-21: diagrams in scope as validated code; audio summaries out of MVP scope** (summary table item 14).

### 6.3 The two biggest gaps

1. **Export was entirely undefined**, across every output type, while every competitor researched treats export (DOCX/PDF/CSV/BibTeX/RIS at minimum) as baseline. A backend team reading §§4–12 as instructed by the blueprint's own §0 had no answer to "what does a completed Writer document actually leave the product as." **Resolved** as full parity across every tier (summary table item 3; `EULEN_UX_BLUEPRINT.md` §13.3).

2. **"Spreadsheet/slide working support" had no defined UI paradigm.** A spreadsheet is a grid of cells with formulas; a slide deck is a sequence of visual layouts. Neither is a natural extension of "a rich-text document canvas... not a chat window," and the blueprint originally repeated the concept doc's tier-matrix wording without resolving which was meant. **Resolved** as three genuinely distinct sub-editors sharing one shell, with the document canvas the only one Idle gets (summary table items 1 and 2; `EULEN_UX_BLUEPRINT.md` §4.3).

### 6.4 Attachment-type allowlist — a first-pass candidate list for a university-student audience

Historical input for the allowlist — **the day-one list was set on 2026-08-21** (`EULEN_BACKEND_ARCHITECTURE.md` §7.6, served by `GET /v1/capabilities/attachments`); this is the candidate analysis that informed it, organized by the two tests the concept doc already sets (can the stack reliably extract usable content; does the type pose unmanaged risk):

- **Lecture slides** (PPTX, and PDF exports of slides) — extremely common, high-value, needs real text/diagram extraction, not just OCR of a title slide.
- **Lecture recordings** (audio and video) — already named in the blueprint's Library section; confirms the concept doc's transcription pipeline needs to handle both.
- **Scanned/photographed handwritten notes** — a very plausible real behavior for this audience (photographing a whiteboard, a friend's notes); needs OCR that handles handwriting, not just typeset scans.
- **Problem sets and homework** (PDF, DOCX, sometimes hand-worked and scanned) — mixed typeset/handwritten content is a realistic case, not an edge case.
- **Lab reports** (PDF/DOCX, frequently containing embedded images/diagrams/data tables) — extraction needs to handle mixed prose-plus-figure content.
- **Textbook scans/pages** — directly tied to the book library's own acquisition pipeline (§4.3.1); students photographing/scanning their own textbook pages for a specific question is a highly plausible use case distinct from the book library itself.
- **Spreadsheets/datasets** (XLSX/CSV) for STEM/social-science coursework — explicitly named in the concept's tier matrix as a Writer capability; also relevant as an attachment type for problem sets that arrive as data files.
- **Code files** (.py, .ipynb, and similar) — not mentioned anywhere in the blueprint or concept doc. CS/engineering students are a real subset of "university students" and would plausibly want to attach code for debugging help or explanation. Worth flagging as a candidate the current framing (documents/images/audio/video) doesn't obviously cover, and one that raises its own version of the risk test (executable-adjacent content, even if not itself executable).
- **Past exams** (PDF) — a real, common student artifact; raises the same "likely exam topics" honesty tension named in §4.4 above if Eulen ever tries to infer patterns from them, worth keeping separate from that concern (using a past exam as *practice material the student already has* is unobjectionable; inferring *future* exam content from it is the flagged risk).
- **Citation/reference files** (`.bib`/`.ris`) — tied directly to the reference-manager round-tripping gap named in §4.2 above; if that capability is ever built, these need to be an accepted attachment/import type, not just a chat attachment.
- **Presentation files received from professors** — same category as lecture slides, named separately because the ownership/redistribution question (a professor's copyrighted slide deck, uploaded by a student) is a subtly different risk profile than a student's own notes, and worth the allowlist-builder's separate attention.

None of this enumerates the actual allowlist — it's raw material for the implementation team that now owns building it.

---

## 7. Additional blind spots — found in the final full-document pass

Findings that don't fit neatly under §§1–6 but are structurally important.

### 7.1 The Writer/Idle tier contradiction (the strongest concrete finding in this audit)

The top item in the summary table, restated here because it was the clearest, most mechanically verifiable finding in the whole audit: `AIMWARE_CONCEPT.md` §4.9.2's tier matrix put Idle at "Not included" for document/spreadsheet/slide working support, while `EULEN_UX_BLUEPRINT.md` put Writer in Idle's baseline in two separate places — §7.1's inherited-feature list and §10.2's entitlement matrix. Two documents both claiming authority over the same fact, disagreeing.

Every other row of the blueprint's §10.2 matrix was checked line-by-line against the concept doc's §4.9.2 matrix and matched exactly (usage multiplier, queue priority, attachment caps, web search, deep research, agent tasks, dashboard, scheduled tasks, reasoning range, skills). Writer was the sole exception, and it was a change of value rather than the `[BEST-JUDGMENT]` refinement the blueprint's own §0 licenses.

**Resolved in both documents to a middle position:** Idle gets the document canvas only — with no Eulen drafting into it (founder decision, 2026-12-10, §32.110 of the architecture) — and the spreadsheet and slide sub-editors start at Mach (`AIMWARE_CONCEPT.md` §4.9.2, `EULEN_UX_BLUEPRINT.md` §4.3, §10.2). Summary table item 1.

### 7.2 The blueprint's open-items table was incomplete

The task asked specifically to check this. Two items surfaced in this audit belonged in that table and weren't in it — **annual billing** (summary table item 10) and **export capability** (items 3 and 15). Both have since been decided outright rather than tracked as open, so neither needs a row: annual billing ships at launch (`EULEN_UX_BLUEPRINT.md` §10.1) and export is full parity across every tier (§13.3). The blueprint's open-items table is now its §14, and the one item from this audit that reached it — alternate-modality outputs, summary table item 14 — **was resolved by founder decision on 2026-08-21**: diagrams in scope as validated code, audio summaries out of MVP scope (`EULEN_BACKEND_ARCHITECTURE.md` §16.4.1, §32.70).

### 7.3 A category-wide pattern the blueprint doesn't address: becoming callable infrastructure

`EULEN_COMPETITIVE_LANDSCAPE.md`'s "what the whole category has already converged on" point 4 states plainly that the entire category is racing to become "invisible infrastructure other AI products call into" (MCP servers, ChatGPT apps, API surfaces) rather than staying a destination product. The blueprint doesn't address this at all — which is **correct**, given `AIMWARE_CONCEPT.md` §4.11/§6.1 explicitly places Connectors/MCP in future scope. Noted here only so the founders see that this category-wide convergence was checked against the blueprint and found to be a deliberate, correctly-respected exclusion, not an oversight.

### 7.4 Retrieval-scope legibility (point 6 of the same section)

Named as summary table item 8 (§3 and §4.2 above) and restated here because the competitive-landscape document flags this as one of the category's most transferable patterns. The blueprint's §9.4 gestured at "outcome-level transparency" for what context Eulen draws on without committing to whether that transparency includes a manual override; §6.7 now adds one — an @-mention/attach-scoped picker per turn, on top of unchanged automatic scoping.

### 7.5 Pricing-psychology sourcing caveat is well-handled — confirmed, not a gap

The retention and pricing playbooks are explicitly unverified, single-source Instagram content, and both `CLAUDE.md` (eulen-backend) and the blueprint treat them accordingly — subordinate to decided architecture, never overriding honesty or simplicity. The blueprint's retention section (§11) correctly declines to design a referral mechanic at all, consistent with `CLAUDE.md` §5's explicit skepticism of technique #6, and its weekly recap is built as an artifact worth having rather than a share-gated one. No gap found here; flagged only to confirm this area was checked and holds up.

### 7.6 Institutional buyer register vs. no-social-media-presence — no conflict found

Checked whether `AIMWARE_VOICE.md` §5.8's institutional register and §5.9's "no social presence" constraint create any tension with the blueprint's institutional-onboarding section (§5.9 of the blueprint) — they don't; the blueprint correctly keeps institutional UX light and doesn't invent an outreach/marketing motion that would collide with §5.9's no-presence rule. No finding, confirmed compliant.

---

## Closing note

Fifteen items rose to the level of a genuine fork with real product consequences. One of them — the Writer/Idle contradiction — was not really a "fork" so much as a factual inconsistency between two documents that both claimed authority over the same fact, and it was load-bearing: every other finding in §4 and §6 about Writer's scope inherited uncertainty from not knowing which tier had it. The rest ranged from consequential (export, account deletion, skill moderation) to genuinely optional polish (annual billing, audio summaries).

All fifteen are decided and specified in `EULEN_UX_BLUEPRINT.md`, **including item 14 — alternate-modality outputs (podcast-style audio summaries, generated diagrams/visuals) — resolved by founder decision on 2026-08-21: diagrams in scope as validated code, audio summaries out of MVP scope** (`EULEN_BACKEND_ARCHITECTURE.md` §16.4.1, §32.70). No item from this audit remains open.
