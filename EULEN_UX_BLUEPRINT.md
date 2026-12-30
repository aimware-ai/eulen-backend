# Eulen — Product & UX Blueprint

**Status:** Working blueprint, decided in-session with the founder. Point A (first
contact) through Point Z (long-term retention), detailed enough to found a phased
backend implementation plan on.
**Authority:** `AIMWARE_CONCEPT.md` §4 is the architecture this blueprint builds on
top of — every `[DECIDED]` item there is a hard constraint here, never relitigated.
Every `[BEST-JUDGMENT]` item there is refined into something concrete here. Every
`[OPEN]` item there stays open here too — this document does not close a
backend-architecture question by writing UX around it, it designs the UX so that
whichever answer that question eventually gets, the UX still holds. (The items this
blueprint once tracked in §14 have since been resolved by founder decision; §14 records
where each landed, and current open items live in the `EULEN_BACKEND_ARCHITECTURE.md`
§33 register.)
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
picking an answer; §14 records how the items it once tracked were resolved, and the
current open items are the `EULEN_BACKEND_ARCHITECTURE.md` §33 register.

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
| Reasoning control | None found anywhere in the category (`EULEN_COMPETITIVE_LANDSCAPE.md` §"What the whole category has already converged on," point 3) | A real, user-facing reasoning dial over the levels the served model offers, decoupled from every other capability |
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

Jordanian and Levantine university students, per `AIMWARE_CONCEPT.md` §4.3.1's
book-library sourcing and §4.16.2's dialect design. Onboarding fields (`AIMWARE_CONCEPT.md`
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

### 2.2 Secondary users: the lecturer and the researcher

*Founder, 2026-12-21, replacing the single "teacher" role.* Three roles, because the same
request means different things from each (`EULEN_BACKEND_ARCHITECTURE.md` §5.5):

- A **lecturer** writes, sets and marks the exams a student sits. "Help me with the
  midterm" asks for a paper, a marking scheme and model answers, never for a quiz. Their
  Courses page is the courses they teach, and its main action writes an exam.
- A **researcher** is met as a peer. No degree, course, exam or students are assumed, and
  Courses is not shown to them at all: an empty student surface would say the product was
  made for someone else.

No admin visibility and no class-management tooling (that's explicitly future scope,
`AIMWARE_CONCEPT.md` §6.1), and no difference in limits or price.

### 2.3 Tertiary user: the institutional buyer

Institutional/bulk licensing is in MVP scope, with its mechanics and volume-discount
schedule specified (`AIMWARE_CONCEPT.md` §4.9.3). This user is a university administrator
deciding whether to buy seats for a student body, not a student. Their needs are
different in kind, not degree: clear terms, no procurement dialect
(`AIMWARE_VOICE.md` §5.8's register — carried forward unchanged, since it was never
about the lab-vs-Eulen voice split), and confidence the product actually works for
their students before committing budget. §5.9 carries the onboarding flow and §10.6
the pricing/entitlement view.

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
- Every reasoning level the served model offers except the most intensive, which is
  shown locked (`AIMWARE_CONCEPT.md` §4.9.2 tier matrix; architecture §9.5).
- The memory panel, visible and editable.
- Web search, capped.
- Every one of Eulen's skills (§7.5) — every plan has them all.
- A usage window that's real but honestly disclosed (§10.3) — generous enough to
  build a real habit, per `AIMWARE_CONCEPT.md` §4.8.1's own calibration principle,
  not a crippled trial.

### 3.3 What Plus ($9) adds

Elevated usage multiplier, priority queue, higher attachment/web-search caps,
limited deep-research escalation, Eulen's drafting and document/spreadsheet/slide
working support in the Writer surface, every reasoning level, a basic Dashboard.
The step from Idle to Plus is "the same Eulen, with more room" — not new
capabilities gated for their own sake.

### 3.4 What Pro ($19) and Max ($39) add

**Pro** has everything Plus has, with about twice its usage and twice its
deep-research allowance: two runs per rolling 5 days against Plus's one (founder,
2026-11-11; `EULEN_PLANS_AND_PRICING.md`). It adds no capability of its own.

**Max** adds the highest usage multiplier and priority, full deep-research access, agent
multi-tasking and scheduled tasks (§7.4), the full Dashboard,
prioritized compute. The step from Plus and Pro to Max is "Eulen doing work in the
background, not just answering when asked" — the agentic layer is what's actually
being paid for at this tier.

---

## 4. Information Architecture & Core Surfaces

Per the founder's decision, Eulen ships as a full workspace: **Chat**, **Library**,
and **Writer** are three coequal top-level surfaces from day one, plus a
**Dashboard** (named directly in the concept doc's tier matrix as a differentiated
feature) and **Settings**. **Council** (Max-exclusive, §4.7) is a mode of Chat, not a
surface of its own (founder, 2026-12-15).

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
forks depending on position, and an alternative response is the same request generated
again, which differs from the first answer with no manual setting required. See §6 for the interaction patterns in detail.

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
- **Imported reference-manager libraries — per the founder's decision, in MVP
  scope.** A student with an existing Zotero, Mendeley, or EndNote library can sync
  it into Library directly rather than re-uploading everything by hand — every
  competitor researched ships this; it meets students where their existing tooling
  already lives. Pairs with the export capability decided in §13 (Artifacts &
  Outputs): import brings a library in, export (BibTeX/RIS) gets citations back out.

Library is organized simply: a flat, searchable, taggable collection — folders are a
reasonable `[BEST-JUDGMENT]` addition if volume warrants it post-launch, but the MVP
default is search-first, not a folder tree, in line with "the best interface is no
interface" (`CLAUDE.md` §3).

### 4.3 Writer

**Scope, per the founder's decision: unified — one surface, three sub-editors
sharing one shell**, handling both general coursework documents and
citation-grounded academic writing, switching register based on what the student is
actually working on rather than being two separate tools. Concretely:

- A rich-text document canvas is the default and only sub-editor every tier gets —
  this is where prose drafting, academic writing, and citation-grounded sections
  live.
- A lightweight spreadsheet grid and a simple slide editor are the other two
  sub-editors named in the concept doc's tier matrix as "document/spreadsheet/slide
  working support" (`AIMWARE_CONCEPT.md` §4.9.2) — genuinely different UI paradigms
  from the document canvas, not a table pasted into prose, but sharing the same
  navigation shell, the same citation/grounding plumbing, and the same
  Eulen-drafts-with-you interaction model as the document editor.
