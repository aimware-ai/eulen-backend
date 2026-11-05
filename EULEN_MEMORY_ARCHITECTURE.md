# Eulen — Memory Architecture Recommendation

**Status:** Founder-confirmed, `[DECIDED]`. This is the persistence mechanism for
`AIMWARE_CONCEPT.md` §4.5.3's contextual memory layer.
**Revisitable on proven benefit, by Founder decision (clarification of 2026-10-20).** The decision and everything below stand as written until the Founder decides
otherwise; §2's non-adoption of third-party memory systems and frameworks, and its "no new
infrastructure", are a trade-off weighed against demonstrated benefit to Eulen, not a bar.
**Built from:** five independent research passes — a general best-practices survey
(`MEMORY_BEST_PRACTICES_RESEARCH.md`) and four objective technical evaluations
of `TencentCloud/TencentDB-Agent-Memory`, vLLM, LangChain, and LlamaIndex (each in
`docs/evaluations/memory/MEMORY_EVAL_*.md`). Read those for full citations; this document synthesizes
their converged findings into one proposal.

---

## 1. The headline finding: five independent efforts converged on the same shape

None of these agents saw each other's work. All five landed on the same answer
from different angles:

- **The best-practices survey**, from first principles across MemGPT/Letta, Mem0,
  Zep/Graphiti, Anthropic's memory tool, and ChatGPT's saved memories: *structured,
  discrete facts as the primary store, with vector embeddings as a secondary
  ranking aid* — because no production system that exposes memory for user editing
  represents it as raw embeddings, and a continuous similarity space has no
  natural unit to enumerate as "the 8 things I remember about you."
- **The TencentDB-Agent-Memory evaluation**, from reading actual source code: the
  one part of that project genuinely worth borrowing is its L1 "atomic fact" layer
  — real, individually addressable, editable, deletable rows with an `id`,
  `content`, `type`, and `version`. Its coarser L2/L3 layers (whole-document
  overwrite only) are explicitly a *worse* fit for the editable-panel requirement.
- **The LangChain evaluation**: LangChain's own classic Memory classes are already
  deprecated. The one component worth reusing as a *pattern* — LangMem's
  "Profile" — is described in LangChain's own docs as "easy to present to a user
  for manual editing." Same conclusion, arrived at independently.
- **The LlamaIndex evaluation**, again from reading actual source: its
  `FactExtractionMemoryBlock` does extract discrete, human-readable facts — but
  fails the requirement anyway, because the underlying data structure is a plain
  string list with no per-fact ID or CRUD method. This is direct, code-level
  confirmation that *extracting* discrete facts isn't sufficient — the storage
  layer has to support individual addressing, which none of the three evaluated
  frameworks provide out of the box.
- **The vLLM evaluation**: correctly found this to be a different problem
  entirely (inference serving, not memory) — its only tangential connection,
  prefix-caching, is opaque and non-editable, confirming by contrast what the
  other four found by direct evidence.

## 2. Recommendation: build bespoke, on the stack Eulen already has

**Do not adopt TencentDB-Agent-Memory, LangChain/LangGraph/LangMem, or LlamaIndex
as a direct dependency for Eulen's memory layer.** All three carry real, specific
costs the research surfaced — TencentDB's production mode requires Tencent Cloud's
proprietary TCVDB/COS (real lock-in against Eulen's committed
stack) and is a 15-day-old architecture that already
needed two bug-fix patches for memory-loss and empty-retrieval issues; LangGraph
would pull Eulen's clean, bespoke academic-rung routing logic toward a graph-execution
model it doesn't need; LlamaIndex has visibly pivoted away from being primarily a
retrieval/memory library. None of the three has a data model that satisfies the
editable-panel requirement without still being built by Eulen's own team on top.

