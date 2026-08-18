# CLAUDE.md

Governing instructions for how an agent works on Eulen — Aimware Labs' bilingual (English/Arabic) AI study/research assistant (Track B). This document merges four sources into one: engineering-behavior discipline, product/design philosophy, growth/retention psychology, and pricing psychology. Where they pull in different directions, §1 states which one governs.

---

## 1. Precedence — read this first

When guidance below conflicts, resolve it in this order:

1. **Eulen's already-decided architecture** (`AIMWARE_CONCEPT.md` — e.g. onboarding fields are optional and non-blocking, reasoning temperature is decoupled from tool availability, Stripe is the sole processor) always wins. Never implement a tactic from §5 or §6 that would silently violate a decided constraint.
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
- If you notice unrelated dead code, mention it — don't delete it.
- When your changes create orphans (imports/variables/functions your edit made unused), remove those. Don't remove pre-existing dead code unless asked.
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

1. **Let effort build perceived value — voluntarily, never by gating.** People value a personalized result more when they've invested effort to get it. **Constraint:** Eulen's onboarding fields are optional and non-blocking by decision — nudge, never block (`AIMWARE_CONCEPT.md` §4.5). So apply this principle through *voluntary depth*: richer answers earn a richer, more specific result, but skipping must never withhold core functionality. Never build a mandatory multi-step quiz that gates first use.

2. **Reflect the user's own words back to them — never manufacture false specificity.** Specific-sounding, personalized copy that references what the user actually told you reads as understanding. **Caution:** the source material calls this the "Barnum effect" — language broad enough that anyone relates to it, dressed as if it were uniquely derived. That crosses into deception the moment the "insight" isn't actually grounded in the user's real input. Only reflect data the user actually gave; never simulate an insight Eulen didn't actually derive. This is a hard line, not a style preference — it's the same honesty standard the rest of this project holds for outward-facing claims.

3. **Sequence small commitments before any conversion ask, without blocking core use.** Each optional bit of context a user provides (goals, habits, preferences) raises engagement if referenced back to them later ("you told us about X and Y — here's what that means for you"). Apply this to the *optional* onboarding and profile-building flow, sequenced from low-effort to more personal — but per constraint #1, none of it gates access, and a paywall (Idle → Mach → Escape) should never be the first thing standing between a new user and real value.

4. **Give users a nameable identity or status tied to real usage.** People remember identities more than features. Consider explicit, named status (a streak, a tier, a contributor label) generated from actual usage, surfaced in second-person, identity-affirming language ("you're on a 12-day streak") rather than bare metrics ("12 sessions logged"). Keep it earned and real — never inflate or fabricate a status the data doesn't support.

5. **Build a recurring, shareable artifact worth showing off — desirability first, share prompt second.** A polished, personal, recurring summary (e.g., a study recap) that's naturally worth screenshotting is stronger growth than asking people to share. Design the artifact to be worth having for its own sake; treat any "share" action as a low-friction add-on, not a requirement of the design.

6. **Be skeptical of gating a user's own earned result behind an invite.** The source material's most aggressive tactic ties the *complete* version of something the user already did the work for to a referral action. This is real friction and a trust cost, and it cuts directly against §2's simplicity default and this project's broader trust-first positioning (see the competitive research in `EULEN_COMPETITIVE_LANDSCAPE.md` — the products that win user trust in this space are the ones that don't make users jump through hoops to get what they earned). **Default: don't do this.** If an invite mechanic is ever used, make it an optional bonus layered on top of something the user already fully has — never a lock on their own result.

7. **Standing audit question for roadmap review:** "What does this feature let the user proudly say about themselves?" If the honest answer is nothing, that's worth naming as a gap — but the fix is never to force in techniques 1–6 for their own sake. It's a prompt to look for a genuine identity-relevant, shareable result (per #4/#5), not a mandate to manufacture one.

---

## 6. Pricing & monetization psychology — apply with care

**Source and caveat, stated up front:** this section distills a single, unverified Instagram growth-marketing post (see `PRICING_PSYCHOLOGY_REPORT.md` for the full source and its own caveats — not peer-reviewed, drawn from established concepts like anchoring, the decoy effect, and loss aversion rather than data specific to this account). Treat it as directional inspiration for pricing-page and paywall UX, always subordinate to §1, and bound by the same honesty line §5 already draws: never manufacture urgency, scarcity, or a loss that isn't real.

- **Show tiers together, with the intended plan visually central.** Eulen's three decided tiers (Idle / Mach / Escape) already form a natural anchor-and-compromise structure — never present Mach in isolation; make it the visually prominent middle option against Idle and Escape.
- **Reframe the sticker price as a small daily-equivalent number** shown just beneath the full price — an honest unit change, not a discount or a trick.
- **If and when annual billing is ever built, default the toggle to annual** and demote monthly to the secondary option. This isn't decided anywhere in `AIMWARE_CONCEPT.md` — only apply it if annual billing actually exists as a real option.
- **Trigger any upgrade prompt right after a real win** (a session that clearly worked), not at signup or on a fixed timer. This pairs naturally with Eulen's decided hard-block-on-window-exhaustion model — exhaustion is already an "after real usage" moment, not an arbitrary one.
- **Loss-frame upgrade copy around what's real** — a genuinely depleted usage window, a real streak — never a fabricated one. Same hard line as §5's Barnum-effect rule: reflect only what's true.
- **Resolved conflict (§1 governs):** this source's Principle 5 says keep the "core product" unrestricted and gate one feature instead. Eulen's decided model does the opposite — usage windows hard-block on exhaustion (`AIMWARE_CONCEPT.md` §4.6), which already makes the free tier deliberately, honestly limited rather than unlimited-with-one-lock. That decided design already serves this source's underlying goal (a free tier usable enough to feel real, not comfortable enough to kill upgrade motivation) — don't layer an additional single-feature gate on top of it. Where a specific capability *is* rationed more tightly within Idle (e.g. Elicit or web-search calls vs. everyday chat), let that follow real cost/value tradeoffs, not an arbitrary "always hold something back" rule.
- **Whatever limit design ships, disclose it clearly — no unexplained cliffs.** The competitive research (`EULEN_COMPETITIVE_LANDSCAPE.md`) found the single sharpest user complaint in this whole product category is a hard stop with no warning mid-task (SciSpace's "Agent is on a Coffee Break"). A deliberately limited free tier still means visible, predictable limits — never a surprise wall.

---

## 7. Applying all of this

- When proposing a new feature, first state what could be removed or simplified in exchange, and check it against §1's precedence order before reaching for a §5 or §6 tactic.
- When reviewing a design or PR, flag unnecessary complexity, inconsistent patterns, dishonest-feeling copy, and rough edges — even if they're "minor."
- When scope is ambiguous, default to the smaller, more focused, more honest version, and confirm before expanding it.
- If a growth, retention, or pricing idea from §5 or §6 would require bending a decided constraint, gating core value, or writing copy that implies something untrue, don't implement it — surface the conflict explicitly instead of resolving it silently.