- **Tier gate, per the founder's decision:** Idle gets the document canvas only —
  the student's own prose and academic writing, with no Eulen drafting and no
  spreadsheet or slide sub-editor (founder decision, 2026-12-10, consistent with
  `EULEN_BACKEND_ARCHITECTURE.md` §32.110: Idle's one free session is a chat turn,
  so a draft is a paid plan's action). Plus, Pro and Max unlock all three
  sub-editors and Eulen's drafting (§7.1–§7.3, §10.2).
- On Plus, Pro and Max, Eulen drafts *with* the student inline — suggestions,
  autocomplete, and edits appear in the document, attributable and reversible,
  never a silent full replacement.
- When a claim in the document needs support, Eulen can pull a cited source in from
  the baseline knowledge layer or Library — the same grounding mechanism as Chat,
  surfaced as an inline citation rather than a chat citation card.
- Documents, spreadsheets, and slides are all exportable — see §13 (Artifacts &
  Outputs) for formats.

### 4.4 Dashboard

Named directly in `AIMWARE_CONCEPT.md` §4.9.2 ("personalized dashboard with task
widgets" — not included on Idle, basic on Plus and Pro, full on Max) but left undefined
there. Concrete widget set, `[BEST-JUDGMENT]`, informed by the features decided
elsewhere in this document:

| Widget | Idle | Plus | Pro | Max |
|---|---|---|---|---|
| Streak (§9.7) | — | ✓ | ✓ | ✓ |
| Usage window remaining (§10.3) | — | ✓ | ✓ | ✓ |
| Recent threads / continue where you left off | — | ✓ | ✓ | ✓ |
| Weekly study recap (§11.4) | — | ✓ | ✓ | ✓ |
| Cards due per course (founder, 2026-12-22; `EULEN_BACKEND_ARCHITECTURE.md` §32.131) | — | ✓ | ✓ | ✓ |
| Upcoming deadlines (from deadline-prep agent tasks, §7.4) | — | — | — | ✓ |
| Agent-task results — every surfaced task result, not recurring monitoring only (§7.4; founder decision D18, 2026-12-10) | — | — | — | ✓ |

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
entire layout, not just the text direction (§12.6). Council (§4.7) adds no nav item: it is
turned on in Chat's composer, as Deep Research is (founder, 2026-12-15).

### 4.7 Council

**Per the founder's decision of 2026-12-15: a mode of Chat, as Deep Research is — not a
surface of its own, and not a behavior folded into the highest reasoning level.** This
supersedes the earlier decision that Council was "an independent, top-level surface, not a
mode inside Chat." Max-exclusive. Where Chat is
Eulen answering directly, Council is Eulen answering by first deliberating with
itself — inspired by the mechanism in `karpathy/llm-council` (independent parallel
takes → cross-review → a synthesized final answer), rebuilt around Eulen-native
**agents** rather than swapping in different third-party models, and around Eulen's
own identity rather than a generic multi-model demo. Full specification, tier gate,
and the reasoning behind the design choices are in §7.6.

At the surface level: a student turns Council on in the Chat composer and asks in the
thread they are in. The deliberation runs in the background and unfolds in that thread as
an activity trail — the perspectives convened, each one's take and review as it lands, a
sentence from each where one can be shown, then Eulen's own combined answer arriving as an
answer in the conversation — rather than a single response appearing after a pause. This is
a deliberate, visible design (see §7.6), so Council still reads as its own feature, not an
invisible depth setting, without taking the student away from their conversation.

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

### 5.3 Setup

*Founder, 2026-12-21, replacing the contextual nudge.* A new account answers a short,
ordered set of questions before its first chat, one to a screen:

1. Country (Jordan for now, with its flag)
2. Display language
3. Theme
4. What to call them (optional)
5. Role: student, lecturer or researcher
6. University, then major, then academic year, as the role needs them

A student's university, major and year are required. A lecturer is asked for a university
and nothing after it. A researcher can skip both. University and major are searchable lists
with the university's own logo and an icon for the field; nothing is typed freely.

Three rules keep it from being a form to get through. **Each answer shows at once**: the
language and theme change under the person's hands. **Nothing is asked twice**: an account
that already holds some of the answers is asked only for the rest. **Nothing is asked that
changes nothing**: every question is one whose answer the person will see in what Eulen does.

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
reflecting real study activity (§9.7), and — for Max — agent tasks quietly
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

Per the founder's decision, fully specified — mechanics and volume-discount schedule
alike (`AIMWARE_CONCEPT.md` §4.9.3).

**The institution's side.** A university reaches Eulen through a salesperson, not
a self-serve checkout — there is no institutional sign-up page. Once a deal
closes, the institution gets one designated admin account and a dashboard showing
seats used, who holds each one, and usage statistics. Billing is one lump invoice
covering the seat pool, at the annual Plus, Pro or Max sticker price times seat
count (one tier per institution, not a mix), with a volume discount. Its copy
register throughout is `AIMWARE_VOICE.md` §5.8, unchanged — warmth without wit,
no procurement dialect.

**The student's side.** Each purchased seat is a single-use activation key. A
student redeems it as part of account creation — this is what puts them on the
institutional plan; possessing a valid key is the proof of eligibility, with no
separate university-email verification layered on top. From there, their
experience is identical to any Plus, Pro or Max student's, with one addition: they can
still add a personal payment method in Settings → Billing even though nothing is
being charged to it under normal circumstances. That card exists purely as a
standing fallback for two cases — buying overage beyond what the seat includes
(§10.4–§10.5, same mechanic as any subscriber), and the rare case where the
institution's own renewal lapses (§10.6).

### 5.10 Changing university or major mid-use

A real lifecycle case the original journeys missed: a transfer, a new declared
major, or graduation. The field lives in Settings → Account (§9.5); the *experience*
of changing it, per the founder's decision, isn't a silent edit. Eulen acknowledges
it conversationally, in character —

> "Got it — Mechanical Engineering now. I'll adjust."

— rather than the retrieval scope simply following the new value with no signal.
This is consistent with treating Eulen as a character who notices things about the
student (`EULEN_VOICE.md` §1), not a settings form that happens to affect answers
downstream. The founder decision fixed the *tone* of the moment, not the
memory-retention mechanics underneath it, which were left as a `[BEST-JUDGMENT]`
implementation detail. **Resolved 2026-09-29 (`EULEN_BACKEND_ARCHITECTURE.md` §11.7):
kept distinguishable, never blended.** What Eulen remembers about a student is tied to
the university and major it was learned under. When they move, what belongs to the
place they left simply stops being used — nothing is deleted, rewritten or merged —
and it comes back if they return. In the memory panel (§6.6) those entries stay
listed, marked as not currently in use and saying what they were about, so the
student can see them, delete them, or say "this is still true of me" and free them. A
fact about the past ("I did two years of engineering first") is never tied to
anything and always stays.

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

### 6.3 Deep research: auto-suggested and manually triggered

Per the founder's decision, deep research now has two ways in — the automatic
path from the original decision, unchanged, and a manual one added alongside it,
never replacing it.

**Auto-suggested.** The routing layer (`AIMWARE_CONCEPT.md` §4.4.2) already
classifies every turn for whether baseline grounding is needed — deep research
escalation extends that same classification with a second threshold: "this needs
more than the baseline pass." When crossed, Eulen doesn't silently spend the
heavier, tier-gated quota, and doesn't force the student to have known to press a
separate button. It surfaces the choice:

> "This looks like it needs more than a quick answer — a few minutes of deeper
> research across more sources. Want me to go ahead?"
> `[ Go deeper ]   [ Just answer now ]`

**Manually triggered.** A second, always-discoverable entry point sits next to
the composer, alongside the reasoning-temperature control (§6.5) — a small "Deep
research" action the student can reach for on any query, without waiting for
Eulen to notice the need. This is the same kind of conscious, deliberate action
Perplexity's and Anara's own deep-search entry points offer
(`docs/evaluations/competitors/PERPLEXITY_RESEARCH.md` §5.3, `docs/evaluations/competitors/ANARA_RESEARCH.md` §5, "Agent / Deep
Search") — though unlike either competitor, Eulen keeps exactly one named
deep-research mode rather than a proliferating set of research/agent surfaces, for
the reason given at the end of this section. Pressing it doesn't skip
confirmation — it still names the cost before committing, the same principle
§10.3 already applies to the automatic path, because a manually chosen expensive
action deserves the same disclosure as a system-suggested one, not less:

> "Deep research pulls from more sources and takes a few minutes — it'll draw on
> your deep research quota for this window. Want me to start?"
> `[ Start ]   [ Never mind ]`

A manually triggered run and an auto-suggested one draw from the same quota and
the same tier gate — there's no separate, more generous allowance for choosing it
yourself.

**Tier gate.** Idle has no deep research access at all (§10.2), and that has to
read consistently across both entry points. The auto-suggested prompt already
handles this by simply never firing for an Idle student — the routing layer's
second threshold is moot when the tier can't act on it regardless of what the turn
needs. The manual button can't rely on that same invisibility: it sits in a
persistent part of the composer, not a contextual suggestion that only appears
situationally, and quietly vanishing a fixture other tiers rely on would make the
composer's own layout tier-dependent in a way nothing else in it is. So the manual
button follows §6.5's reasoning-temperature pattern instead — visible to every
student, shown locked on Idle rather than hidden:

> *(Idle, tapping the locked button)*
> "Deep research is part of Plus, Pro and Max — Idle doesn't include it."
> `[ See plans ]`

On Plus and Pro, the button is active and draws against the *limited* deep-research
allowance named in §10.2; on Max, against the full allowance. The confirmation
copy above doesn't change with remaining budget — only the composer's usage-window
indicator (§10.3) does.

This sidesteps the two failure modes the competitive research documented on both
sides: Perplexity's proliferation of separately-named modes that even
professional reviewers confused (fully manual, and multiplied — Deep Research,
Labs, Pro Search, and Focus modes all doing adjacent things under different
names, `EULEN_COMPETITIVE_LANDSCAPE.md` point 3 and `docs/evaluations/competitors/PERPLEXITY_RESEARCH.md`
§14), and a fully silent escalation that would spend a Plus or Pro student's
limited quota without their awareness (fully automatic). Adding a manual trigger
doesn't reopen that risk, because Eulen still exposes exactly one named
deep-research capability with one confirmation shape, reached by two doors
instead of one — not a second, separately-branded mode.

### 6.4 Attachments

Governed by `AIMWARE_CONCEPT.md` §4.7.6's capability-and-risk test — the UX
consequence is that the composer's attach control should never present a type the
backend can't actually process or has flagged as unsafe; there's no user-facing
"try uploading it anyway" failure mode to design around, because the accepted-type
list is enforced before the fact. Size caps (25MB documents/images, ~200MB
audio/video per the concept doc's best-judgment figures) are disclosed in the
composer, not discovered on rejection.

### 6.5 Reasoning temperature

A visible reasoning control, persisted as a per-user default
(`AIMWARE_CONCEPT.md` §4.2.4, which named it Low/Medium/High). Its options are exactly the
levels the served model offers, each sent under its own name (architecture §9.5; today
`none`, `low`, `high` and `max`, starting at `high`). It is placed near the composer rather
than buried in settings-only — it's a per-conversation-relevant choice, not a rare account
preference. Copy is strictly experience-only (`EULEN_VOICE.md` §2.7): something
like "How much should I think about this?" with one option per level the backend reports,
never implying the setting touches tool availability. Range is tier-gated
(`AIMWARE_CONCEPT.md` §4.9.2; architecture §9.5: Idle gets every level the served model
offers except the most intensive, and Plus, Pro and Max get them all) — on Idle, the most
intensive level is visible but shown as a paid-plan unlock, not hidden entirely,
consistent with the "disclose limits, don't hide them" principle running through
`CLAUDE.md` §6.

### 6.6 Memory panel

Per the founder's decision — visible and editable, reachable from Settings and
referenced inline where relevant (§4.3, §9.4). Each entry is stated plainly, in
first person, editable and deletable individually, never as an opaque blob. This is
also the primary vehicle for the "attentiveness, not jokes" warmth `EULEN_VOICE.md`
§1 commits to — memory is where Eulen's personality actually gets to show it's
paying attention.

The panel lists everything Eulen still holds, including entries set aside because the
student changed university or major (§5.10) — shown as not currently in use, with what
they depend on. An entry the student writes themselves can be tied to their university,
their major, or both, or left to apply everywhere; the default is everywhere.

Memory is bounded (200 entries, the same on every plan, never something to buy). When
the panel is full, a new entry the student writes is **declined, honestly**, with the
reason and the one thing that fixes it — delete an entry, applied or set aside, and add
this one — rather than Eulen quietly forgetting something else to make room. Eulen's
own inferences are the only thing it will ever give up for space, and never an entry the
student wrote or corrected; if the panel holds only those, Eulen simply stops adding new
inferences until the student makes room.

### 6.7 Explicit per-turn retrieval scope control

Per the founder's decision, added on top of the invisible-by-default scoping
described in §9.4: a student can narrow a specific question to a specific source —
"just my Bio 301 notes," "using only this file" — rather than always relying on
Eulen's automatic scoping. Concretely, an @-mention or an attach-scoped picker in
the composer lets the student point a single turn at a Library item, an upload, or
(where relevant) the declared course context specifically, the same shape as
Anara's Library/Web/Auto toggle plus @-mention pattern (`ANARA_RESEARCH.md`).
Two things this is *not*: it doesn't expose or require understanding of the
university/major RAG silo mechanism underneath (§12.1) — the student picks a
visible file or source, never a retrieval tier — and it doesn't replace the
default automatic scoping, which stays the behavior for any turn the student
doesn't explicitly scope.

---

## 7. Features, Capabilities, Tools & Workflows

### 7.1 Baseline (Idle — every tier inherits this)

Conversational chat with always-on grounded retrieval (`AIMWARE_CONCEPT.md`
§4.4.2), memory panel, Library (personal uploads + saved sources + reference-manager
import), Writer (document canvas only — the student's own prose and academic writing,
with no Eulen drafting, per §4.3's tier gate), every reasoning level but the most intensive, capped web search, all of Eulen's skills, standard
queue.

### 7.2 Plus adds

Elevated usage multiplier and priority queue, higher attachment/web-search caps,
*limited* deep-research escalation access, Eulen's drafting and the spreadsheet and
slide sub-editors in Writer (full document/spreadsheet/slide throughput),
every reasoning level, basic Dashboard, and joining a study group by invite (§7.7).

### 7.3 Pro and Max add

**Pro** has everything Plus has, with about twice its usage and two deep-research runs
per rolling 5 days against Plus's one (founder, 2026-11-11). **Max** adds the
highest usage multiplier and priority, *full* deep-research access, agent
multi-tasking and scheduled tasks (§7.4), full
Dashboard, prioritized compute, **Council** (§7.6), and creating study groups with
shared threads (§7.7).

### 7.4 Agent tasks — concrete specification

Per the founder's decision, all three candidate shapes are in scope, as genuinely
distinct capabilities under one "agent tasks" umbrella (Max-tier, per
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

### 7.5 Skills — concrete specification (`[DECIDED — founder, 2026-11-12]`)

A **skill** is a named instruction bundle that shapes how Eulen writes a piece of work —
its method, style, format, the shape of what comes back — without changing anything Eulen
may do. **Skills are Eulen's own**: written, owned and maintained by Eulen, never created,
edited, published or deleted by a student, and **every plan has every skill**. The first
library is six citation styles — APA 7, MLA 9, Chicago (Notes & Bibliography), Turabian,
IEEE and Harvard — with other kinds of skill to follow. (This replaces the earlier
best-judgment design of platform-provided, agent-created and user-created skills and a
shared community library.)

**Choosing a skill, as the student.** Before sending, from the composer: a skill menu
beside the existing controls (reasoning, web search), a slash command (`/apa`), or a
suggestion the composer offers as the student types a style's name ("…in APA"). Several
skills can ride one message, one per kind — a second citation style replaces the first
in the composer rather than both being sent. The choice belongs to the message: the
composer may keep it pre-selected for the next one, and editing or regenerating a
message keeps its skills.

**Eulen choosing a skill.** Eulen also picks a skill itself when the request calls for
one — a student who writes "cite these in IEEE" gets IEEE without opening a menu — and,
in a long research task, can take one up part-way through. It never guesses a style the
student has not asked for and never applies one to small talk, and a student's own
choice always wins: Eulen only fills a kind of skill the student left empty.

**One per kind, always.** At most one skill of each kind (one citation style) is active
on any piece of work, whoever chose it. The answer shows which skills it followed, so a
student who asked for nothing in particular sees why their references arrived in APA.

**Where skills apply.** Chat answers, Deep Research reports, Council, Writer drafting,
flashcards and scheduled tasks. Not titles, summaries, memory or the weekly recap.

**Security: structurally limited privilege, not review** (unchanged from the founder's
original decision). A skill can never invoke anything, or reach any privilege, beyond
what a normal turn already could. Running a skill is architecturally identical to the
student typing its instruction directly — no elevated tool access and no bypass of the
prompt-injection defenses scoped for MVP. A citation style never invents a source's
details and never weakens the checkable-citation guarantee (§6.2).

### 7.6 Council — concrete specification

**Per the founder's decision: a mode of Chat (§4.7; founder, 2026-12-15, superseding "an
independent feature with its own interface"), Max-exclusive, and its own
reasoning-temperature control, separate from the
main reasoning dial used everywhere else (§6.5).** Concept and base mechanism
are drawn from `karpathy/llm-council` — independent parallel takes on the same
question, cross-reviewed, then synthesized into one final answer — rebuilt around
Eulen-native **agents** in place of swapping in different third-party models, and
around Eulen's own voice and identity rather than a generic multi-model
demonstration.

**How it works, concretely:**

1. The student turns Council on in a thread's composer and asks there.
2. Several independent agents — the same committed base model, given different
   roles/framings rather than being different models — each produce their own
   answer, without seeing each other's work.
3. Each agent then reviews the *others'* answers (not its own), identifying what's
   strong, what's missing, or what it would push back on.
4. A final synthesis pass — in Eulen's own first-person voice, not a committee
   transcript — combines the reviewed takes into one answer, the way the rest of
   the product speaks.

**What the student sees:** the independent takes and the cross-review are visibly
shown in the thread as an activity trail, with each take and review readable in full
behind it, and the answer is delivered into the thread — this is a deliberate exception to the usual invisible-routing
posture (`EULEN_VOICE.md` §2.1), because for Council specifically, *seeing the
deliberation* is the feature the founder is asking for, not an internal mechanism
being disclosed. Nothing about *how* the underlying model works is named or
explained — no model identity, no architecture — only the outcome (multiple takes,
reviewed, then combined) is visible, the same boundary the citation-grounding UX
already draws for sources (§6.2).

**Reasoning temperature:** Council's own reasoning dial, over the same levels as the
main one (§6.5), governs how much each participating pass reasons before cross-review —
independent from, and settable differently than, the dial governing ordinary Chat turns.
A student might run everyday Chat at `high` but push Council to `max` for a question that
specifically warrants it.

**Tier gate and quota:** Max-exclusive (§7.3, §10.2). Council draws against the
**same general usage pool** as everything else, not a separate dedicated
allowance — settled by the usage-limit cost modeling behind the credit values in
`AIMWARE_CONCEPT.md` §4.8.1 (see §10.2 above, `EULEN_UNIT_ECONOMICS.md`
§10). That same modeling confirmed Council's Max-exclusivity is a product/
positioning choice, not an economic necessity — its simulated margin impact is
negligible everywhere it was tested, including on Plus.

### 7.7 Study groups & shared threads — concrete specification

**Per the founder's decision: in scope, flagged as a genuine scope expansion**, not
a small addition — the audit that surfaced this idea explicitly named the same
discipline Track A's four-function ceiling models for this repository: don't let a
real feature in without an explicit founder call, which this is. Real student
behavior (studying together) that no competitor researched is built around.

At minimum, this requires: a thread shared among more than one student account,
visible permissions (who can post, who can only read), and a moderation posture for
shared content — none of which exists anywhere else in this blueprint's
single-user-by-default design. **Resolved in the backend architecture (§16.5, §32.55),
and no longer open:** permissions are owner, contributor and reader; joining is by a
single-use, expiring invite; and **every participant's turns draw against their own usage
window — a shared thread is never split or pooled**, so a student is only ever blocked by
their own limit, which they can see. Tier gate, by founder decision of 2026-08-21: **Max
creates a group; Plus, Pro and Max join one by invite; Idle is excluded** (decided as "Pro
creates; Plus and Pro join", Pro being the top plan before 2026-11-10) — the "top-plan-only,
consistent with Council and agent tasks" gate this paragraph first fixed was widened for
membership, so that a group is reachable without every member paying for Max.

---

## 8. AI Capabilities, Agents, Models & Automation (UX-facing)

This section states only what's visible to the student — implementation detail
belongs to the backend plan this blueprint feeds into, not here.

- **Grounding is always on, invisible when it's just working.** The student never
  sees "retrieval fired" — they see an answer with a source (§6.2). This is the
  `AIMWARE_CONCEPT.md` §4.4.2 routing/classification step, entirely hidden per
  `EULEN_VOICE.md` §2.1.
- **Deep research is one moment the underlying process becomes visible**, and only
  because the founder decided it should be a confirmed choice (§6.3) — not because
  the mechanism is being disclosed, but because spending a tier-gated resource
  deserves the student's awareness.
- **Council (§7.6) is the other, more deliberate exception** — its whole value is
  showing the deliberation, by founder decision, on its own dedicated surface
  (§4.7). Still no model identity or architecture is ever named; only the outcome
  (independent takes, reviewed, combined) is visible.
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
§4.6.4). Setup (§5.3) asks for role first all the same, since the role decides whether
either is asked for at all. Residence is not part of setup; it stays in Settings.

### 9.3 Role handling

The role changes what help is, not only its tone (§2.2). It reaches every answer, and it
decides three things in the interface: whether Courses exists (students and lecturers), what a
course page's main action is (prepare for the exam, or write it), and which starting points an
empty chat offers. It never changes a limit, a price or a permission.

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
| Account | Name, email, password/OAuth, residence, university, major, **delete account (§9.9)** |
| Preferences | Language (English/Arabic), reasoning temperature default, role, interface sounds (on by default; founder decision D4, 2026-11-21), reduce motion (off by default, meaning it follows the device, and can only add reduction; founder decision D10, 2026-11-21) |
| Memory | The full "what I remember" panel (§6.6) |
| Notifications | Category toggles (§9.6) |
| Billing | Plan (Idle/Plus/Pro/Max, or institutional seat, §5.9), usage window status, overage credits, payment method (Stripe) — a personal card is addable even on an institutional seat, as a standing overage/fallback method |

### 9.6 Notification categories

Rare and factual by default (`EULEN_VOICE.md` §4.6), each independently toggleable:

- **Streak** — a genuine milestone, not a daily nag. Only on a plan with a Dashboard,
  where the streak and its switch are (founder, 2026-12-23).
- **Study reminder** — at the time the student chose, off until they choose one, on
  every plan; never on a day they have already studied, and never about the streak
  (founder, 2026-12-23).
- **Agent-task results** — a recurring-monitoring result, or a deadline-prep
  milestone, ready to view.
- **Council session ready** — a Council deliberation (§7.6) has finished; it opens the
  thread the question was asked in, at the answer.
- **Weekly recap** — ready to view, only on the weeks there's something real in
  it (§11.4).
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
interaction (a message sent and answered, a card review saved — the founder's
decision of 2026-12-22 — or three pages read in the student's own files — the
founder's decision of 2026-12-23 — not app opens, not idle sessions). An answer the
student stopped counts where any of it was shown, everywhere the day is counted.
The Dashboard also keeps their longest run, how many days they have studied and the
milestones they reached.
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

### 9.9 Account deletion & data export

Per the founder's decision: **self-service, soft delete, mirroring how message
deletion already works** (`AIMWARE_CONCEPT.md` §4.7.3) rather than a support-
ticket-only process or a genuine data purge. A "Delete my account" action in
Settings → Account hides the student's account and content immediately from their
own view and from Eulen's future responses; the underlying data is retained on the
same indefinite-retention posture the concept doc already sets for the rest of the
product (`AIMWARE_CONCEPT.md` §4.17), not a separately-invented policy. This keeps
account deletion consistent with the one retention model already decided, rather
than introducing a second one.

---

## 10. Pricing, Limits, Entitlements & Upgrade Paths

### 10.1 Tier presentation

Idle / Plus / Pro / Max, the four flat, decided plans (`EULEN_PLANS_AND_PRICING.md`,
superseding `AIMWARE_CONCEPT.md` §4.9.1), shown together per `CLAUDE.md` §6, with Plus
visually central (founders' decision, 2026-12-19, superseding the 2026-11-11 placement
of Pro there): Plus is the plan most students can choose, with every feature Pro has at
less than half its price. Price shown with an honest
daily-equivalent figure beneath the sticker price (same section) — a unit
conversion, not a discount framing. **Annual billing, per the founder's decision, is
offered at launch alongside monthly** — per `CLAUDE.md` §6's own pricing-psychology
guidance (which only applies once annual billing genuinely exists, and now does),
the toggle defaults to annual with monthly as the secondary option, on the same
tier-comparison view described above.

### 10.2 Entitlement matrix (refined)

| Axis | Idle | Plus ($9) | Pro ($19) | Max ($39) |
|---|---|---|---|---|
| Usage window multiplier | Baseline | Elevated | About twice Plus's | Highest |
| Queue priority | Standard | Priority | Priority | Highest priority |
| Attachment caps | Base | Increased | Increased | Highest |
| Web search | Included, capped | Higher cap | About twice Plus's cap | Highest cap |
| Deep research escalation | Not included | Limited (1 run per 5 days) | Limited (2 runs per 5 days) | Full |
| Writer | Document canvas only, no Eulen drafting (founder decision, 2026-12-10) | + spreadsheet/slide sub-editors, Eulen drafting | + spreadsheet/slide sub-editors, Eulen drafting | + higher throughput |
| Export (§13) | Included | Included | Included | Included |
| Reference-manager import (§4.2) | Included | Included | Included | Included |
| Agent tasks (§7.4) | Not included | Not included | Not included | Included |
| Dashboard | Not included | Basic | Basic | Full |
| Scheduled/recurring tasks | Not included | Not included | Not included | Included |
| Reasoning range | Every level but the most intensive | Every level | Every level | Every level, prioritized |
| Skills (§7.5) | All of Eulen's skills | All of Eulen's skills | All of Eulen's skills | All of Eulen's skills |
| Council (§7.6) | Not included | Not included | Not included | Included |
| Study groups (§7.7) | Not included | Join by invite | Join by invite | Create, and join by invite |
| Weekly study recap (§11.4) | Not included | Included | Included | Included, with agent-task highlights |

Deep research escalation (§6.3) covers both entry points identically — the
manually triggered button and the auto-suggested prompt draw from the same
quota and the same tier gate; there is no separate, more generous allowance for
choosing it yourself.

Numeric multipliers and caps stay unspecified in this table deliberately — it is
the *shape* of entitlement, not the numbers. Final per-tier 5h/5d credit
values, and the economic validation behind two of this matrix's rows
specifically, live in `AIMWARE_CONCEPT.md` §4.8.1 and `EULEN_UNIT_ECONOMICS.md`
§10: **Deep research escalation**'s "Limited on Plus and Pro / Full on Max" split is
economically necessary, not just a product-tier convention — simulated under
heavy usage, unrestricted Deep Research access on Plus costs roughly 21
percentage points of gross margin, enough to push Plus below its target; **Council**
staying Max-exclusive, by contrast, is confirmed to be a pure product/
positioning choice — its simulated margin impact is negligible (within noise)
on both Plus and Max, so nothing about its cost requires gating it there.

Council and Deep Research both draw against the **same general credit pool**
described in §10.3/§10.4, not a separate dedicated allowance — the simulation
settles this by construction: every action type,
Council included, is costed and debited through the identical dual-window
token-bucket mechanism, and no scenario in the simulated results required
splitting it out.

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
The block is met only when starting something: work that has started runs to its
end and is charged afterwards, so a window can go below zero, and the time shown is
when the refill has covered that (`EULEN_BACKEND_ARCHITECTURE.md` §32.155, founder,
2026-12-29).
Attachments and text share one pool; web search draws a separate quota
(`AIMWARE_CONCEPT.md` §4.8.4) — the UI reflects two independent budgets, not one
combined bar, so a student who's out of web search but not out of messages isn't
told they're "out" when they aren't.

### 10.5 Overage credits

Purchasable when a hard block hits (`AIMWARE_CONCEPT.md` §4.8.3), same pattern as
Claude's own consumer overage model. Presented plainly at the moment of the block
(§10.4), never pre-sold or pushed proactively.

### 10.6 Institutional/bulk tier

Per the founder's decision (§5.9 has the full onboarding-flow detail). Recapped
here for the pricing/entitlement view specifically:

- A seat *is* an annual Plus, Pro or Max subscription — not a distinct institutional
  tier with its own feature set. Everything else in this document's entitlement
  matrix (§10.2) applies to an institutional student exactly as it does to anyone
  else on that tier.
- **Institutional payment failure, specifically.** If the institution's renewal
  lapses — non-renewal, contract expiry, a delayed or failed payment — the system
  first attempts to charge the affected student's own personal card if one is on
  file (§5.9's standing-fallback payment method); if none exists, the seat follows
  the exact same expiration handling as any other subscription lapse (§10.8's
  paused-and-resumable pattern) — there is no separate, bespoke
  institutional-access-revocation flow to design.
- **Volume discount, per seat count:** 10% at 10–49 seats, 20% at 50–199, 30% at
  200–499, and up to 35–40% negotiable on 500+ flagship/anchor deals
  (`AIMWARE_CONCEPT.md` §4.9.3; derivation in `EULEN_UNIT_ECONOMICS.md` §11.3).

### 10.7 Upgrade triggers

Right after a real win — a session that clearly worked, or a limit hit mid-genuine-
use — never at signup, never on a fixed timer (`CLAUDE.md` §6). The limit-exhaustion
moment (§10.4) already is that trigger; no separate, manufactured upgrade prompt is
needed on top of it.

### 10.8 Downgrade & payment failure

Per the founder's decision: **paused, resumable on re-upgrade — nothing is lost.**
Scheduled agent tasks (§7.4), in-flight deep research, and Council/study-group
access (§7.6, §7.7) all go dormant rather
than being deleted or becoming permanently inaccessible when a student drops from
a paid plan to Idle or a payment fails. Re-upgrading picks everything back up
exactly where it was. This is the most generous of the three options considered and
was chosen specifically to avoid punishing a lapsed card the same way as a
deliberate downgrade — the product doesn't need to distinguish the two cases,
because the same graceful pause serves both.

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

### 11.4 The weekly study recap — shareable

`CLAUDE.md` §5 technique #5 asks for a recurring, desirable, shareable artifact —
built to be worth having for its own sake first, with any share action layered on
top as a low-friction add-on, never the point of the feature. The founder has
approved adopting this as real scope: the **weekly study recap**.

**What's in it.** Everything in the recap is something that actually happened —
the same "never fabricate" line running through `EULEN_VOICE.md` §2.3, and
already governing the streak (§9.7), applies here without exception:

- **Streak status** — the current streak, and whether it held or grew that week.
- **What got covered** — which courses/topics the student's actual conversations
  touched that week, drawn from real thread activity, never a generic "keep
  studying" filler line.
- **What the student's agent tasks surfaced** (§7.4) — every task result that
  surfaced that week, whichever kind of task produced it, not recurring monitoring
  only (founder decision D18, 2026-12-10). Max only, since Plus and Pro don't have
  agent tasks to report on at all (see the tier reasoning below).
- **Notable milestones** — a real, checkable event: a first deep-research session
  (§6.3), a deadline-prep plan (§7.4, point 2) completed, a new memory-panel
  entry, and similar. Never an invented "insight" — only something the
  Dashboard's own data already shows happened.

If a week had nothing genuinely worth reporting, no recap generates for it. This
is the same principle §7.4 already commits recurring-monitoring tasks to —
**silence is the default, a result is the exception** — applied here instead of
manufacturing a hollow "quiet week!" notification just to keep the cadence
unbroken.

**Cadence.** Generated once a week, at the start of the week, summarizing the
seven days prior — a fixed, predictable cadence rather than a rolling "every 7
days since signup" window, so it reads as a natural weekly check-in rather than
an arbitrary per-user timer.

**Tier availability, and why.** Plus, Pro and Max, not Idle — the same logic
`AIMWARE_CONCEPT.md` §4.9.2 and this blueprint's own Dashboard widget table
(§4.4) already apply to every other Dashboard-adjacent feature: until there's a
real Dashboard and real accumulated usage history, there's nothing genuine to
summarize, and Idle has neither. This split wasn't separately specified by the
founder, so the reasoning is stated explicitly rather than assumed: the recap's
actual *content* varies between Plus or Pro and Max the same way the Dashboard's own
widget table already varies by tier — a Plus or Pro student's recap has streak, topics
covered, and milestones; a Max student's recap has all of that plus the
agent-task section, because only Max has agent tasks (§7.3)
generating that data in the first place. This isn't a new gating rule invented
for the recap — it falls directly out of what each tier already has to draw on.

**Sharing.** The full recap is always available to the student first, complete,
inside the Dashboard — never a teaser that requires sharing to unlock the rest of
it. This is `CLAUDE.md` §5 point 6's constraint applied directly: the recap is
the student's own earned result, and nothing about viewing it in full is ever
gated behind a share or invite action. A share action sits next to it — it
generates a plain, shareable card version of the same content, with nothing
added or dressed up for the shared version that isn't already in the recap the
student already has — and is purely optional, per point 5's "desirability
first, share prompt second." The card carries the week's dates and counts only: no
conversation title, no summary, no course and nothing a task found (founder,
2026-12-23).

**Earlier weeks.** Every past recap stays readable, complete, under the latest one
on the Dashboard (founder, 2026-12-23).

> **Your week, Feb 2–8** *(a Max-tier recap)*
>
> Nine days in a row now.
>
> You spent most of your time in Organic Chemistry this week, then Data
> Structures. Thermo didn't come up once — first week that's happened since you
> started.
>
> I checked in on Cell Bio like you asked. One thing worth flagging: a new
> lecture upload on enzyme kinetics went up since last week.
>
> That's everything real to report. See you next week.
>
> `[ Share ]`

**Surfacing.** The recap lands as a Dashboard widget (§4.4) and as a
notification (§9.6) — reusing the same two delivery mechanisms every other
Dashboard-adjacent feature already has, rather than inventing a third.

Carried in the entitlement matrix (§10.2) and the Dashboard widget table (§4.4).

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
improves with what setup (§5.3) learns, which is *why* its questions can honestly say
they make Eulen more useful, without disclosing the retrieval mechanism behind that claim.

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
honest about what's happening, not disguised as a longer thinking animation. **Per
the founder's decision: no estimate, ever** — "you're queued, I'll start as soon as
I can," with a visible status, never a number or a countdown attached. This is
never wrong, because it never claims anything specific — consistent with
`EULEN_VOICE.md` §2.3's "never fabricate" line applied to a moment (system load)
that's genuinely unpredictable to promise a time against.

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
§4.16.1) — every surface in §4 (Chat, Library, Writer, Dashboard, Council, Settings)
mirrors completely in Arabic, not just the running text. Authored Arabic UI strings are
formal MSA (`AIMWARE_VOICE.md` §5.7, unchanged); the model's own generated answers
mirror the student's spoken dialect (`AIMWARE_CONCEPT.md` §4.16.2) — two different
registers by design, not a bug to reconcile.

**Per the founder's decision: English and MSA are equal, not primary-and-
afterthought** (`EULEN_VOICE.md` §6, resolved). Every surface ships with the same
confidence, accuracy, polish, and functional completeness in both languages — no
surface is "good enough" in Arabic if it wouldn't be acceptable in English, and no
layout, interaction, or copy quality gap between the two is treated as tolerable
localization debt. Eulen's Arabic strings are translated accurately and
contextually against the English voice (`EULEN_VOICE.md` §1, §9), never literally,
choosing terminology a student would actually reach for over technically-correct
but stiff alternatives. This is a translation/localization discipline applied to
an already-decided character, not a second voice being independently invented.

### 12.7 Academic source infrastructure

Verified via `ACADEMIC_SOURCE_RESEARCH.md` — facts and founder decisions, not
new claims made here.

**Superseded [DECIDED — founder, 2026-09-18]: Elicit is removed as a dependency and
a candidate** (`EULEN_BACKEND_ARCHITECTURE.md` §10.8). It never answered the
Enterprise-plan enquiry and its remaining commercial plans do not meet Eulen's
production requirements. The verification below is kept as the historical record of
what was confirmed before that decision, not as a claim about current integration.

**Elicit's raw-retrieval path was verified real, not assumed, while it was still a
candidate.** Verified directly against Elicit's OpenAPI spec: `POST /search/papers`
and `POST /search/trials` returned only structured metadata and abstracts, with no
LLM-generated field in either schema — the abstract-only, never-full-text framing
this verification established outlived the vendor and still governs every academic
source's grounding UX (§6.2, `EULEN_BACKEND_ARCHITECTURE.md` §10.8).

**Source stack for MVP, per the founder's decision: free/open-access only.**
PubMed/PMC (Open Access subset), arXiv, Springer Nature's free tier, CrossRef and
DOAJ — all usable today with no licensing negotiation. Scopus,
IEEE Xplore, and ScienceDirect all require a paid/negotiated commercial license and
stay a named future option, not silently dropped, if broader journal coverage is
ever funded. **JSTOR is excluded outright, not deferred** — its terms explicitly
prohibit using its data "to build, train, fine-tune, or otherwise enhance the
output of any LLM," a hard legal blocker rather than a cost question. Semantic
Scholar carries a real access risk worth flagging to the backend team specifically:
it has stated it is not currently approving new third-party API keys.

**Source credibility, per the founder's decision: a heuristic proxy, not a paid
subscription or an accepted gap.** No free, API-accessible predatory-journal
blocklist exists anywhere (the original Beall's List is defunct; Cabells, the main
paid successor, has no confirmed API) — this is a verified gap, not a preference.
The credibility signal Eulen builds instead: DOAJ membership as a positive
legitimacy signal, Crossref's free Retraction Watch database for retraction
exclusion (both free, live APIs), and citation-count/recency re-ranking in the
style Consensus already validated (`CONSENSUS_RESEARCH.md`). Imperfect, but real
and free — the alternative (silence on credibility entirely) was explicitly not
chosen.

**Arabic-language academic sources: partially resolved 2026-08-21, narrowed 2026-09-30.**
The original finding — "no Arabic-language academic source with genuine public API
access was found" — proved too pessimistic as stated. Two sources already in the decided
stack expose free, key-less Arabic-language filtering: **DOAJ** (`bibjson.language:ar`,
624 journals / 227,968 articles) and **OpenAlex** (`filter=language:ar`, 822,171 works),
both verified by live API call. What remains unreachable is an Arabic-*specialist* index
— e-Marefa, Shamaa, Arcif — without a negotiated licence, the same class as
Scopus/IEEE/ScienceDirect. Both upstream language flags are noisy (OpenAlex auto-detects;
DOAJ reports the *journal's* language, not the article's), so Eulen resolves each
candidate's language from its own text and, since 2026-09-30, relabels rather than drops.
The authoritative record is `EULEN_BACKEND_ARCHITECTURE.md` §10.7.1 and §10.7.3.

---

## 13. Artifacts & Outputs

What Eulen can actually produce, in what format, and how that differs by surface —
a gap the blueprint's own self-audit found: nothing below invents a new capability,
it assembles and formats decisions already made elsewhere in this document plus a
handful the founder settled directly.

### 13.1 Output taxonomy

| Output | Produced by | Format / surface | Export |
|---|---|---|---|
| Grounded chat answer with inline citation | Chat (§6.2) | Inline in the conversation | N/A |
| Prose document | Writer (§4.3) | Document canvas | DOCX, PDF |
| Spreadsheet | Writer (§4.3, Plus+) | Spreadsheet sub-editor | CSV, XLSX |
| Slide deck | Writer (§4.3, Plus+) | Slide sub-editor | PDF, PPTX |
| Saved source / passage | Library (§4.2) | Library item | BibTeX, RIS |
| Deep research report | Chat, Deep Research (§6.3) | Structured report in-thread | DOCX, PDF |
| Study plan / practice questions | Agent tasks (§7.4) | Dashboard + notification | DOCX, PDF |
| Flashcards / quiz | Generated from the student's material, agent tasks (§7.4) | **A lightweight dedicated viewer** (§13.2) | CSV (question/answer pairs) |
| Recurring-monitoring digest | Agent tasks (§7.4) | Dashboard + notification | N/A (in-product only) |
| Weekly study recap | Retention (§11.4) | Dashboard + notification | Shareable card (§11.4) |
| Council deliberation + synthesis | Council (§7.6) | Answer in-thread, deliberation behind its trail | DOCX, PDF (synthesis only, by default) |
| Bibliography / citation list | Writer, Library | Compiled from any conversation or document | BibTeX, RIS |
| Diagram | Chat, Writer (§6.2) | Validated text specification the client renders | SVG, PNG; embedded in DOCX/PDF/PPTX |

### 13.2 Flashcards and quizzes — dedicated viewer

Per the founder's decision: flashcards and practice-question sets get **a
lightweight, purpose-built review surface** — flip/reveal for flashcards,
multiple-choice or short-answer interaction for quizzes — living inside Library or
Writer, not rendered as plain chat text. This is what makes them actually function
as a study tool (something to revisit, not a wall of text scrolled past once),
consistent with how this audience actually uses flashcards.

### 13.3 Export, per the founder's decision: full parity, every tier

DOCX/PDF for documents, CSV/XLSX for tables and spreadsheets, PPTX for slides,
BibTeX/RIS for citations — available identically across Idle, Plus, Pro, and Max, not
tier-gated. This matches the baseline every competitor researched ships and
directly answers the "you own your work" expectation the competitive research
flagged as a real trust requirement for academic users (Perplexity's Pages was
criticized for exactly the opposite).

---

## 14. Deferred Items — and Where Each Resolved

Nothing above silently closed one of these. Listed so a backend or design team
doesn't mistake "this document didn't mention it" for "this document decided it" —
each row records how the item was subsequently resolved, or why it stays out of scope:

| Item | Where it's tracked | What this blueprint does instead |
|---|---|---|
| ~~Attachment type allowlist, literal list~~ | **Resolved** — the day-one list is set (`EULEN_BACKEND_ARCHITECTURE.md` §7.6, founder 2026-08-21) and served by `GET /v1/capabilities/attachments` | Superseded — fixes the UX consequence (§6.4): no rejected-type failure state to design around |
| Eulen's own visual identity (color, type, component system) | Not addressed in any governing document yet | Out of this blueprint's scope entirely — this is product/UX, not visual design; a separate workstream, the way `AIMWARE_VISUAL.md` was for Track A |
| ~~Study-group permission model, invite mechanism, usage-window pooling~~ | §7.7 | **Resolved** — backend architecture §16.5 and §32.55 (A4, closed 2026-09-29): per-participant usage, never pooled; owner/contributor/reader; single-use expiring invites |
| ~~University/major-change memory handling (blend vs. archive)~~ | §5.10 | **Resolved 2026-09-29** — kept distinguishable, never blended; `EULEN_BACKEND_ARCHITECTURE.md` §11.7, §32.46 |
| ~~Alternate-modality outputs (podcast-style audio summaries, generated diagrams/visuals)~~ | **Resolved 2026-08-21** — `EULEN_BACKEND_ARCHITECTURE.md` §16.4.1, §32.70 | **Diagrams in scope, generated as validated code and rendered client-side; audio summaries out of MVP scope**, named explicitly |

---

## 15. Summary — the blueprint at a glance

- **Identity:** a study assistant built around one specific student's actual
  coursework, not a general research tool adapted for students.
- **Voice:** Eulen, a real character (`EULEN_VOICE.md`) — precise like Elicit, quietly
  credible like Anara, first-person, its own thing entirely.
- **Shape:** a full workspace — Chat (with, on Max, Council as one of its modes),
  Library, Writer and Dashboard — not a single chat window.
- **Trust mechanism:** every grounded claim shows its source, inline, checkable,
  always; the academic source stack's raw-retrieval path is verified real, not
  assumed (§12.7).
- **Escalation:** deep research is offered — auto-suggested or manually triggered,
  never sprung or hidden.
- **Deliberation:** Council (Max) makes Eulen's own reasoning process visible by
  design, in the conversation, with its own reasoning-temperature control.
- **Memory:** visible, editable, the primary vehicle for warmth.
- **Outputs:** full export parity (DOCX/PDF/CSV/XLSX/PPTX/BibTeX/RIS) across every
  tier, plus a dedicated flashcard/quiz viewer and reference-manager import.
- **Money:** three flat tiers, annual or monthly, disclosed limits, upgrade prompts
  only after a real win; a downgrade or failed payment pauses entitlements rather
  than deleting anything.
- **Retention:** an honest streak, real memory, a weekly recap, genuine agent tasks
  doing background work — no manufactured pressure anywhere in the loop.
- **Scope, deliberately held:** no plagiarism-evasion tooling, no systematic-review
  workflows, no journal auto-formatting, no exam-topic prediction — all explicitly
  considered and explicitly declined, not silently absent.
- **Nothing here closed a backend decision** — the items §14 once deferred were
  resolved by founder decision and are recorded there (§14); current open items are the
  `EULEN_BACKEND_ARCHITECTURE.md` §33 register.
