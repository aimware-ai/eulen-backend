# Eulen UX Blueprint — Audit

**Resolution status: all 15 items below have been decided by the founder and folded
into `EULEN_UX_BLUEPRINT.md` (see its §4, §7.5–§7.7, §9.9, §10.8, §12.7, and §13).
This document is kept as the historical record of the audit — read the blueprint
for the current, authoritative state, not the "REQUIRES FOUNDER DECISION" framing
below, which reflects the moment this audit was written, not the present.**

**Purpose.** A skeptical, evidence-based self-audit of `EULEN_UX_BLUEPRINT.md`, classifying every substantive claim in it against what's genuinely settled, what's a reasonable but unconfirmed inference, what's a real fork the blueprint quietly picked a side of, what needs research rather than a founder vote, and what can safely wait for the implementation phase. This document decides nothing. It exists so the founder can see, in one place, everywhere the blueprint might be dressing up a guess as a decision.

**Method.** Full read of `EULEN_UX_BLUEPRINT.md`, `EULEN_VOICE.md`, the eulen-backend `CLAUDE.md`, `APP_RETENTION_PSYCHOLOGY_PLAYBOOK.md`, `PRICING_PSYCHOLOGY_REPORT.md`, `AIMWARE_CONCEPT.md` (with full attention to its `[DECIDED]`/`[BEST-JUDGMENT]`/`[OPEN]` tags), `AIMWARE_VOICE.md`, `EULEN_COMPETITIVE_LANDSCAPE.md`, and all six underlying competitor reports (Perplexity, Elicit, Anara, SciSpace, Consensus, Paperguide). Every finding below is tagged with exactly one label:

- **DECIDED** — genuinely fixed by the founders, traceable to a `[DECIDED]` tag in `AIMWARE_CONCEPT.md` or to a founder choice the blueprint explicitly attributes to the session (unified Writer, full-workspace IA, auto-suggested-confirmed deep research, etc.).
- **INFERRED, CAN CONFIRM** — a reasonable, uncontroversial extrapolation the blueprint states with more confidence than it's earned. Likely fine as written; flagged so it gets an explicit nod rather than riding on unexamined momentum.
- **REQUIRES FOUNDER DECISION** — a genuine fork with defensible options on more than one side and real product consequences, picked silently.
- **REQUIRES EXTERNAL RESEARCH** — the right answer depends on facts not yet gathered, not on founder preference.
- **DEFER TECHNICALLY ONLY** — a real open question that doesn't need to reshape this blueprint; any reasonable backend can satisfy it later without a UX rewrite.

---

## Summary — every REQUIRES FOUNDER DECISION item, in one place