*Revisitable on proven benefit, by Founder decision (clarification of 2026-10-20).* The recommendation above stands until then. A system named or
not named here (LangChain/LangGraph/LangMem, LlamaIndex, TencentDB-Agent-Memory, or a memory server
such as Hindsight) may be evaluated self-hosted, or its ideas reimplemented natively on Postgres.

**Build a bespoke memory layer directly on Postgres — no new
infrastructure.** Concretely:

### 2.1 Storage: one table, on the database Eulen already has

```
user_memories
  id              uuid, primary key
  user_id         uuid, references the student's account
  content         text            -- one plain-language fact, e.g.
                                   -- "Studying Mechanical Engineering at JUST, third year"
  category        enum            -- 'preference' | 'profile_fact' | 'safety_sensitive'
                                   -- the precedence field — see §2.4
  source_turn_id  uuid, nullable  -- provenance: which conversation turn produced this
  status          enum            -- 'active' | 'superseded'
  university_id   uuid, nullable  -- the university this fact depends on; null = none
  major_id        uuid, nullable  -- the major this fact depends on; null = none
  edited_by_student_at timestamptz, nullable
                                  -- when the student last corrected or re-tied it
  embedding       vector(N)       -- pgvector, generated from `content`; secondary
                                   -- index only, never the primary record of truth
  created_at      timestamptz
  updated_at      timestamptz
```

*`university_id` and `major_id` were added on 2026-09-29 (`EULEN_BACKEND_ARCHITECTURE.md`
§11.7, §32.46), resolving the one thing this document did not settle: what happens to a
student's facts when they change university or major. A fact applies only while the
student's profile still names the university and major it depends on — computed when it is
read, so a change writes nothing and changing back restores everything. Null on an axis
means the fact does not depend on it, so every fact written before the columns existed,
and every preference, behaves exactly as this document describes.
`edited_by_student_at` was added the same day with the per-user ceiling's resolution
(`EULEN_BACKEND_ARCHITECTURE.md` §11.5, §32.77): the ceiling is enforced where a fact is
written, refuses a student's own entry, and lets the extraction judge give up only a fact
the system wrote and the student never touched.*

The host Postgres already ships pgvector natively — this requires zero new database
technology, no new deployment target, no new service to operate. This is the
single biggest practical advantage over every evaluated alternative, each of
which is either a separate service (TencentDB) or a library pulling in its own
abstractions on top of stores Eulen would still have to provision (LangChain,
LlamaIndex).

### 2.2 The memory panel is a direct read/write against this table

`EULEN_UX_BLUEPRINT.md` §6.6's "visible, editable, first-person" panel is
`SELECT * FROM user_memories WHERE user_id = ? AND status = 'active'`, rendered
as a list; edit is `UPDATE ... SET content = ?`; delete is a real
`DELETE FROM user_memories WHERE id = ?` — never a soft flag, when it's the
student pressing the button. This is the plain relational-CRUD work
`AIMWARE_CONCEPT.md` §4.13's "production-grade, dependency-first... excluding
manual sloppy work" standard already favors writing directly over importing a
framework for, and it is exactly what all three evaluated frameworks turned out
to lack anyway.

### 2.3 Lifecycle: LLM-mediated ADD/UPDATE/DELETE/NOOP, run asynchronously

After a turn completes (never blocking the response — Mem0's own production
pipeline runs this step asynchronously, and the measured latency gap supports why:
single-digit-millisecond vector lookups vs. low-single-digit-second full
extraction pipelines), an LLM call compares any candidate new fact against
existing similar memories and chooses one of four operations — add it, merge it
into an existing fact, mark an existing fact superseded, or do nothing. A
**user-initiated** delete from the panel is always a real, immediate delete,
regardless of this internal lifecycle. A **system-initiated** staleness
resolution marks the old row `status = 'superseded'` rather than deleting it —
preserving an audit trail for exactly the kind of question a student might later
raise ("why does it think I'm still in my old major") — the same instinct this
codebase already applies to legal-page version history. `superseded` means the
fact stopped being true; a fact that is still true but belongs to a university
or major the student has since left is not superseded, it is simply not applied
(§2.1's anchors).

### 2.4 Precedence: the gap every evaluated system shares, and how Eulen closes it

No system researched — not Mem0, not Zep, not TencentDB, not LangChain, not
LlamaIndex — encodes `AIMWARE_CONCEPT.md` §4.5.1's precedence rule (safety
guardrails, then stored preference, then default behavior). They all treat
conflict resolution as a factual-consistency problem, not a policy-precedence
one. Eulen's schema closes this gap directly: the `category` field above is
checked deterministically at the point memory is *applied* to a turn — a
`safety_sensitive`-tagged row (should one ever exist) can never override a
guardrail, independent of how the extraction step itself reasoned about the
content. This is Eulen-specific work no adopted library would have done anyway.

