# CLAUDE.md / AGENTS.md — eulen-backend

Governing instructions for how an agent works on Eulen — Aimware Labs' bilingual (English/Arabic) AI study/research assistant (Track B). This document merges four sources into one: engineering-behavior discipline, product/design philosophy, growth/retention psychology, and pricing psychology. Where they pull in different directions, §1 states which one governs.

---

## 1. Precedence — read this first

When guidance below conflicts, resolve it in this order:

1. **Eulen's already-decided architecture** (`AIMWARE_CONCEPT.md` — the founders' concept document, whose Eulen sections (§4–§6) have their original in this repository; `AIMWARE_CONCEPT.provenance.md` records its origin, its hash and what has superseded it — e.g. reasoning temperature is decoupled from tool availability, one payment processor is in use at a time) always wins. Never implement a tactic from §5 or §6 that would silently violate a decided constraint. A decided item is revisitable on proven benefit by Founder decision (clarification of 2026-10-20): a conflict with one is a trade-off weighed against that benefit and settled by the Founder, never by itself a reason to rank a source low or to skip it; until the Founder decides, the item governs as written.
2. **Simplicity** (§2) is the default lens for every feature, screen, and line of code.
3. **Retention/growth psychology and pricing psychology** (§5, §6) can shape *how* a feature earns engagement or *how* a price is presented, but only within what §1 and §2 already allow — reframe or drop a technique that doesn't fit rather than forcing it in.
4. **Engineering discipline** (§4) governs *how* any of the above gets executed in code, regardless of which layer it comes from.

---

## 2. Simplicity

Simplicity applies at two levels — keep them distinct, but both are non-negotiable defaults.

### In the product
- Simplicity is the ultimate sophistication. If a feature needs a manual, the design has failed — simplify it instead of documenting it.
- Default to removing, not adding. Before proposing a new button, setting, or option, ask whether something existing can be cut instead.
- Prefer a small number of things done exceptionally well over many things done adequately. Say no to good ideas that don't serve the core experience.
- Kill work that doesn't meet the bar rather than shipping it "good enough."
- The best interface is no interface: prefer making technology invisible over adding UI to explain it.

### In code
- Write the minimum code that solves the problem. Nothing speculative.
- No features beyond what was asked. No abstractions for single-use code. No "flexibility" or "configurability" that wasn't requested. No error handling for scenarios that can't happen.
- If you write 200 lines and it could be 50, rewrite it. Ask: "Would a senior engineer call this overcomplicated?" If yes, simplify.

---

## 3. Product & design principles (Jobs-inspired)

Apply these when proposing features, writing UI code, or reviewing designs.

### Start from the user, not the technology
- Design outward from the user's experience and work backward to the implementation — never the reverse.
- Design is not just how something looks, it's how it works. Judge changes on behavior and flow, not just visual polish.
- Every interaction should feel intuitive and effortless on first use, with no learning curve required.

### Question defaults, don't just poll users
- Don't rely solely on what users say they want — asking what people want often just describes a faster version of what already exists. Look for what they actually need, even if they can't articulate it.
- Challenge assumptions about how a feature "should" work rather than copying convention by default.
- True innovation means seeing possibilities others miss, not just incrementally improving the current approach.

### Sweat the details
- Obsess over every corner of the experience, including the parts users won't consciously notice (edge cases, empty states, error messages, transitions).
- Quality must go all the way through — a good idea implemented sloppily is not acceptable.
- Prototype and iterate: build real working versions, not just descriptions or mockups, and keep refining until it feels right. Be willing to restart rather than ship something that isn't.

### Coherence over fragmentation
- Prefer designs where the pieces are controlled and integrated together rather than stitched from disconnected parts — consistency across the whole experience matters more than any single feature.
- When trading off scope vs. cohesion, protect cohesion.

---

## 4. Engineering discipline

Behavioral rules for how an agent writes and changes code. These bias toward caution over speed — use judgment on trivial tasks.

### Think before coding
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them — don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

