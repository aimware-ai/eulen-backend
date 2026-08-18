# Eulen — Product & UX Blueprint

**Status:** Working blueprint, decided in-session with the founder. Point A (first
contact) through Point Z (long-term retention), detailed enough to found a phased
backend implementation plan on.
**Authority:** `AIMWARE_CONCEPT.md` §4 is the architecture this blueprint builds on
top of — every `[DECIDED]` item there is a hard constraint here, never relitigated.
Every `[BEST-JUDGMENT]` item there is refined into something concrete here. Every
`[OPEN]` item there stays open here too (see §13) — this document does not close a
backend-architecture question by writing UX around it, it designs the UX so that
whichever answer that question eventually gets, the UX still holds.
**Voice:** every piece of UI copy quoted below is written against `EULEN_VOICE.md`,
which is the source of truth for *how* Eulen talks. This document is the source of
truth for *what* Eulen does.

---

## 0. How to use this document

This is a map, not a spec for any one screen. It is organized so a backend team can
read §§4–12 and know what capabilities and state the API/data model must support,
and so a frontend/design team can read the same sections and know what the product
actually is before a single pixel gets placed. Where a decision is genuinely open
upstream (in the concept doc), this document says so explicitly rather than quietly
picking an answer — see §13.

---

## 1. Core Idea, Vision, Identity & Positioning

### 1.1 What Eulen is, in one paragraph

Eulen is an AI study and research assistant, built by Aimware Labs, for university
students and academics — launching bilingual in English and Arabic, with a training
corpus and retrieval layer scoped around real university coursework rather than the
open web. It answers grounded in what the student is actually studying, remembers
who they are across sessions, and does the unglamorous parts of academic work —
finding a source, explaining a passage, drafting a section, prepping for an exam —
so studying is less about wrestling with information and more about understanding
it.

### 1.2 Vision

Every competitor researched in `EULEN_COMPETITIVE_LANDSCAPE.md` was built for
*researchers* first and adapted, awkwardly, for students — Paperguide's visible
drift toward pharma/HEOR buyers, SciSpace's persona sprawl across undergrads and
enterprise R&D teams, Anara's elite-institution social proof, are all the same
symptom. Eulen is built the other way around: for a specific student, in a specific
place, with a specific set of courses — and it is allowed to be genuinely good at
that without also being a systematic-review tool for pharmaceutical companies.

The vision is not "the most powerful research AI." It's the one that actually knows
what class you're in.

### 1.3 Positioning against the category