### 2.5 Retrieval: bounded, ranked, never bulk-included

Per turn, memory retrieval is a capped top-k selection — hybrid keyword+vector
ranking (the production default the research converged on), weighted by
recency/relevance the way the original Generative Agents formula and every
production successor since have converged on — never "inject everything stored
about this student." This is what lets memory compete correctly inside the one
shared, dynamically-budgeted context window `AIMWARE_CONCEPT.md` §4.2.3 already
mandates, alongside system prompt, user prompt, RAG passages, and history.

### 2.6 Reliability: async writes, graceful read degradation

Writes happen after the turn, off the response's critical path. On the read
side — no source in any of the five research passes found an explicit
"memory store is down" policy anywhere, so this is Eulen's own synthesis,
applying the concept doc's own committed philosophy elsewhere: a memory-store
timeout should degrade a turn to "answer without injected memory," never fail
the turn outright — the same "queue, never hard-fail" instinct
`AIMWARE_CONCEPT.md` §4.14 already applies to inference saturation.

### 2.7 Security: the write path is a boundary, not just a retrieval concern

Persistent memory is a documented, distinct attack surface — "memory poisoning"
produces slow behavioral drift rather than the immediate anomalies single-turn
prompt injection causes, and existing prompt-injection defenses don't fully
cover it. Whatever ships, the write/consolidation step needs to be treated as
explicit MVP security scope under `AIMWARE_CONCEPT.md` §4.15, not assumed safe
because it's "just memory."

### 2.8 Tinybird's role: an audit log, not the live store

Tinybird is already committed for the knowledge-base layer and is architecturally
suited to append-only event ingestion, not frequent single-row updates. Its
natural role here is a **memory event log** (fact created/edited/deleted,
timestamped) feeding the same kind of internal reporting the rest of the platform
already does — not the live table the panel reads and writes against. This keeps
Postgres and Tinybird doing exactly the jobs they already do elsewhere in this
architecture.

## 3. What this resolves, and what's still genuinely open

This proposal answers `AIMWARE_CONCEPT.md` §4.5.3's "embedding store, structured
extraction, or hybrid" question: **structured-primary, vector-secondary hybrid**,
on Postgres, with the lifecycle/precedence/reliability design above. What it does
**not** resolve, and shouldn't be assumed by anyone reading this later: the exact
embedding model/dimensionality, the specific relevance-scoring weights, numeric
caps on stored-fact count per user, and the exact extraction-prompt design — all
genuine implementation-phase engineering work, not further product decisions.

*Settled 2026-10-03 by B6 on §10.13's memory arm (`EULEN_BACKEND_ARCHITECTURE.md` §11.5's
table and §32.79; the record is `eval/launch/memory_parameters.json`).* Two of the
outcomes were founder decisions on the measurement's escalations: the embedding model
changed for memory and the corpus together, and a fact that says how every answer should
be shaped is now always included rather than ranked, with a `standing` column and an
`embedding_model` column added to the table in §2.1. A fact stating where or what the
student studies retires by context rather than by the judge's inference: it is tied at
write to the university or major its words name, and set aside when the student moves
(B6 D11, 2026-10-04).