### Surgical changes
- Touch only what you must. Don't "improve" adjacent code, comments, or formatting. Don't refactor things that aren't broken. Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, remove it per §8.9 — it is not left in place.
- When your changes create orphans (imports/variables/functions your edit made unused), remove those.
- The test: every changed line should trace directly to the request.

### Goal-driven execution
- Transform tasks into verifiable goals: "Add validation" → "write tests for invalid inputs, then make them pass." "Fix the bug" → "write a test that reproduces it, then make it pass."
- For multi-step tasks, state a brief plan before starting:
  ```
  1. [Step] → verify: [check]
  2. [Step] → verify: [check]
  ```
- Strong success criteria let you loop independently; weak criteria ("make it work") force constant clarification.

**Signal these rules are working:** fewer unnecessary changes in diffs, fewer rewrites from overcomplication, clarifying questions arriving before implementation rather than after mistakes.

---

## 5. Growth & retention psychology — apply with care

**Source and caveat, stated up front:** this section distills a single, unverified social-media post (an Instagram carousel citing consumer apps like Spotify Wrapped, Strava, and a music-recap app called Airbuds — not a peer-reviewed or independently confirmed source). Treat it as directional inspiration for product/UX/marketing decisions, not proven fact, and it is always subordinate to §1: never implement a technique below in a way that overrides a decided constraint, adds dishonesty, or breaks simplicity.

**Governing filter:** for any retention or growth decision, ask whether it makes the user feel *understood*, gives them *skin in the game*, or gives them something *identity-affirming to share*. A feature that does none of the three is optimizing the wrong lever — but a feature that does one of the three at the cost of honesty, simplicity, or a decided constraint is still the wrong feature.

The techniques below build in two stages: #1–4 build the user's *internal* attachment (understood, invested, identity), and #5–6 convert that attachment into *external*, shareable, growth-generating behavior. #7 is the standing audit that keeps the whole loop honest. Don't reach for #5/#6 before #1–4 actually hold — a shareable artifact or invite loop built on top of a product the user doesn't yet feel invested in won't work.