| # | Question | Real options |
|---|---|---|
| 1 | **Does Idle (free) get Writer at all?** `EULEN_UX_BLUEPRINT.md` §7.1 and §10.2 put Writer in Idle's baseline ("at base throughput" / "Base"). `AIMWARE_CONCEPT.md` §4.9.2's own tier matrix says "Document / spreadsheet / slide working support: **Not included**" on Idle. The two documents directly contradict each other. | (a) Blueprint is right — update the concept doc's matrix; (b) Concept doc is right — Idle gets chat/Library only, Writer starts at Mach; (c) some middle state (Idle gets prose documents but not spreadsheets/slides). |
| 2 | **What does "spreadsheet/slide working support" mean inside a "rich-text document canvas"?** A rich-text canvas is not a spreadsheet grid or a slide editor — they're different UI paradigms entirely. | (a) Writer is three sub-editors sharing one shell; (b) "spreadsheet/slide support" means something narrower (e.g. embedded tables, exportable outlines) than a native grid/deck editor; (c) genuinely three separate surfaces, contradicting the "unified" founder decision. |
| 3 | **What can a student export, and to what formats?** No export capability is specified anywhere for Writer documents, Library items, Deep Research results, or agent-task outputs — a category every competitor researched treats as table stakes (DOCX/PDF/CSV/BibTeX/RIS). | (a) No export at MVP; (b) full export parity with competitors from day one; (c) export gated by tier. |
| 4 | **Is there a self-service account deletion / data export path, and is deletion soft or a real purge?** Not addressed anywhere. Message deletion is soft and retained indefinitely (`AIMWARE_CONCEPT.md` §4.7.3, §4.17) — does account deletion inherit that same indefinite-retention default, or does a user get an actual purge? | (a) No self-service deletion at MVP, support-ticket only; (b) soft account deletion mirroring message deletion; (c) genuine purge on request. |
| 5 | **What happens to a user's stuff on downgrade or payment failure?** Scheduled/recurring agent tasks, in-flight deep research, agent-created and user-created skills, and Dashboard state all disappear or become inaccessible if a user drops from Escape/Mach to Idle — not addressed anywhere. | (a) Immediate hard loss of access (data retained, not visible); (b) grace period before cancellation; (c) tasks/skills paused, resumable on re-upgrade. |
| 6 | **Should skills be reviewable/moderated, given they're persistent, user-authored instruction content?** `AIMWARE_CONCEPT.md` §4.15 names prompt-injection/jailbreak defense as explicit MVP security scope. A user-created skill is functionally close to a small, persistent system-prompt fragment the student writes once and it fires automatically forever after. Nothing in the blueprint or concept doc connects Skills to this security requirement. | (a) No review — skills are sandboxed at the inference layer like any other user input; (b) lightweight automated screening; (c) skills can't touch anything more privileged than a normal user turn, by construction. |
| 7 | **Can skills be shared between students, or are they strictly private to their author?** Not addressed anywhere upstream or in the blueprint. | (a) Strictly private; (b) shareable/publishable community library (raises moderation questions on top of #6); (c) shareable only within an institutional/bulk tier. |
| 8 | **Should a student be able to explicitly scope a question** ("using only this file," "just my Bio 301 notes"), the way Anara's Library/Web/Auto toggle + @-mention pattern works — or does Eulen always auto-scope invisibly, with no manual override? | (a) Fully invisible/automatic scoping, no manual control (current implicit default); (b) an explicit per-turn scope control; (c) scope visible but not editable (see the retrieval-scope indicator already proposed in §9.4). |
| 9 | **What does the "queued" state (`AIMWARE_UX_BLUEPRINT.md` §12.3) actually show — an ETA/position, or just an honest "you're queued"?** A real product-trust decision: false-precision ETAs erode trust when wrong, but a bare "queued" with no signal is close to the SciSpace "Coffee Break" pattern the blueprint elsewhere holds up as a negative example. | (a) No estimate, just an honest queued state; (b) a coarse estimate ("usually under a minute"); (c) a live position/countdown. |
| 10 | **Should Eulen ever offer annual billing?** Not decided in `AIMWARE_CONCEPT.md`, not addressed in the blueprint, and not even listed in the blueprint's own §13 open-items table — a real gap in that table itself. | (a) Monthly-only, permanently; (b) annual added later as a discount option; (c) annual at launch. |
| 11 | **Should Eulen ship reference-manager round-tripping** (Zotero/Mendeley/EndNote import, `.bib`/`.ris` export)? Every one of the six competitors researched ships this; it's cheap, high-goodwill, and the audience (Jordanian/Levantine university students and academics) plausibly already uses this tooling. Currently absent from the blueprint entirely. | (a) In MVP scope; (b) explicitly deferred, named as a real future item rather than silently dropped; (c) out of scope permanently (poor fit — worth stating why, if so). |
| 12 | **Does a flashcard/quiz output get a dedicated review UI, or does it just render as chat text?** Flashcards are named as an example Skill (§7.5) and practice questions as an agent-task output (§7.4), but no artifact format, review surface, or (e.g. spaced-repetition) interaction pattern is defined anywhere for either. | (a) Plain chat text, no dedicated surface; (b) a lightweight dedicated flashcard/quiz viewer inside Library or Writer; (c) explicitly out of scope, named as such. |
| 13 | **When a student's university or major changes mid-use** (transfer, new major declaration, graduation), does Eulen do anything explicit, or is it a silent Settings field edit with retrieval scope simply following the new value? What happens to memory entries anchored to the old context? | (a) Silent field edit, no special handling; (b) Eulen acknowledges the change conversationally; (c) old memory/context is flagged or archived rather than blended silently with the new. |
| 14 | **Should audio-summary or other alternate-modality outputs (podcast-style summaries, generated diagrams/visuals) be in scope?** A direct competitor (SciSpace) ships audio summaries; it's a clean fit for exam-cram/commute use cases specific to this audience, and nothing in the blueprint rules it in or out. | (a) Out of scope for MVP, named explicitly; (b) a real future-scope candidate, tracked; (c) in scope now. |
| 15 | **Does the entitlement matrix (§10.2) intend export-capability differences by tier**, the way most competitors gate export formats (e.g. CSV/BibTeX behind a paid tier)? Currently the matrix has no export row at all — tied to #3 but a distinct tier-design question once export exists at all. | (a) Export parity across all tiers; (b) tier-gated export formats; (c) not decided until #3 is resolved. |

---

## 1. Overview & Positioning

### 1.1 "What Eulen is," one paragraph (§1.1)

**DECIDED**, in substance. The core claims — bilingual English/Arabic, university-coursework-scoped corpus rather than open web, memory across sessions, doing "the unglamorous parts of academic work" — all trace directly to `AIMWARE_CONCEPT.md` §4.1–4.4 and the founder's stated product framing. The specific sentence-level phrasing is the blueprint's own composition, but nothing in it asserts anything beyond what's already fixed upstream.

### 1.2 Vision (§1.2)

**INFERRED, CAN CONFIRM.** The claim that every researched competitor "was built for researchers first and adapted, awkwardly, for students" is a synthesis of the competitive research (Paperguide's audience drift, SciSpace's persona sprawl, Anara's elite-institution social proof — all independently documented in the six reports), not a founder statement. It's an accurate reading of the source material and a defensible rhetorical frame for positioning Eulen, but it is the blueprint constructing a narrative from research, not relaying a founder decision. Worth a quick founder nod since it's the load-bearing frame for the whole positioning section, but it isn't itself a fork — nobody researching this space would draw a materially different conclusion from the same six reports.

### 1.3 Positioning table (§1.3)

Row by row:

- **"Who it's built for"** — DECIDED (Jordanian/Levantine students is the stated audience per `AIMWARE_CONCEPT.md` §0/§4.6).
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

**Correctly and deliberately light**, appropriate given `AIMWARE_CONCEPT.md` §4.9.3 leaves the mechanics genuinely `[OPEN]`. No finding here beyond noting the blueprint handles this open item well — it doesn't invent mechanics it isn't authorized to invent.

---

## 3. UX & User Journey

This is the area with the most quiet assumptions, as the task anticipated. Findings below follow the blueprint's own structure (§5 journeys, §6 interaction patterns), then name journeys/states missing entirely.

### 3.1 Onboarding shape — "contextual nudge, not a wizard" (§5.3)

**INFERRED, CAN CONFIRM — but genuinely not a cited founder decision, worth naming precisely because the blueprint's own framing implies more authority than it has.** The blueprint's introduction explicitly lists examples of things that *were* founder decisions in-session (full-workspace IA, auto-suggested-confirmed deep research). Onboarding-as-inline-nudge is not among them. Its actual grounding is: (a) `AIMWARE_CONCEPT.md` §4.6.2's "all fields optional, non-blocking" `[DECIDED]` constraint, plus (b) the eulen-backend `CLAUDE.md` §2/§3's "best interface is no interface" design philosophy. Both are real and DECIDED in their own right, but "therefore the shape must be a single inline nudge inside empty Chat, not a skippable multi-screen sequence" is an inference the blueprint draws, not a decision it was handed. The inference is sound — a blocking wizard would violate the optional/non-blocking constraint outright — but a *skippable, multi-field, dismissible* wizard-style flow (still fully optional, still non-blocking) would equally satisfy the same upstream constraint and is exactly the model several competitors use for lighter-weight preference capture. The specific choice of *where* the nudge lives (inline in Chat vs. a separate one-time skippable screen) is a UX decision the blueprint made, not one it was given. Low-risk to leave as written; worth a quick confirm rather than treating as closed.

The specific mechanic details layered on top — the nudge resurfaces "later, once," triggered by "a course-specific question with no university/major on file" — are `[BEST-JUDGMENT]`-grade product decisions with no meaningful downside either way; not worth escalating to a founder-decision item on their own.

### 3.2 Empty states (§9.8)

**Mixed.** Empty Chat's copy ("What are we working on?") is **DECIDED** — it's the literal worked example in `EULEN_VOICE.md` §7. The other three (Library, Dashboard, memory panel) are **INFERRED, CAN CONFIRM** — constructed by extension of the same "situational and warm" principle (`EULEN_VOICE.md` §4.3, `AIMWARE_VOICE.md` §5.6), not independently sourced, but low-risk and consistent with the pattern that is genuinely decided.

### 3.3 The "queued" state (§12.3)

**REQUIRES FOUNDER DECISION** — see summary table item 9. The blueprint correctly identifies that a genuine queued state is *needed* (a direct, sound inference from `AIMWARE_CONCEPT.md` §4.14's queueing-under-saturation requirement) but stops short of specifying what it actually shows. This matters because the blueprint elsewhere (§10.3) treats SciSpace's undisclosed mid-task cliff as the cardinal sin to avoid, and the same honesty standard applies here: a queued state with no information is close to that same failure mode in miniature, while a queued state with a fabricated-feeling ETA risks the "never fabricate" line running through `EULEN_VOICE.md` §2.3. This is a real fork, not a detail.

### 3.4 Branch-indicator UI for message editing (§6.1)

**INFERRED, CAN CONFIRM.** The underlying behavior (editing forks, "2/3 with arrows" affordance) is DECIDED at the behavioral level (`AIMWARE_CONCEPT.md` §4.7.2) and the specific UI affordance is explicitly modeled on a well-established, low-risk precedent (Claude/ChatGPT). Nothing here rises to a real fork.

### 3.5 Missing lifecycle states — named explicitly

The task asked whether the journeys cover every lifecycle state a real product needs. They don't. Four gaps, in order of consequence:

1. **Account deletion and data export.** Nowhere in `EULEN_UX_BLUEPRINT.md` §5, §9, or §13 is there any mention of a user-initiated account deletion or data-export flow. `AIMWARE_CONCEPT.md` §4.17 sets indefinite retention and no targeted compliance framework as the current posture, and message deletion is explicitly soft (retained for abuse/audit). It is entirely plausible account deletion should inherit that same soft-delete-and-retain model — but the blueprint never says so, and never states whether a self-service deletion *button* exists at all versus requiring a support request. **REQUIRES FOUNDER DECISION** (summary table item 4).

2. **Entitlement loss on downgrade or payment failure.** The blueprint designs what each tier includes (§10.2) but never designs what happens to a student's *existing* stuff when they lose a tier — a scheduled recurring-monitoring task mid-cycle, a deadline-prep plan not yet complete, an agent-created or user-created skill, Dashboard state. This is not a hypothetical edge case; overage/downgrade is a first-class part of the pricing model the blueprint itself designs around (§10.4, §10.5). **REQUIRES FOUNDER DECISION** (summary table item 5).

3. **University/major change mid-use** (transfer, new declared major, graduation). The mechanism to *change* the field exists (Settings → Account, §9.5) but the *experience* of that change — silent versus acknowledged, and what happens to memory entries anchored to the old university/major — is undesigned. **REQUIRES FOUNDER DECISION** (summary table item 13).

4. **Multi-device behavior.** Not mentioned anywhere. Given Rollout Stage 1 is web-only, "multi-device" reduces to multi-session/multi-browser sync, which most SaaS products handle as a backend concern without a distinct UX. **DEFER TECHNICALLY ONLY** — flagged for completeness, but this one genuinely doesn't need to reshape the blueprint; call out if the founders want an explicit "continue on another device" affordance, otherwise safe to leave implicit.

A fifth, minor gap: **password reset / account recovery** is never mentioned. **DEFER TECHNICALLY ONLY** — standard auth-flow territory, no product-shaping decision required.

---

## 4. Features, Capabilities, Tools & Workflows — the full option space

Per the instruction to build the complete inventory rather than just audit the current list. Organized as: (a) in the blueprint today, (b) in competitors but absent from the blueprint, (c) named in the concept doc's tier matrix but still underspecified, (d) plausible audience-specific extensions found in no competitor.

### 4.1 Currently in the blueprint

Chat (grounded, forking, soft-delete, alt-responses) · Library (uploads + saved sources) · Writer (unified doc/spreadsheet/slide + academic writing) · Dashboard (streak, usage, threads, deadlines, recurring-task results, suggested skill) · Settings · Reasoning temperature (Low/Med/High) · Deep research escalation (auto-suggested, confirmed) · Memory panel · Web search (toggleable capability, agentic invocation) · Elicit (native, conditional) · Firecrawl (native, cached) · Agent tasks (recurring monitoring, deadline/exam prep, parallel multi-part research) · Skills (platform/agent-created/user-created) · Streak · Notifications (4 categories) · Institutional/bulk tier (lightly specified, correctly so).

No new findings here beyond what's already covered in §1–3 and §6.

### 4.2 In competitors, absent from the blueprint

For each: what it is, fit assessment, and classification.

**Strong fit — worth serious consideration:**

- **Reference-manager round-tripping** (Zotero/Mendeley/EndNote import, `.bib`/`.ris` export). Shipped by every one of the six competitors researched (Elicit §8, Anara §8, SciSpace §5/§8, Consensus §5/§8, Paperguide §5/§8). Cheap, high-goodwill, and the competitive landscape doc names it directly as low-cost/high-value (item 7 of "Concrete ideas worth carrying forward"). Currently absent from the blueprint entirely, including from its own Library/Writer/Artifacts discussion. **REQUIRES FOUNDER DECISION** (summary table item 11).
- **Lecture material as a first-class, named ingestion type** (not "generic audio files"). Already *partially* present — the blueprint's Library section (§4.2) does name "lecture recordings" as an example personal upload, echoing Anara's explicit framing (competitive landscape item 6). This is a case where the blueprint got it right; flagged here only to confirm it, not to raise a new gap.
- **Explicit per-turn retrieval-scope control** (Anara's Library/Web/Auto toggle + @-mention). See summary table item 8.

**Plausible fit — worth the founder's consideration:**

- **Flashcard / quiz generation as a defined artifact type**, not just a named example. Anara reportedly has this (unconfirmed on its live product page, flagged in that report as secondary-source-only); it's exactly the kind of output a study-focused audience wants. Eulen already half-commits to this — "Turn this into flashcards" is a named example skill (§7.5) and "practice questions" is a named agent-task output (§7.4) — without ever defining what a flashcard/quiz *artifact* actually looks like as a thing a student reviews. See summary table item 12.
- **Podcast-style audio summaries.** SciSpace ships this (§5, §9 of that report). A clean fit for an exam-cram, commute-friendly use case specific to this audience; not present in any form in the blueprint. See summary table item 14.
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

- **"Agent tasks" (§7.4).** The blueprint's three-shape definition (recurring monitoring, deadline-prep, parallel multi-part research) is a genuinely good-faith reconciliation of the concept doc's two separately-named tier-matrix rows ("agent multi-tasking" and "scheduled/automated tasks with push results") — **INFERRED, CAN CONFIRM**, reasonably mapped (parallel multi-part research ≈ multi-tasking; the other two ≈ scheduled tasks). What's still missing: any numeric cap on how many concurrent recurring monitors or deadline-preps a student can run. This is the same shape of gap as the already-`[OPEN]` numeric usage-limit question (Open Risk #4) — **DEFER TECHNICALLY ONLY**, reasonably bundled with that existing open item rather than needing separate escalation now.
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

1. **Moderation / security.** A user-created skill is persistent instruction content that fires automatically on future turns without the student re-stating it. `AIMWARE_CONCEPT.md` §4.15 places prompt-injection and jailbreak defense in explicit MVP security scope. Nothing connects these two facts — the blueprint doesn't note that user-authored skills are a plausible vector worth designing around, and the security section of the concept doc doesn't anticipate skills as a surface at all (skills postdate that section conceptually, since they're a `[BEST-JUDGMENT]` addition the blueprint itself introduced). This is worth flagging clearly: it's the closest thing in this audit to an actual security gap, not just a UX one. **REQUIRES FOUNDER DECISION** (summary table item 6).

2. **Sharing / distribution.** Is a user-created skill private to its author, or can it be shared, published, or discovered by other students? Not addressed anywhere. This is a real fork with real consequences: a shareable skill library is a genuinely differentiated feature (nothing in the competitive set has an equivalent — user-authored, shareable "recipes" for how the AI should behave), but it multiplies the moderation question above and introduces a lightweight content-distribution surface into a product whose scope has otherwise been kept tight. **REQUIRES FOUNDER DECISION** (summary table item 7).

**Core vs. extensible, laid out as an option space** (not decided here):

| | Core (Aimware-built, always available) | Extensible (student- or system-assisted) |
|---|---|---|
| Always present | Baseline grounded retrieval, Elicit/Firecrawl (native), Chat/Library/Writer/Dashboard surfaces, platform-provided skills | — |
| Semi-extensible | — | Agent-created skills (system proposes, student accepts/edits) |
| Fully extensible | — | User-created skills (Escape) |
| Not present at any tier | Third-party connectors, MCP tool access | Skill sharing/marketplace (open question, #7 above) |

---

## 6. Artifacts & Outputs

There is no dedicated Artifacts & Outputs section in `EULEN_UX_BLUEPRINT.md` — a confirmed gap per the task framing, and the single largest hole this audit found once assembled into one place.

### 6.1 What's implied but never assembled

Outputs are implied in at least five places, none of them cross-referenced or unified: Writer documents (§4.3), Library saves (§4.2), Deep Research results (§6.3), agent-task results (§7.4 — "material, practice questions, or a study plan," recurring-monitoring summaries), and the proposed-not-decided Weekly Recap (§11.4, correctly flagged as undecided — good practice worth confirming rather than a new finding).

### 6.2 Taxonomy — what Eulen can plausibly produce, by format

| Output type | Currently named in blueprint? | Format/UI defined? | Export defined? |
|---|---|---|---|
| Grounded chat answer with inline citation | Yes (§6.2) | Yes, in detail | N/A |
| Prose document (Writer) | Yes (§4.3) | Partially — canvas described, but see the spreadsheet/slide gap below | **No** |
| Spreadsheet (Writer) | Named only (inherited from concept tier-matrix wording) | **No** — see summary item 2 | **No** |
| Slide deck (Writer) | Named only | **No** — see summary item 2 | **No** |
| Saved source / passage (Library) | Yes (§4.2) | Yes | **No** |
| Personal upload (Library) | Yes (§4.2) | Yes | N/A (input, not output) |
| Deep research report | Yes (§6.3) | Partially — triggering UX defined, output format not | **No** |
| Study plan / practice questions (agent task) | Yes (§7.4) | **No** — format undefined | **No** |
| Flashcards | Named only, as a skill example (§7.5) | **No** | **No** |
| Recurring-monitoring digest | Yes (§7.4, §9.6) | Partially — delivery channel (Dashboard + notification) defined, content format not | **No** |
| Weekly recap | Proposed, not decided (§11.4) | No (correctly, since it's undecided) | No |
| Bibliography / citation export | Not present | — | — |
| Audio summary | Not present | — | — |
| Presentation-ready visual/diagram | Not present | — | — |

### 6.3 The two biggest gaps

1. **Export is entirely undefined**, across every output type. Every competitor researched treats export (DOCX/PDF/CSV/BibTeX/RIS at minimum) as baseline. This is summary table item 3, and arguably the single most concrete, actionable gap in this whole audit — a backend team reading §§4–12 as instructed by the blueprint's own §0 would have no answer to "what does a completed Writer document actually leave the product as."

2. **"Spreadsheet/slide working support" has no defined UI paradigm.** See summary table item 2. Worth restating here in the artifacts context: a spreadsheet is a grid of cells with formulas; a slide deck is a sequence of visual layouts. Neither is a natural extension of "a rich-text document canvas... not a chat window." Either Writer is quietly three different editors wearing one name, or "spreadsheet/slide support" means something much lighter than what the words suggest (e.g., inserting a table into a document, or exporting an outline that renders as slides elsewhere). The blueprint currently just repeats the concept doc's tier-matrix wording without resolving which.

### 6.4 Attachment-type allowlist — a first-pass candidate list for a university-student audience

Per the task's request for useful input to whoever eventually builds the real allowlist (`AIMWARE_CONCEPT.md` §4.7.6, Open Risk #10) — not a resolution, but concrete candidates specific to this audience, organized by the two tests the concept doc already sets (can the stack reliably extract usable content; does the type pose unmanaged risk):

- **Lecture slides** (PPTX, and PDF exports of slides) — extremely common, high-value, needs real text/diagram extraction, not just OCR of a title slide.
- **Lecture recordings** (audio and video) — already named in the blueprint's Library section; confirms the concept doc's transcription pipeline needs to handle both.
- **Scanned/photographed handwritten notes** — a very plausible real behavior for this audience (photographing a whiteboard, a friend's notes); needs OCR that handles handwriting, not just typeset scans.
- **Problem sets and homework** (PDF, DOCX, sometimes hand-worked and scanned) — mixed typeset/handwritten content is a realistic case, not an edge case.
- **Lab reports** (PDF/DOCX, frequently containing embedded images/diagrams/data tables) — extraction needs to handle mixed prose-plus-figure content.
- **Textbook scans/pages** — directly tied to the training corpus's own acquisition pipeline (§4.3.1); students photographing/scanning their own textbook pages for a specific question is a highly plausible use case distinct from the training corpus itself.
- **Spreadsheets/datasets** (XLSX/CSV) for STEM/social-science coursework — explicitly named in the concept's tier matrix as a Writer capability; also relevant as an attachment type for problem sets that arrive as data files.
- **Code files** (.py, .ipynb, and similar) — not mentioned anywhere in the blueprint or concept doc. CS/engineering students are a real subset of "university students" and would plausibly want to attach code for debugging help or explanation. Worth flagging as a candidate the current framing (documents/images/audio/video) doesn't obviously cover, and one that raises its own version of the risk test (executable-adjacent content, even if not itself executable).
- **Past exams** (PDF) — a real, common student artifact; raises the same "likely exam topics" honesty tension named in §4.4 above if Eulen ever tries to infer patterns from them, worth keeping separate from that concern (using a past exam as *practice material the student already has* is unobjectionable; inferring *future* exam content from it is the flagged risk).
- **Citation/reference files** (`.bib`/`.ris`) — tied directly to the reference-manager round-tripping gap named in §4.2 above; if that capability is ever built, these need to be an accepted attachment/import type, not just a chat attachment.
- **Presentation files received from professors** — same category as lecture slides, named separately because the ownership/redistribution question (a professor's copyrighted slide deck, uploaded by a student) is a subtly different risk profile than a student's own notes, and worth the allowlist-builder's separate attention.

None of this resolves Open Risk #10 — it's raw material for whoever does.

---

## 7. Additional blind spots — found in the final full-document pass

Findings that don't fit neatly under §§1–6 but are structurally important.

### 7.1 The Writer/Idle tier contradiction (the strongest concrete finding in this audit)

Already the top item in the summary table, restated here with full citation because it's the clearest, most mechanically verifiable finding in this whole audit. `AIMWARE_CONCEPT.md` §4.9.2's tier matrix states, verbatim:

> `| Document / spreadsheet / slide working support | Not included | Included | Included, with higher throughput |`

Idle = **Not included.** `EULEN_UX_BLUEPRINT.md` directly contradicts this twice:

- §7.1 (baseline features every tier inherits): "...Library (personal uploads + saved sources), **Writer (unified, at base throughput)**, reasoning Low/Medium..."
- §10.2 (entitlement matrix): "`| Writer — documents/sheets/slides | Base | Full | Full, higher throughput |`" — Idle = **Base**, not "Not included."

Every other row of the blueprint's §10.2 matrix was checked line-by-line against the concept doc's §4.9.2 matrix and matches exactly (usage multiplier, queue priority, attachment caps, web search, deep research, agent tasks, dashboard, scheduled tasks, reasoning range, skills — all consistent). Writer is the sole exception. This isn't a `[BEST-JUDGMENT]` refinement of an underspecified line — it's a reversal of an explicit value in a matrix the blueprint's own §0 calls "a hard constraint here, never relitigated" for `[DECIDED]` items and something merely "refined into something concrete" for `[BEST-JUDGMENT]` items (this row is `[BEST-JUDGMENT]`, so refinement is licensed — but "Not included" reversed to "Base" is a change of value, not a refinement of one). Flagged in the summary table as item 1.

### 7.2 The blueprint's own §13 open-items table is incomplete

The task asked specifically to check this. Two items surfaced in this audit that belong in that table and currently aren't there:

- **Annual billing** (summary table item 10) — genuinely undecided upstream, not addressed in the blueprint's design, and absent from §13.
- **Export capability** (summary table items 3 and 15) — arguably the most consequential of the newly-surfaced gaps, and also absent from §13.

### 7.3 A category-wide pattern the blueprint doesn't address: becoming callable infrastructure

`EULEN_COMPETITIVE_LANDSCAPE.md`'s "what the whole category has already converged on" point 4 states plainly that the entire category is racing to become "invisible infrastructure other AI products call into" (MCP servers, ChatGPT apps, API surfaces) rather than staying a destination product. The blueprint doesn't address this at all — which is **correct**, given `AIMWARE_CONCEPT.md` §4.11/§6.1 explicitly places Connectors/MCP in future scope. Noted here only so the founders see that this category-wide convergence was checked against the blueprint and found to be a deliberate, correctly-respected exclusion, not an oversight.

### 7.4 Retrieval-scope legibility (point 6 of the same section) is a real, unresolved gap

Already named as summary table item 8 (§3 and §4.2 above) — restated here because the competitive-landscape document itself flags this as one of the category's most transferable patterns, and the blueprint's own §9.4 gestures at "outcome-level transparency" for what context Eulen is drawing on without ever committing to whether that transparency includes a manual override.

### 7.5 Pricing-psychology sourcing caveat is well-handled — confirmed, not a gap

The retention and pricing playbooks are explicitly unverified, single-source Instagram content, and both `CLAUDE.md` (eulen-backend) and the blueprint treat them accordingly — subordinate to decided architecture, never overriding honesty or simplicity. The blueprint's retention section (§11) correctly labels the weekly-recap artifact as proposed-not-decided and correctly declines to design a referral mechanic at all, consistent with `CLAUDE.md` §5's explicit skepticism of technique #6. No gap found here; flagged only to confirm this area was checked and holds up.

### 7.6 Institutional buyer register vs. no-social-media-presence — no conflict found

Checked whether `AIMWARE_VOICE.md` §5.8's institutional register and §5.9's "no social presence" constraint create any tension with the blueprint's institutional-onboarding section (§5.9 of the blueprint) — they don't; the blueprint correctly keeps institutional UX light and doesn't invent an outreach/marketing motion that would collide with §5.9's no-presence rule. No finding, confirmed compliant.

---

## Closing note

Fifteen items rise to the level of a genuine, unresolved fork with real product consequences. One of them — the Writer/Idle contradiction — is not really a "fork" so much as a factual inconsistency between two documents that both claim authority over the same fact, and should probably be the first thing resolved, since every other finding in §4 and §6 about Writer's scope inherits uncertainty from not knowing which tier actually has it. The rest range from consequential (export, account deletion, skill moderation) to genuinely optional polish (annual billing, audio summaries) — the summary table orders them roughly by how much they'd reshape downstream backend/frontend work if answered differently, not by urgency, which is the founders' call to make.