| Axis | The category | Eulen |
|---|---|---|
| Who it's built for | Researchers, with students as a secondary/awkward-fit audience | Students, specifically — university coursework is the primary case, not an edge case |
| Trust mechanism | Citation grounding as a bolted-on feature | Citation grounding as a personality trait — Eulen *shows its work* because that's who it is, not because a feature checklist required it |
| Reasoning control | None found anywhere in the category (`EULEN_COMPETITIVE_LANDSCAPE.md` §"What the whole category has already converged on," point 3) | A real, user-facing Low/Medium/High dial, decoupled from every other capability |
| Language | Output translation layered on an English-first UI (every competitor researched) | Bilingual by design, full RTL at MVP, dialect-mirroring in Arabic — not a translation pass |
| Relationship | A tool you open for a task and close | A character with memory, a visible sense of your history, and a streak that reflects real use |
| Pricing shape | Credit systems with undisclosed cliffs (SciSpace's "Coffee Break") or audience-incoherent tiers (Paperguide) | Three flat, disclosed tiers; limits shown before they're hit; hard-block is honest, never a surprise |

### 1.4 What Eulen explicitly is not

- Not a general-purpose chatbot — the baseline retrieval grounding is always on
  (`AIMWARE_CONCEPT.md` §4.4.2); Eulen doesn't answer coursework questions the way a
  ungrounded model would.
- Not a systematic-review or professional-research tool — no PRISMA workflows, no
  regulatory-grade evidence synthesis, no enterprise procurement pitch. That's the
  audience Anara, Elicit, and Paperguide chase; Eulen doesn't.
- Not a plagiarism-writing shortcut — the Writer surface (§4.4) drafts *with* the
  student, and `EULEN_VOICE.md` §7 already commits Eulen to saying plainly "it won't
  write your paper for you" where relevant.
- Not a companion/entertainment product — the personality (`EULEN_VOICE.md` §1) is
  real, but every feature still points back at coursework getting done.

---

## 2. Target Users

### 2.1 Primary user: the university student

Jordanian and Levantine university students, per `AIMWARE_CONCEPT.md` §0's framing
of the training corpus and dialect design. Onboarding fields (`AIMWARE_CONCEPT.md`
§4.6.2) imply the concrete profile the product is built around: a student with a
declared university, a declared major, studying in some mix of English and Arabic
source material, at a specific point in a specific degree.

**Needs, motivations, problems, desired outcomes** (jobs-to-be-done framing):

| The moment | What they need | What they're afraid of | What "done well" looks like |
|---|---|---|---|
| Staring at 400 pages before an exam | A way in — not a summary of everything, a way to *start* | Wasting the little time they have on the wrong thing | Eulen gets them moving in under a minute |
| A confusing paragraph in a required text | A plain explanation grounded in what the course actually covers | Getting an answer that's technically right but not what the professor meant | The explanation uses the course's own framing, not a generic one |
| A paper or assignment due soon | Help getting words on the page without it being someone else's work | Looking like they didn't do it themselves | Eulen drafts *with* them, visibly, never hands over a finished product silently |
| A question they'd never ask in a lecture hall | A place with zero social cost to ask | Looking stupid, being judged, being wrong in public | Eulen answers exactly what was asked, no judgment, no lecture |
| Managing five courses at once | Something that remembers context so they don't re-explain themselves every time | Having to re-onboard the tool every session | The memory panel (§9.4) actually holds what matters |

### 2.2 Secondary user: the educator

Role = teacher affects tone/framing only, no access difference at MVP
(`AIMWARE_CONCEPT.md` §4.6.3). A teacher's needs are structurally the same
interaction shape as a student's — asking Eulen things, using Library/Writer — with
answers framed for someone who already has domain command rather than someone
learning it. No separate surfaces, no admin visibility, no class-management tooling
at MVP (that's explicitly future scope, `AIMWARE_CONCEPT.md` §6.1).

### 2.3 Tertiary user: the institutional buyer

Institutional/bulk licensing is in MVP scope, mechanics unspecified
(`AIMWARE_CONCEPT.md` §4.9.3, Open Risk #9). This user is a university administrator
deciding whether to buy seats for a student body, not a student. Their needs are
different in kind, not degree: clear terms, no procurement dialect
(`AIMWARE_VOICE.md` §5.8's register — carried forward unchanged, since it was never
about the lab-vs-Eulen voice split), and confidence the product actually works for
their students before committing budget. Given the mechanics are genuinely open,
§10.6 treats this lightly rather than over-specifying.

---

## 3. Value Proposition

### 3.1 The core promise, one line

**Eulen already knows what you're studying, so you don't have to explain it every
time.**

Everything else — the grounding, the memory, the tone — is in service of that one
sentence. It's the single thing no general-purpose AI product can say, because none
of them are built around a student's actual university and major from the start.

### 3.2 What Idle (free) users are paying for — with attention, not money

Per `AIMWARE_CONCEPT.md` §4.4.2, baseline grounded retrieval is universal across
every tier, including free — it's core to the product being an academically-grounded
assistant at all, not a premium add-on. Idle gets:

- Full conversational access with baseline grounding always on.
- Reasoning temperature at Low/Medium (`AIMWARE_CONCEPT.md` §4.9.2 tier matrix).
- The memory panel, visible and editable.
- Web search, capped.
- Platform-provided skills (§7.5).
- A usage window that's real but honestly disclosed (§10.3) — generous enough to
  build a real habit, per `AIMWARE_CONCEPT.md` §4.8.1's own calibration principle,
  not a crippled trial.

### 3.3 What Mach ($10) adds

Elevated usage multiplier, priority queue, higher attachment/web-search caps,
limited deep-research escalation, document/spreadsheet/slide working support in the
Writer surface, agent-created skills, Low/Medium/High reasoning, a basic Dashboard.
The step from Idle to Mach is "the same Eulen, with more room" — not new
capabilities gated for their own sake.

### 3.4 What Escape ($30) adds

Highest usage multiplier and priority, full deep-research access, agent
multi-tasking and scheduled tasks (§7.4), user-created skills, the full Dashboard,
prioritized compute. The step from Mach to Escape is "Eulen doing work in the
background, not just answering when asked" — the agentic layer is what's actually
being paid for at this tier.

---

## 4. Information Architecture & Core Surfaces

Per the founder's decision, Eulen ships as a full workspace: **Chat**, **Library**,
and **Writer** are three coequal top-level surfaces from day one, plus a
**Dashboard** (named directly in the concept doc's tier matrix as a differentiated
feature) and **Settings**.

```
┌──────────┬──────────────────────────────────┐
│  Eulen   │                                  │
│          │                                  │
│  Chat    │                                  │
│  Library │        [ active surface ]        │
│  Writer  │                                  │
│  Dashboard│                                 │
│          │                                  │
│ ── Threads ──                               │
│  ● Thermo HW 3                              │
│  ○ Cell Bio midterm                         │
│  ○ Untitled                                 │
│  + New chat                                 │
│          │                                  │
│  [avatar] Settings                          │
└──────────┴──────────────────────────────────┘
```

### 4.1 Chat

The default landing surface and the one most students spend the most time in.
Conversation-centric, per `AIMWARE_CONCEPT.md` §4.7: message editing forks the
conversation (Claude/ChatGPT pattern), deletion is soft, resend regenerates or
forks depending on position, alternative responses use automatic sampling variation
with no manual setting required. See §6 for the interaction patterns in detail.

### 4.2 Library

**Scope, per the founder's explicit decision: personal uploads and saved/cited
sources — not a browsable version of Eulen's built-in knowledge base.** The
university/major-scoped retrieval corpus stays invisible infrastructure, queried
during chat but never exposed as a thing to browse (consistent with `EULEN_VOICE.md`
§2.1's no-internal-disclosure carry-forward — surfacing "here is the corpus I draw
from" would edge toward disclosing retrieval mechanics).

What's actually in Library:
- **Personal uploads** — lecture recordings, the student's own notes, scanned pages,
  anything they attach that isn't just a single-conversation attachment (see §4.7.6
  of the concept doc for the underlying attachment policy).
- **Saved sources** — a source or passage the student explicitly pins out of a chat
  answer for later ("save this"), the same pattern Elicit and Consensus both use for
  moving a citation out of an ephemeral answer into something durable.

Library is organized simply: a flat, searchable, taggable collection — folders are a
reasonable `[BEST-JUDGMENT]` addition if volume warrants it post-launch, but the MVP
default is search-first, not a folder tree, in line with "the best interface is no
interface" (`CLAUDE.md` §3).

### 4.3 Writer

**Scope, per the founder's decision: unified — one surface that handles both general
coursework documents and citation-grounded academic writing**, switching register
based on what the student is actually working on rather than being two separate
tools. Concretely:

- A rich-text document canvas, not a chat window — this is where the
  "document/spreadsheet/slide working support" tier-matrix line
  (`AIMWARE_CONCEPT.md` §4.9.2) lives.
- Eulen drafts *with* the student inline — suggestions, autocomplete, and edits
  appear in the document, attributable and reversible, never a silent full
  replacement.
- When a claim in the document needs support, Eulen can pull a cited source in from
  the baseline knowledge layer or Library — the same grounding mechanism as Chat,
  surfaced as an inline citation rather than a chat citation card.
- Handles the range the concept doc names — documents, spreadsheets, slides — plus
  academic-writing-specific needs (structured sections, citation formatting) when
  that's what the student is actually doing, without being two separately-branded
  tools.

### 4.4 Dashboard

Named directly in `AIMWARE_CONCEPT.md` §4.9.2 ("personalized dashboard with task
widgets" — not included on Idle, basic on Mach, full on Escape) but left undefined
there. Concrete widget set, `[BEST-JUDGMENT]`, informed by the features decided
elsewhere in this document:

| Widget | Idle | Mach | Escape |
|---|---|---|---|
| Streak (§9.7) | — | ✓ | ✓ |
| Usage window remaining (§10.3) | — | ✓ | ✓ |
| Recent threads / continue where you left off | — | ✓ | ✓ |
| Upcoming deadlines (from deadline-prep agent tasks, §7.4) | — | — | ✓ |
| Recurring-monitoring task results (§7.4) | — | — | ✓ |
| Suggested skill (§7.5, agent-created) | — | ✓ | ✓ |

The Dashboard is deliberately absent on Idle — not as a punishment, but because
until agent tasks and a real usage history exist, there's nothing genuine to put on
it, and an empty dashboard would violate the "never fabricate" line running through
`EULEN_VOICE.md` §2.3.

### 4.5 Settings

See §9.5 for the full taxonomy. Reachable from the account area at the bottom of the
primary nav, standard placement.

### 4.6 Navigation model

Web-only at MVP (`AIMWARE_CONCEPT.md` §4.12, Stage 1). Persistent left-hand rail
(Chat/Library/Writer/Dashboard + thread list), consistent with the mockup in §4
above — familiar to anyone who's used any chat-based AI product, extended with the
workspace surfaces rather than replacing the pattern outright. RTL mirrors the
entire layout, not just the text direction (§12.6).

---

## 5. End-to-End User Journeys & Lifecycle States

### 5.1 First contact

Happens entirely outside Eulen, on `aimware.ai`'s Products section
(`AIMWARE_CONCEPT.md` §3.2) — that surface is Track A, governed by
`AIMWARE_VOICE.md`, not this document. Eulen itself is not reachable from a logged-
out marketing context beyond that showcase (`AIMWARE_CONCEPT.md` §2.2 — Track A is
not a gateway into Eulen).

### 5.2 Signup

Email/password or OAuth (`AIMWARE_CONCEPT.md` §4.6.1). Institutional email pattern-
matching runs silently in the background — purely informational, never surfaced as a
gate or a badge the student has to notice. CAPTCHA and email verification
(`AIMWARE_CONCEPT.md` §4.15) happen at this step; kept as unobtrusive as the
abuse-prevention requirement allows.

### 5.3 Onboarding

**Contextual, not a wizard.** Given every field is optional and non-blocking
(`AIMWARE_CONCEPT.md` §4.6.2) and the product's own design principle is "the best
interface is no interface" (`CLAUDE.md` §3), Eulen does not put the student through a
multi-screen setup flow before they can start. It drops them straight into an empty
Chat with a single inline nudge:

> "Tell me what you're studying and I'll get sharper about it."
> `[ Add it ]   [ Skip for now ]`

`[ Add it ]` expands a lightweight inline form (university, major, role, name,
residence — in that rough order of retrieval-value, per `AIMWARE_CONCEPT.md` §4.6.4)
without leaving the chat. `[ Skip for now ]` dismisses it entirely and the student
can just start typing. The nudge can resurface later, once, if the student asks a
course-specific question with no university/major on file — a single well-timed
second chance, never a recurring nag.

### 5.4 First session

Empty state in Chat is situational, not generic (`EULEN_VOICE.md` §7's worked
example: "What are we working on?"). First message gets a grounded answer if the
retrieval layer has anything relevant, or an honest "I couldn't find this in your
course material — want me to check the web?" if it doesn't (§6.2). The first
grounded answer with a visible, inspectable source *is* the product's core value
proposition proving itself in the first sixty seconds — this moment matters more
than any onboarding screen could.

### 5.5 Returning use

Memory panel and thread list both carry state forward — a returning student sees
their threads where they left them, and Eulen's answers already reflect what it
knows (§9.4). This is the moment the "you don't have to explain it every time"
promise (§3.1) either pays off or doesn't.

### 5.6 Hitting a usage limit

Hard block on window exhaustion (`AIMWARE_CONCEPT.md` §4.8.3), disclosed honestly
before it happens, not discovered as a surprise wall (§10.3, §10.4). This is the
single highest-leverage upgrade moment, per `CLAUDE.md` §6 — it happens right after
real use, never as a cold ask.

### 5.7 Long-term retention state

By week two or three of real use, a returning student's experience is shaped by
three accumulating things: the memory panel actually knowing them, a streak
reflecting real study activity (§9.7), and — for Mach/Escape — agent tasks quietly
doing recurring work in the background that shows up on the Dashboard. This is where
Eulen stops feeling like a tool that's opened and closed and starts feeling like
something with continuity.

### 5.8 Dormancy and return

No re-engagement mechanic beyond what's already honest: if a streak breaks, Eulen
doesn't guilt the student about it (`EULEN_VOICE.md` §2.3's "never fabricate" line
extends to never manufacturing loss-aversion pressure over a broken streak — state it
plainly if asked, don't push a notification about it). A returning-after-a-gap
student just picks back up; memory and Library are still there.

### 5.9 Institutional onboarding

Kept intentionally light here since the mechanics are genuinely open
(`AIMWARE_CONCEPT.md` §4.9.3, Open Risk #9). What's clear enough to state: an
institutional buyer's journey is administrator-first (seat provisioning, not a
student-style signup) and its copy register is `AIMWARE_VOICE.md` §5.8, unchanged —
warmth without wit, no procurement dialect. Seat-management UI, invoicing flow, and
provisioning mechanics are explicitly deferred to the backend design phase, not
designed here.

---

## 6. Core Interaction Patterns

### 6.1 Message composer & conversation mechanics

Directly from `AIMWARE_CONCEPT.md` §4.7, made concrete:

- **Editing a past message forks the conversation.** The UI needs a visible branch
  indicator (e.g., "2 / 3" with arrows) on any message that has siblings, the same
  affordance Claude and ChatGPT both use — familiar, not a novel pattern to teach.
- **Deletion is soft** — hidden from the thread, with no UI needed to expose the
  retained backend copy (that's audit/abuse infrastructure, not a user-facing
  feature).
- **Resend** regenerates in place on the latest message, forks on any earlier one —
  same branch-indicator affordance as editing.
- **Alternative responses** need no manual setting — a visible "regenerate" action
  on any Eulen message is sufficient; sampling variation happens automatically
  underneath.

### 6.2 Citation & grounding UX

The single most load-bearing pattern in the whole product, and the one the
competitive research converged on hardest (`EULEN_COMPETITIVE_LANDSCAPE.md`,
point 1). Every grounded claim gets an inline, inspectable source — not a bare
citation number, a genuinely checkable reference, closest in spirit to Elicit's
verbatim-quote anchoring and Consensus's layered reveal:

1. Eulen states the answer.
2. A visible, unobtrusive source marker sits next to the grounded portion.
3. Expanding it shows exactly where the claim came from — the passage, not just a
   title — so the student can verify without leaving the conversation.

When nothing grounds an answer (no relevant material in the retrieval layer),
Eulen says so plainly and offers the next real option (checking the web, if that
capability is enabled) rather than answering ungrounded and looking equally
confident either way — directly responsive to the Elicit/Consensus finding that
vendor benchmarks consistently overstate real-world recall
(`EULEN_COMPETITIVE_LANDSCAPE.md`, point 7).

### 6.3 Deep research: auto-suggested, user-confirmed

Per the founder's decision. The routing layer (`AIMWARE_CONCEPT.md` §4.4.2) already
classifies every turn for whether baseline grounding is needed — deep research
escalation extends that same classification with a second threshold: "this needs
more than the baseline pass." When crossed, Eulen doesn't silently spend the
heavier, tier-gated quota, and doesn't force the student to have known to press a
separate button. It surfaces the choice:

> "This looks like it needs more than a quick answer — a few minutes of deeper
> research across more sources. Want me to go ahead?"
> `[ Go deeper ]   [ Just answer now ]`

This sidesteps the two failure modes the competitive research documented on both
sides: Perplexity's proliferation of separately-named modes that even professional
reviewers confused (fully manual), and a fully silent escalation that would spend a
Mach/Escape student's limited quota without their awareness (fully automatic). The
tier gate applies at the confirmation step — an Idle user simply never sees the
prompt, since baseline grounding is all Idle includes.

### 6.4 Attachments

Governed by `AIMWARE_CONCEPT.md` §4.7.6's capability-and-risk test — the UX
consequence is that the composer's attach control should never present a type the
backend can't actually process or has flagged as unsafe; there's no user-facing
"try uploading it anyway" failure mode to design around, because the accepted-type
list is enforced before the fact. Size caps (25MB documents/images, ~200MB
audio/video per the concept doc's best-judgment figures) are disclosed in the
composer, not discovered on rejection.

### 6.5 Reasoning temperature

A visible Low/Medium/High control, persisted as a per-user default
(`AIMWARE_CONCEPT.md` §4.2.4), placed near the composer rather than buried in
settings-only — it's a per-conversation-relevant choice, not a rare account
preference. Copy is strictly experience-only (`EULEN_VOICE.md` §2.7): something
like "How much should I think about this?" with Low/Medium/High as the options,
never implying the setting touches tool availability. Range is tier-gated
(`AIMWARE_CONCEPT.md` §4.9.2: Idle gets Low/Medium, Mach/Escape get the full range)
— on Idle, High is visible but shown as a Mach/Escape unlock, not hidden entirely,
consistent with the "disclose limits, don't hide them" principle running through
`CLAUDE.md` §6.

### 6.6 Memory panel

Per the founder's decision — visible and editable, reachable from Settings and
referenced inline where relevant (§4.3, §9.4). Each entry is stated plainly, in
first person, editable and deletable individually, never as an opaque blob. This is
also the primary vehicle for the "attentiveness, not jokes" warmth `EULEN_VOICE.md`
§1 commits to — memory is where Eulen's personality actually gets to show it's
paying attention.

---

## 7. Features, Capabilities, Tools & Workflows

### 7.1 Baseline (Idle — every tier inherits this)

Conversational chat with always-on grounded retrieval (`AIMWARE_CONCEPT.md`
§4.4.2), memory panel, Library (personal uploads + saved sources), Writer (unified,
at base throughput), reasoning Low/Medium, capped web search, platform-provided
skills, standard queue.

### 7.2 Mach adds

Elevated usage multiplier and priority queue, higher attachment/web-search caps,
*limited* deep-research escalation access, full document/spreadsheet/slide Writer
throughput, agent-created skills, Low/Medium/High reasoning, basic Dashboard.

### 7.3 Escape adds

Highest usage multiplier and priority, *full* deep-research access, agent
multi-tasking and scheduled tasks (§7.4), user-created skills, full Dashboard,
prioritized compute.

### 7.4 Agent tasks — concrete specification

Per the founder's decision, all three candidate shapes are in scope, as genuinely
distinct capabilities under one "agent tasks" umbrella (Escape-tier, per
`AIMWARE_CONCEPT.md` §4.9.2's "agent multi-tasking" and "scheduled/automated tasks"
rows):

1. **Recurring monitoring.** The student sets up a standing instruction — "summarize
   what's new in my Cell Bio course material each week," "watch for anything new on
   this topic and tell me" — that runs on a schedule and pushes a result when
   there's something worth surfacing (never a "nothing new" notification; silence is
   the default, a result is the exception). Results land on the Dashboard and as a
   notification (§9.6).
2. **Deadline/exam-driven prep.** The student sets a date — an exam, a due date —
   and Eulen proactively assembles material, practice questions, or a study plan
   building toward it, without needing to be re-prompted each session. Shows up as
   an "upcoming deadline" Dashboard widget with visible progress, not a silent
   background process.
3. **Parallel multi-part research.** Inside a single session, the student can hand
   off several independent research or drafting jobs at once (e.g., three separate
   deep-research queries feeding into different sections of a paper) rather than
   waiting on them sequentially. Surfaced as a visible task list within that
   session, each item independently trackable.

All three share one underlying UX contract: the student always knows a task is
running (never invisible background magic), always gets a real result or an honest
"nothing worth surfacing yet" rather than silence with no explanation if asked, and
can cancel or edit a standing task at any time from the Dashboard.

### 7.5 Skills — concrete specification (`[BEST-JUDGMENT]`, undefined in the concept doc's tier matrix)

A **skill** is a reusable, named instruction bundle that customizes how Eulen
approaches a recurring kind of task — "Exam Cram," "Explain Simply," "IEEE
Citations," "Turn this into flashcards." Three provenance tiers, matching the
concept doc's tier-matrix row exactly:

- **Platform-provided (Idle+):** a small, curated library Aimware ships and
  maintains — the safe, always-available default set.
- **Agent-created (Mach+):** Eulen can notice a pattern in how the student
  repeatedly asks for something and offer to save it as a skill — "Want me to save
  this as something you can reuse?" — never created silently, always an offer the
  student accepts or dismisses.
- **User-created (Escape):** the student authors and saves a fully custom skill from
  scratch, reusable across every future conversation.

Skills are invoked the same way regardless of provenance — typed or selected inline
in the composer — so the tier distinction is about *who can make one*, not a
different interaction model per tier.

---

## 8. AI Capabilities, Agents, Models & Automation (UX-facing)

This section states only what's visible to the student — implementation detail
belongs to the backend plan this blueprint feeds into, not here.

- **Grounding is always on, invisible when it's just working.** The student never
  sees "retrieval fired" — they see an answer with a source (§6.2). This is the
  `AIMWARE_CONCEPT.md` §4.4.2 routing/classification step, entirely hidden per
  `EULEN_VOICE.md` §2.1.
- **Deep research is the one moment the underlying process becomes visible**, and
  only because the founder decided it should be a confirmed choice (§6.3) — not
  because the mechanism is being disclosed, but because spending a tier-gated
  resource deserves the student's awareness.
- **Reasoning temperature is the only dial the student directly turns** on the
  model's own behavior (§6.5) — everything else about "how" Eulen thinks stays
  invisible infrastructure, by design and by `AIMWARE_VOICE.md` §0.1's still-binding
  no-internal-disclosure rule (inherited unchanged, per `EULEN_VOICE.md` §2.1).
- **Agent tasks (§7.4) are the one place automation runs without a turn-by-turn
  prompt** — the UX contract there (always visible that something's running, never
  silent) is what keeps that automation from feeling like an opaque background
  process.
- **No model name, version, or "powered by" line appears anywhere in the product** —
  unchanged from `AIMWARE_VOICE.md` §1.1, and not something the personality shift in
  `EULEN_VOICE.md` touches at all.

---

## 9. Account, Onboarding, Personalization, Settings, Notifications

### 9.1 Registration & auth

Email/password, Google, Facebook OAuth (`AIMWARE_CONCEPT.md` §4.6.1). Institutional
email detection is silent and informational only — never a UI element, never a
badge, never a gate.

### 9.2 Onboarding fields, in order of retrieval value

University and major matter most for retrieval quality (`AIMWARE_CONCEPT.md`
§4.6.4), so the inline expansion (§5.3) leads with those, then role, then name,
then residence — all in one lightweight inline form, all skippable individually,
never a forced sequence of separate screens.

### 9.3 Role handling

Teacher vs. student changes tone/framing only (`AIMWARE_CONCEPT.md` §4.6.3) — no
separate UI, no admin view, no capability difference. Implementation-wise this is a
single field read by the response-generation layer, not a branch in the product's
information architecture.

### 9.4 Personalization surfaces

The memory panel (§6.6) is the primary one. A secondary, lighter surface: a small,
persistent context indicator (e.g., in the composer's placeholder or a subtle label)
reflecting the student's declared university/major, so it's never a mystery what
context Eulen is drawing on — outcome-level transparency, not mechanism-level,
consistent with the same line Anara and Perplexity's memory controls draw
(`EULEN_COMPETITIVE_LANDSCAPE.md`, point 6).

### 9.5 Settings taxonomy

| Section | Contents |
|---|---|
| Account | Name, email, password/OAuth, residence, university, major |
| Preferences | Language (English/Arabic), reasoning temperature default, role |
| Memory | The full "what I remember" panel (§6.6) |
| Notifications | Category toggles (§9.6) |
| Billing | Plan (Idle/Mach/Escape), usage window status, overage credits, payment method (Stripe) |
| Skills | Saved skills (§7.5), organized by provenance |

### 9.6 Notification categories

Rare and factual by default (`EULEN_VOICE.md` §4.6), each independently toggleable:

- **Streak** — a genuine milestone, not a daily nag.
- **Agent-task results** — a recurring-monitoring result, or a deadline-prep
  milestone, ready to view.
- **Usage window** — approaching or resetting, disclosed ahead of the block
  (§10.4), never after.
- **Billing** — payment issues, plan changes. Always humor-free
  (`EULEN_VOICE.md` §2.5).

No notification category exists purely to drive re-engagement — every one maps to
something genuinely true happening, per `EULEN_VOICE.md` §2.3's no-fabrication line
applied to the whole notification system, not just streak copy.

### 9.7 Streak — concrete specification

Per the founder's decision: a real, usage-grounded streak. Definition,
`[BEST-JUDGMENT]`: counts consecutive days with at least one substantive study
interaction (a message sent and answered — not app opens, not idle sessions).
Surfaced on the Dashboard (§4.4) and in occasional, genuine notifications (§9.6),
always in first-person, identity-affirming language per `EULEN_VOICE.md` §4.6's
worked example ("12 days in a row. You've kept this up through two exams now.")
rather than a bare counter. A broken streak is stated plainly if the student looks
for it, never pushed as a loss-aversion notification (§5.8) — the mechanic builds
identity through honest reflection of real use, not through manufactured pressure to
protect a number, per `CLAUDE.md` §5 point 4's explicit constraint against
inflating or fabricating status.

### 9.8 Empty states

Situational and warm, per `EULEN_VOICE.md` §4.3's "the best place for warmth":
- **Empty Chat:** "What are we working on?"
- **Empty Library:** an invitation to save the first source or upload, not a bare
  "no items" message.
- **Empty Dashboard (before any agent task exists):** explains what a task would do
  for them, with a direct path to create one — not a blank grid.
- **Empty memory panel:** explains, briefly, that it fills in as they use Eulen —
  never a guilt-trip about not having onboarded.

---

## 10. Pricing, Limits, Entitlements & Upgrade Paths

### 10.1 Tier presentation

Idle / Mach / Escape shown together, Mach visually central, per `CLAUDE.md` §6's
anchor-and-compromise structure — this is already the natural shape of three flat,
decided tiers (`AIMWARE_CONCEPT.md` §4.9.1). Price shown with an honest
daily-equivalent figure beneath the sticker price (same section) — a unit
conversion, not a discount framing.

### 10.2 Entitlement matrix (refined)

| Axis | Idle | Mach ($10) | Escape ($30) |
|---|---|---|---|
| Usage window multiplier | Baseline | Elevated | Highest |
| Queue priority | Standard | Priority | Highest priority |
| Attachment caps | Base | Increased | Highest |
| Web search | Included, capped | Higher cap | Highest cap |
| Deep research escalation | Not included | Limited | Full |
| Writer — documents/sheets/slides | Base | Full | Full, higher throughput |
| Agent tasks (§7.4) | Not included | Not included | Included |
| Dashboard | Not included | Basic | Full |
| Scheduled/recurring tasks | Not included | Not included | Included |
| Reasoning range | Low/Medium | Low/Medium/High | Low/Medium/High, prioritized |
| Skills | Platform-provided | + agent-created | + user-created |

Numeric multipliers and caps stay unspecified here deliberately — those depend on
the still-open cost modeling behind `AIMWARE_CONCEPT.md` §4.8.1 (Open Risk #4). This
matrix is the *shape* of entitlement, not the numbers.

### 10.3 Usage window UX

Dual rolling windows, 5 hours and 5 days (`AIMWARE_CONCEPT.md` §4.8.1). The
Dashboard's usage widget (§4.4) shows remaining budget in both windows at a glance,
and the composer shows a lighter version of the same signal once a window is more
than roughly three-quarters spent — surfaced *before* a costly action, not after,
directly responsive to the sharpest, most-repeated lesson in the competitive
research: SciSpace's undisclosed mid-task cliff was the single most-complained-about
pattern found across all six competitors (`EULEN_COMPETITIVE_LANDSCAPE.md`, point
5). Deep-research confirmation (§6.3) explicitly names the cost before the student
commits to it, for the same reason.

### 10.4 Limit-exhaustion UX

Adapted from the model already ratified in `CLAUDE.md` §6, rewritten in
`EULEN_VOICE.md`'s first-person register:

> "You're out of messages for now. Back at 4:20pm — or add credits if you can't wait
> that long."
> `[ Add credits ]   [ I'll wait ]`

Hard block, per `AIMWARE_CONCEPT.md` §4.8.3, unless overage credits are available.
Attachments and text share one pool; web search draws a separate quota
(`AIMWARE_CONCEPT.md` §4.8.4) — the UI reflects two independent budgets, not one
combined bar, so a student who's out of web search but not out of messages isn't
told they're "out" when they aren't.

### 10.5 Overage credits

Purchasable when a hard block hits (`AIMWARE_CONCEPT.md` §4.8.3), same pattern as
Claude's own consumer overage model. Presented plainly at the moment of the block
(§10.4), never pre-sold or pushed proactively.

### 10.6 Institutional/bulk tier

Deliberately under-specified here — mechanics are `[OPEN]` in
`AIMWARE_CONCEPT.md` §4.9.3. What's fixed: register is `AIMWARE_VOICE.md` §5.8
(warmth without wit, no procurement dialect), pricing model is separate from
Idle/Mach/Escape (a seat pool, not a per-user tier), and no institutional
copy/pricing page ships until the mechanics exist — this document does not invent
them.

### 10.7 Upgrade triggers

Right after a real win — a session that clearly worked, or a limit hit mid-genuine-
use — never at signup, never on a fixed timer (`CLAUDE.md` §6). The limit-exhaustion
moment (§10.4) already is that trigger; no separate, manufactured upgrade prompt is
needed on top of it.

---

## 11. Retention, Engagement & Loyalty

Applying `CLAUDE.md` §5's governing filter — does a feature make the student feel
*understood*, give them *skin in the game*, or give them something *identity-
affirming to share* — to what's actually been decided:

### 11.1 The streak (§9.7) — identity

Squarely technique #4 from `CLAUDE.md` §5: a nameable, usage-grounded status,
surfaced in second-person/first-person identity language. Already designed to avoid
the technique's stated risk (never inflating or fabricating).

### 11.2 Memory (§6.6) — understood

The clearest instance of `CLAUDE.md` §5 technique #2 (reflecting the student's own
words back to them) done honestly — every memory entry is something the student
actually said, editable, never a manufactured "insight." This is Eulen's primary
"you're understood" mechanic, and it's structural, not a gimmick layered on top.

### 11.3 Agent tasks (§7.4) — skin in the game

A recurring-monitoring task or a deadline-prep plan the student set up is exactly
`CLAUDE.md` §5 technique #3's "sequence small commitments" — voluntary investment
that pays the student back later, never gating core use, never mandatory.

### 11.4 A shareable artifact — proposed, not yet decided

`CLAUDE.md` §5 technique #5 explicitly asks for a recurring, desirable, shareable
artifact. Nothing in `AIMWARE_CONCEPT.md` currently specifies one. A natural
candidate, given what's already designed: a **weekly study recap** — streak status,
what got covered, what the recurring-monitoring tasks surfaced — generated
automatically from real Dashboard data, worth having for its own sake, with sharing
as a low-friction add-on rather than the point of the feature. **This is a proposal,
not a decision** — flagged explicitly here rather than silently added to the
entitlement matrix in §10.2, since it isn't named anywhere in the concept doc and
deserves the founders' direct sign-off before it's treated as real scope.

### 11.5 Referral — deliberately not designed yet

`CLAUDE.md` §5 technique #6 is explicit that gating a student's own earned result
behind a referral is the default *not to do*. Nothing in this blueprint gates
anything behind an invite. If a referral mechanic is wanted later, `CLAUDE.md`
already states the constraint it would have to satisfy (optional bonus on top of
something the student already fully has) — not designed further here since it isn't
part of what's been decided.

---

## 12. Infrastructure & Foundational Concepts Affecting UX

Backend-architecture facts from `AIMWARE_CONCEPT.md` §4 that shape what the product
must visibly do, even though the mechanism itself stays invisible per
`EULEN_VOICE.md` §2.1:

### 12.1 RAG silo fallback

Retrieval prefers university+major silo, falls back to major-only, then global,
gracefully (`AIMWARE_CONCEPT.md` §4.4.4). UX consequence: answer quality visibly
improves as onboarding completeness increases, which is *why* the onboarding nudge
(§5.3) can honestly say "I'll get sharper about it" without disclosing the
retrieval mechanism behind that claim.

### 12.2 Context/memory precedence

Safety guardrails beat user-stored preference beat default behavior, strictly
(`AIMWARE_CONCEPT.md` §4.5.1). UX consequence: if something in the memory panel
would ever conflict with a safety constraint, Eulen simply doesn't act on that
memory entry in that instance — no error is surfaced, no explanation needed, because
this should be rare enough by design that building a dedicated "your memory was
overridden" UI would be solving a problem that shouldn't come up often.

### 12.3 Queueing under saturation

Load beyond inference capacity is absorbed by a queue, never a hard failure
(`AIMWARE_CONCEPT.md` §4.14). UX consequence: a genuine "queued" state in the
composer (distinct from ordinary latency and from a usage-limit block) is needed —
honest about what's happening, not disguised as a longer thinking animation.

### 12.4 Soft delete and branching

Already covered in §6.1 — the UX consequence is just the branch-indicator affordance
and the fact that "delete" only needs to hide, not actually remove, from the
frontend's perspective.

### 12.5 Security surface

CAPTCHA, email verification, device fingerprinting (`AIMWARE_CONCEPT.md` §4.15) sit
at signup (§5.2). UX consequence: these need to be genuinely unobtrusive — abuse
prevention that makes signup feel adversarial undercuts the "no interface" principle
this whole blueprint leans on elsewhere.

### 12.6 RTL and bilingual

Full RTL UI required at MVP, not just translated strings (`AIMWARE_CONCEPT.md`
§4.16.1) — every surface in §4 (Chat, Library, Writer, Dashboard, Settings) mirrors
completely in Arabic, not just the running text. Authored Arabic UI strings are
formal MSA (`AIMWARE_VOICE.md` §5.7, unchanged); the model's own generated answers
mirror the student's spoken dialect (`AIMWARE_CONCEPT.md` §4.16.2) — two different
registers by design, not a bug to reconcile (see `EULEN_VOICE.md` §6 for the open
question of how the new personality itself translates).

---

## 13. Open Items — Explicitly Deferred, Not Resolved Here

Nothing above silently closes one of these. Listed so a backend or design team
doesn't mistake "this document didn't mention it" for "this document decided it":

| Item | Where it's tracked | What this blueprint does instead |
|---|---|---|
| Numeric usage-limit values (5h/5d credit counts) | `AIMWARE_CONCEPT.md` §4.8.1, Open Risk #4 | Designs the *UX shape* (§10.3) that works regardless of the eventual numbers |
| Institutional licensing mechanics | `AIMWARE_CONCEPT.md` §4.9.3, Open Risk #9 | Fixes only the register (§10.6), not the flow |
| Memory persistence mechanism (embedding store vs. structured extraction vs. hybrid) | `AIMWARE_CONCEPT.md` §4.5.3, Open Risk #8 | Fixes only the UX contract (visible, editable, per §6.6) — works under any backend implementation |
| Attachment type allowlist, literal list | `AIMWARE_CONCEPT.md` §4.7.6, Open Risk #10 | Fixes only the UX consequence (§6.4) — no rejected-type failure state to design around |
| Textbook copyright exposure | `AIMWARE_CONCEPT.md` §4.3.2, Open Risk #1 | Not a UX question; not addressed here |
| A shareable weekly-recap artifact (§11.4) | Not tracked anywhere upstream | Proposed, explicitly flagged as undecided, not added to the entitlement matrix |
| Arabic character-voice calibration | `EULEN_VOICE.md` §6 | Flagged there; MSA structural baseline unchanged in the meantime |
| Eulen's own visual identity (color, type, component system) | Not addressed in any governing document yet | Out of this blueprint's scope entirely — this is product/UX, not visual design; a separate workstream, the way `AIMWARE_VISUAL.md` was for Track A |

---

## 14. Summary — the blueprint at a glance

- **Identity:** a study assistant built around one specific student's actual
  coursework, not a general research tool adapted for students.
- **Voice:** Eulen, a real character (`EULEN_VOICE.md`) — precise like Elicit, quietly
  credible like Anara, first-person, its own thing entirely.
- **Shape:** a full workspace — Chat, Library, Writer, Dashboard — not a single chat
  window.
- **Trust mechanism:** every grounded claim shows its source, inline, checkable,
  always.
- **Escalation:** deep research is offered, never sprung or hidden.
- **Memory:** visible, editable, the primary vehicle for warmth.
- **Money:** three flat tiers, disclosed limits, upgrade prompts only after a real
  win.
- **Retention:** an honest streak, real memory, genuine agent tasks doing background
  work — no manufactured pressure anywhere in the loop.
- **What's still open stays open** — nothing here quietly resolves a backend
  decision that belongs to the founders or the implementation-phase team.