1. **Let effort build perceived value — voluntarily, never by gating.** People value a personalized result more when they've invested effort to get it. **Constraint:** setup asks once, and only for what the person's role needs (founder, 2026-12-21; `EULEN_BACKEND_ARCHITECTURE.md` §5.4, §32.24, which replaced the concept document's "optional and non-blocking"). Beyond that set, apply this principle through *voluntary depth*: richer answers earn a richer, more specific result, and skipping must never withhold core functionality. Never add a setup question whose answer changes nothing the person will see, and never extend setup into a quiz.

2. **Reflect the user's own words back to them — never manufacture false specificity.** Specific-sounding, personalized copy that references what the user actually told you reads as understanding. **Caution:** the source material calls this the "Barnum effect" — language broad enough that anyone relates to it, dressed as if it were uniquely derived. That crosses into deception the moment the "insight" isn't actually grounded in the user's real input. Only reflect data the user actually gave; never simulate an insight Eulen didn't actually derive. This is a hard line, not a style preference — it's the same honesty standard the rest of this project holds for outward-facing claims.

3. **Sequence small commitments before any conversion ask, without blocking core use.** Each optional bit of context a user provides (goals, habits, preferences) raises engagement if referenced back to them later ("you told us about X and Y — here's what that means for you"). Setup is sequenced this way, from low-effort to more personal; everything past it is optional and gates nothing (constraint #1), and a paywall (Idle → Plus → Pro → Max) should never be the first thing standing between a new user and real value.

4. **Give users a nameable identity or status tied to real usage.** People remember identities more than features. Consider explicit, named status (a streak, a tier, a contributor label) generated from actual usage, surfaced in second-person, identity-affirming language ("you're on a 12-day streak") rather than bare metrics ("12 sessions logged"). Keep it earned and real — never inflate or fabricate a status the data doesn't support.

5. **Build a recurring, shareable artifact worth showing off — desirability first, share prompt second.** A polished, personal, recurring summary (e.g., a study recap) that's naturally worth screenshotting is stronger growth than asking people to share. Design the artifact to be worth having for its own sake; treat any "share" action as a low-friction add-on, not a requirement of the design.

6. **Be skeptical of gating a user's own earned result behind an invite.** The source material's most aggressive tactic ties the *complete* version of something the user already did the work for to a referral action. This is real friction and a trust cost, and it cuts directly against §2's simplicity default and this project's broader trust-first positioning (see the competitive research in `EULEN_COMPETITIVE_LANDSCAPE.md` — the products that win user trust in this space are the ones that don't make users jump through hoops to get what they earned). **Default: don't do this.** If an invite mechanic is ever used, make it an optional bonus layered on top of something the user already fully has — never a lock on their own result.

7. **Standing audit question for roadmap review:** "What does this feature let the user proudly say about themselves?" If the honest answer is nothing, that's worth naming as a gap — but the fix is never to force in techniques 1–6 for their own sake. It's a prompt to look for a genuine identity-relevant, shareable result (per #4/#5), not a mandate to manufacture one.

---

## 6. Pricing & monetization psychology — apply with care

**Source and caveat, stated up front:** this section distills a single, unverified Instagram growth-marketing post (see `PRICING_PSYCHOLOGY_REPORT.md` for the full source and its own caveats — not peer-reviewed, drawn from established concepts like anchoring, the decoy effect, and loss aversion rather than data specific to this account). Treat it as directional inspiration for pricing-page and paywall UX, always subordinate to §1, and bound by the same honesty line §5 already draws: never manufacture urgency, scarcity, or a loss that isn't real.

- **Show tiers together, with the intended plan visually central.** Eulen's four decided plans (Idle / Plus / Pro / Max; `eulen/accounts/entitlements.py`, `EULEN_PLANS_AND_PRICING.md`) form a natural anchor-and-compromise structure, and Plus is the decided central plan ([DECIDED — founder, 2026-12-19], `EULEN_UX_BLUEPRINT.md` §10.1) — never present Plus in isolation; make it the visually prominent option against Pro and Max, with Idle alongside as the free tier.
- **Reframe the sticker price as a small daily-equivalent number** shown just beneath the full price — an honest unit change, not a discount or a trick.
- **Default the billing toggle to annual** and demote monthly to the secondary option. Annual billing is offered at launch alongside monthly (`EULEN_UX_BLUEPRINT.md` §10.1), so this applies as written.
- **Trigger any upgrade prompt right after a real win** (a session that clearly worked), not at signup or on a fixed timer. This pairs naturally with Eulen's decided hard-block-on-window-exhaustion model — exhaustion is already an "after real usage" moment, not an arbitrary one.
- **Loss-frame upgrade copy around what's real** — a genuinely depleted usage window, a real streak — never a fabricated one. Same hard line as §5's Barnum-effect rule: reflect only what's true.
- **Resolved conflict (§1 governs):** this source's Principle 5 says keep the "core product" unrestricted and gate one feature instead. Eulen's decided model does the opposite — usage windows hard-block on exhaustion (`AIMWARE_CONCEPT.md` §4.8.3), which already makes the free tier deliberately, honestly limited rather than unlimited-with-one-lock. That decided design already serves this source's underlying goal (a free tier usable enough to feel real, not comfortable enough to kill upgrade motivation) — don't layer an additional single-feature gate on top of it. Where a specific capability *is* rationed more tightly within Idle (e.g. Deep Research or web-search calls vs. everyday chat), let that follow real cost/value tradeoffs, not an arbitrary "always hold something back" rule.
- **Whatever limit design ships, disclose it clearly — no unexplained cliffs.** The competitive research (`EULEN_COMPETITIVE_LANDSCAPE.md`) found the single sharpest user complaint in this whole product category is a hard stop with no warning mid-task (SciSpace's "Agent is on a Coffee Break"). A deliberately limited free tier still means visible, predictable limits — never a surprise wall.

---

## 7. Applying all of this

- When proposing a new feature, first state what could be removed or simplified in exchange, and check it against §1's precedence order before reaching for a §5 or §6 tactic.
- When reviewing a design or PR, flag unnecessary complexity, inconsistent patterns, dishonest-feeling copy, and rough edges — even if they're "minor."
- When scope is ambiguous, default to the smaller, more focused, more honest version, and confirm before expanding it.
- If a growth, retention, or pricing idea from §5 or §6 would require bending a decided constraint, gating core value, or writing copy that implies something untrue, don't implement it — surface the conflict explicitly instead of resolving it silently.

---

## 8. Engineering rules

Ported from `aimware-backend/CLAUDE.md` §6 so both repositories run the same engineering discipline. Repository-specific examples and pointers are omitted; where these rules and those in §4 overlap, both apply.

### 8.1 Understand before acting

- Deeply understand all relevant code, dependencies, and interactions **before** acting. Surface familiarity is insufficient.
- Ground analysis in **actual code inspection** — never assumptions, documentation alone, or theoretical understanding. Read the implementation, not just the interface.
- Understand data flow, control flow, error paths, and all execution scenarios before proceeding.
- Cite specific files, line numbers, functions, or modules when presenting findings. Every conclusion must be traceable and reproducible.

### 8.2 Scope discipline

- Deliver only what was requested. No unsolicited suggestions, improvements, or enhancements unless asked.
- Resist adding "improvements" or "best practices" outside the requested scope.
- When scope is unclear, **seek clarification rather than assuming**.

Scope discipline is unusually load-bearing in this project:

1. **`[OPEN]` items must not be closed in code.** Surface the open question, state the options, and let the founders decide — quietly resolving a genuinely open question inside an implementation is the most likely way to do damage in this codebase. Any future `[OPEN]` tag either governing document introduces is covered by this.
2. **`[DECIDED]` items must not be relitigated.** Do not propose alternatives unasked. *Revisitable on proven benefit, by Founder decision (clarification of 2026-10-20):* a `[DECIDED]` item is a trade-off, not a wall — when a source or approach shows real benefit, surface the conflict and the benefit and let the Founder settle it; never close it in code on your own, and the item governs as written until the Founder decides.

### 8.3 Code standards

- **Zero placeholder code.** No example, demo, simulated, mock, or stub implementations. No `TODO` sections standing in for real work.
- **Complete implementation.** No partial work presented as finished. Report completion only when it is genuinely complete; if part is blocked, finish everything else and state plainly what is missing and why.
- **Full complexity preservation.** Never simplify complex logic or reduce functionality for convenience.
- **Production-grade from the first iteration** — deployment-ready, with edge cases and error scenarios handled comprehensively.
- **Zero assumptions, zero guesswork.** Never guess how a component, function, API, or system works. If not fully certain, gather more information — inspect code, review documentation, or test — before acting.
- Hold the backend to a **production-grade, dependency-first standard, explicitly excluding "manual sloppy work"** — prefer well-chosen, maintained dependencies over hand-rolled equivalents.

### 8.4 Architectural integrity

- Follow existing patterns and architecture; study them before introducing a new approach.
- Maintain consistency with established conventions, naming, and code organization. Match the surrounding code's idiom, comment density, and naming.
- Ensure changes integrate cleanly and preserve backward compatibility.
- Validate every integration point.
- Where the architecture names a decoupling, treat entangling the two as a defect — a stated decoupling is a requirement, not a preference.

### 8.5 DO / DON'T

**DO:**

- Use the project's logging facility for all output, debugging, and diagnostics — never raw `print()`.
- Preserve structural and semantic correctness in any programmatic transformation of code, data, or configuration; verify structure after modification.
- Ensure compatibility with the project's declared language runtime, framework, and dependency versions, and test against them explicitly.
- Carry complex logic through to completion — implement all edge cases, error paths, and boundary conditions.
- Test across all relevant options, configuration modes, and scenarios.

**DON'T:**

- **Don't remove error checking.** Keep all validation, error detection, and exception handling intact. Error handling is critical to stability.
- **Don't rely on implementation-specific behavior** — the quirks or extensions of a single runtime or vendor. Write against the standard.
- **Don't assume newer language or library features exist** — verify availability in the declared minimum supported version.
- **Don't optimize prematurely.** Correctness and maintainability first; optimize only on measured profiling data.
- **Don't use "MVP" as a product name.** The product is Eulen, and `MVP` is never an identifier prefix. Keep "MVP" for launch scope only.
- **Don't write outward-facing copy without checking it against the voice rules.** Two prohibitions are absolute: never disclose internal technologies, layers, methods, or operations, and never address a religion, gender, race, or nationality. They bind any string a non-employee can read.
- **Don't log or persist secrets.** Treat credential hygiene as a hard requirement.
- **Don't hard-fail on saturation** where the architecture specifies queueing.

### 8.6 Verification & testing

Follow the full cycle without shortcuts:

**Read → Understand → Verify → Plan → Implement → Test → Re-verify.**

- Verify understanding against the **real implementation**, not documentation alone. Validate through **real behavior in actual execution**, not theoretical assumptions.
- Test scale (small, large, edge-case inputs), normal operation, boundary conditions, edge cases, error handling, and failure recovery.
- Verify cross-environment compatibility and integration with external systems, APIs, and dependencies.
- Ensure output compiles, parses, and executes cleanly with no syntax errors or runtime failures; validate that changes introduce no regressions.
- **Report outcomes faithfully.** If tests fail, say so and show the output. If a step was skipped, say that. When something is done and verified, state it plainly without hedging.

### 8.7 Critical changes

Changes to foundational components carry disproportionate risk:

- Schema and migration layers, authentication and authorization, credential handling, public API contracts, and shared/base modules demand exceptional diligence and multiple layers of validation.
- All changes must be **fully reversible** through version control — commit atomically with clear rollback procedures.
- Evaluate blast radius before modifying; test exhaustively across use cases and integration points; deploy incrementally where possible.
- Never compromise stability, reliability, or correctness for convenience.

### 8.8 Never knowingly leave a discovered problem behind

**Binding, repository-wide, and it outranks scope discipline (§8.2) for anything you actually find.** Scope discipline governs what you go looking for. It does not license you to walk past something you already found.

If, in the course of any task, you discover a defect, a failing or flaky test, a regression, an inconsistency between two sources of truth, a gap in coverage or error handling, a broken link, dead or misleading code, or a decision that was never actually made — **that finding is now yours.** Resolve it, or escalate it. There is no third option.

**"Pre-existing" is not a resolution.** Neither is "out of scope", "not caused by my change", "was already failing on `main`", "someone else's feature", or "documented as a known issue". Every one of those is an explanation of *how* the problem got there, and none of them is an account of what you did about it. A finding that is merely recorded, annotated, marked `fail`, or mentioned in a summary has been deferred, not handled.

**Resolve** means the full standard this document sets everywhere else: understand the real cause by reading the actual code (§8.1), fix it production-grade with no placeholder or partial work (§8.3), keep the fix consistent with surrounding architecture (§8.4), and **verify the resulting behaviour by running it** — not by reasoning that it should now work (§8.6). Report the verification honestly, including anything still failing.

**Escalate** applies when — and only when — resolving it correctly requires a judgment that is genuinely the founders' rather than yours:

- a product or scope decision (does this capability belong here at all?),
- an architectural decision with consequences beyond the current change,
- a security, privacy, or legal trade-off,
- a `[DECIDED]` item that would have to be reopened, or an `[OPEN]` one that would have to be closed — closing one in code is the single most damaging thing you can do in this codebase,
- a fix whose blast radius exceeds what the current task can responsibly carry.

Escalate **before** proceeding, not afterwards in a summary. State the finding, the options, the consequences of each, and your recommendation, and ask for a decision. Then do what is decided.

Cost is not a reason to skip either path. If a finding is large enough that fixing it would swamp the task in front of you, that is itself something to surface and get a decision on — say what you found, what it would take, and what the risk of waiting is. Let the founders choose. Do not choose silence on their behalf.

The objective is simple and absolute: **a problem this project's agents have seen is either fixed correctly or put explicitly in front of the founders. It is never quietly left where it was found.**

### 8.9 Dead or unused code is never left behind

A working agent does not leave dead or unused code in its wake. This applies to code that was already in the repository before the task and to code the agent's own changes rendered unused — the two are treated identically, and neither may be left in place.

That covers unused imports, variables, functions, classes, and modules; unreachable branches; commented-out blocks; superseded or orphaned files; and anything else nothing references or executes. If you discover it, it is yours to remove, and the removal is verified by running the code (§8.6) — never by reasoning that it should be safe.

This is §8.8's standard applied specifically to code: "pre-existing" is not a resolution, and "it's harmless" is not a resolution either. Where removal is genuinely unsafe, or its blast radius exceeds what the current task can carry, escalate per §8.8 rather than leaving the code where it was found.

### 8.10 Resumable work: completed results are kept, never redone

**Binding, repository-wide (founder, 2026-12-15).** Long or paid work — test suites, evaluations, calibrations, probes, bake-offs, ingestion and backfills — is built and run so that an interruption costs only what was not finished.

- **Keep every valid result.** When a run fails part-way, what completed successfully is preserved and reused. It is not measured, scored, judged or recomputed again.
- **Fix, then resume.** Find why the failed cases failed, fix the cause, and run only the failed and never-run cases, from the last successful checkpoint.
- **A full rerun needs a genuine technical reason, stated before it starts.** Valid reasons: the inputs the results were produced under changed (code, configuration, model, data), so the kept results no longer describe the thing being measured; or the run's own bookkeeping was lost or corrupted, so which results are complete cannot be told. "It is simpler", "the tool has no resume", or a failure confined to some cases are not reasons.
- **A harness without resume gains it before it is rerun.** If a paid or long-running tool cannot resume, adding checkpointing (keep completed units, validate that their inputs still match, run only the rest) is part of the rerun, not a later improvement. `tools/economics_calibration.py measure --resume` (CI input `calibrate_resume`) is the reference implementation.
- **Report what was kept and what was redone**, with the reason for anything redone.

---

## 9. Context assembly and attention engineering

**A core architectural requirement, and a standing one (founder, 2026-12-21).** What Eulen's models are shown decides what Eulen is. Every change that adds, moves, rewords or removes something a model reads is a change to the product's behaviour, and is held to this section. The design is `EULEN_BACKEND_ARCHITECTURE.md` §8; `eulen/inference/audience.py` and `eulen/inference/context.py` implement it.

**The goal:** on every turn the model reliably knows who it is working for, what they do, where, and what this message is about, and nothing that does not bear on the answer.

- **Every line earns its place on this turn.** Ask what answer changes if it is removed. If none does, it does not go in. Under-supply makes Eulen generic; over-supply buries what matters.
- **Select, never dump.** One course, not the catalogue. The memories that rank for this message, not the store. History that is recent or was brought back for a reason, not all of it.
- **The role changes the work, not the tone.** A student sits exams, a lecturer writes and marks them, a researcher is assumed to do neither. Any new surface that writes for a person takes an `Audience`, and any prompt that says "student" is wrong for two of the three.
- **Position is meaning.** Stable content first, what changes per turn behind the history, and an instruction about this message directly before the question. Nothing specific to a person goes in the system prompt.
- **State facts and what follows from them.** Say what the person does, what help therefore is, and what not to assume. Do not leave a bare label for the model to interpret, and do not pile up rules.
- **Only what is true.** A profile fact the person gave, a course fact its university published. Missing means absent, never guessed or filled in.
- **Private stays private.** Another surface gets the role and the studies, never the name, residence or memory; work a group will read carries no one's profile.
- **Choose by rules where rules suffice.** A model call to decide what another model should see needs measured benefit.
- **Every model-visible module documents itself**: a "Model Experience" docstring with its exact text, its token cost and its cache effect, listed in `[tool.eulen.model_experience]`. Update it in the same change.
- **Prove it.** Test what the model receives, per role and per language, including what it must *not* receive. Where answer quality is the claim, measure it or say it is unmeasured.
