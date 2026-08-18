# Persistent Memory Architecture — Best-Practices Research

**Status:** Source-verified pattern-level research, written to inform the Track B
(Eulen) contextual memory layer described in `AIMWARE_CONCEPT.md` §4.5.3 (persist and
retrieve long-term user facts, cross-conversation history, and platform consistency
signal) and the visible/editable memory-panel requirement in `EULEN_UX_BLUEPRINT.md`
§6.6. Per §4.5.3, the persistence mechanism is explicitly **[OPEN]** — this document
does not choose one. It surveys published research and production engineering
practice and closes with a general architectural-shape synthesis for the concrete
mechanism decision to be made against.

**Method:** All claims below are sourced via `WebSearch`/`WebFetch` against papers
(arXiv, ACM), official product/API documentation, and engineering blog posts. No live
interactive browser automation was used; all research was stateless. Every factual
claim is marked **Observed** (directly sourced, cited) or **Inference** (this
document's own reasoning applying a sourced fact to Eulen's specific constraints) —
never presented as fact without a citation. Where a fetched summary produced numbers
that could not be corroborated against a primary or independently-authored secondary
source, that is flagged explicitly as **unverified/possibly unreliable** rather than
silently included as fact. This document does not make an architecture decision — per
`AIMWARE_CONCEPT.md`'s tag discipline, it surfaces evidence and options for the
founders' and engineering team's use.

---

## Part 1 — Architectural patterns

### 1.1 The memory hierarchy: short-term / working / long-term

**Observed.** MemGPT (now commercialized as Letta) frames LLM memory explicitly as an
operating-system paging problem: a small, fast "main context" (analogous to RAM) that
lives inside the model's actual context window, and a larger, slower "external
context" (analogous to disk) that must be paged in and out
([MemGPT: Towards LLMs as Operating Systems, arXiv:2310.08560](https://arxiv.org/abs/2310.08560);
[ar5iv full text](https://ar5iv.labs.arxiv.org/html/2310.08560)). The system exposes
this to the model as explicit function calls rather than hiding it: `core_memory_append`
and `core_memory_replace` edit the always-visible in-context block; `archival_memory_insert`
and `archival_memory_search` write to and query a persistent, semantically searchable
store outside the context window; `conversation_search` queries a separate recall store
of past message history (ar5iv full text, above).

**Observed — concrete eviction mechanics.** When the context window fills, MemGPT runs
a two-stage process: at roughly 70% capacity, a system-level warning is injected giving
the model a chance to proactively save anything important via its memory functions;
at 100% capacity, forced eviction removes a configured fraction of messages (the paper
gives 50% as an example), generates a new recursive summary combining the prior summary
with the evicted content, and moves the raw evicted messages into recall storage where
they remain searchable but out of the active context (ar5iv full text, above).

**Observed — the successor product's terminology.** Letta (MemGPT's production
successor) renames "core"/"archival" into **memory blocks** (labeled, structured text
segments pinned to context, each with a `label` and `value`, editable by the agent and
shareable between agents — commonly a `persona` block and a `human` block describing
the user) and **archival memory** (a semantically searchable database for facts that
cannot be pinned to context and must be queried on demand)
([Letta Docs — Core memory](https://docs.letta.com/guides/ade/core-memory/);
[Letta Docs — Archival memory](https://docs.letta.com/guides/core-concepts/memory/archival-memory);
[Letta blog — Agent Memory](https://www.letta.com/blog/agent-memory/)).

**Inference.** This three-tier shape — a small always-in-context pinned block, a larger
queryable long-term store, and a raw conversational log kept for retrieval but not
default inclusion — recurs across every system surveyed in this document under
different names (Letta's blocks/archival/recall; LangGraph's semantic/episodic;
Zep's episode/semantic-entity subgraphs; Anthropic's `/memories` files plus
server-side conversation compaction, §1.2 below). It is a convergent pattern, not one
vendor's idiosyncrasy.

### 1.2 Structured facts vs. dense vector embeddings vs. hybrid

**Observed — Anthropic's memory tool is file-based, not embedding-based.** Anthropic's
production `memory` tool (`memory_20250818`, generally available on the Messages API
for Claude 4+ models) stores memory as a directory of discrete files under `/memories`
that the model creates, reads, edits (`str_replace`, `insert`), renames, and deletes via
explicit tool calls — there is no vector index in the tool's own design; retrieval is
the model choosing to `view` a file it already knows exists, not nearest-neighbor
search ([Claude Docs — Memory tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool)).
Anthropic states the design goal directly: *"Memory supports just-in-time context
retrieval. Rather than loading all relevant information up front, an agent records
what it learns in memory files and reads them back on demand"* (same source). The tool
is explicitly client-side — *"The memory tool operates client-side: Claude requests
file operations, and your application executes them. You control where and how the
data is stored through your own infrastructure"* (same source) — meaning Anthropic
prescribes the interaction contract, not the storage engine.

**Observed — Mem0 is fact-extraction-first, with an optional graph layer, not
raw-embedding-first.** Mem0's architecture "dynamically extracts, consolidates, and
retrieves salient information from ongoing conversations" rather than embedding raw
dialogue turns directly
([Mem0: Building Production-Ready AI Agents with Scalable Long-Term Memory,
arXiv:2504.19413](https://arxiv.org/abs/2504.19413)). A two-phase pipeline runs: an
**extraction phase** where an LLM reads a rolling window of recent messages plus an
asynchronously-maintained conversation summary and proposes candidate facts; and an
**update phase** where each candidate is compared by vector similarity against existing
stored memories, and an LLM chooses one of four operations —
**ADD** (genuinely new), **UPDATE** (augment an existing memory, e.g. "User likes to
play cricket" → "Loves to play cricket with friends"), **DELETE** (remove a memory
contradicted by new information), or **NOOP** (already known / irrelevant)
([Mem0 architecture breakdown](https://memo.d.foundation/breakdown/mem0);
independently corroborated at
[awesome-agent-memory/mem0-paper.md](https://github.com/Snseam/awesome-agent-memory/blob/main/papers/mem0-paper.md)).
A separate **graph variant (Mem0g)** converts facts into entity-relation-entity
triples in a graph database (Neo4j in the reference implementation) and, on conflict,
marks the superseded relationship invalid rather than deleting it, to preserve
temporal history — described as improving multi-hop/temporal reasoning at added
latency cost (same two sources).

**Observed — quantified tradeoff, base vs. graph variant, on the LOCOMO benchmark.**
Per the independently-authored breakdown corroborating the arXiv paper's own reported
numbers: base Mem0 scored 67.13 (single-hop) / 51.15 (multi-hop) LLM-as-judge, used
~1.7K tokens per conversation versus ~26K for full-context replay (a ~20× reduction),
and had P95 latency of 1.44s; the graph variant (Mem0g) improved temporal reasoning to
58.13 but raised P95 latency to 2.59s. Full-context (no memory system, just replaying
the whole conversation) still scored highest overall (72.90) — memory systems trade
some ceiling accuracy for the latency/cost that makes a real-time product possible
([awesome-agent-memory/mem0-paper.md](https://github.com/Snseam/awesome-agent-memory/blob/main/papers/mem0-paper.md)).
The paper's own headline claims — 26% relative improvement over a full-context OpenAI
baseline in one evaluation setup, 91% p95 latency reduction, >90% token cost savings —
are reported consistently across the paper abstract and multiple independent summaries
([Hugging Face paper page](https://huggingface.co/papers/2504.19413);
[Mem0 blog](https://mem0.ai/blog/long-term-memory-ai-agents)).

**Unverified/possibly unreliable — flagged, not used as fact.** A WebFetch summary of
Mem0's own blog post returned very specific numbers — a 0.85 cosine-similarity merge
threshold, a 0.9 deduplication threshold, "60% storage reduction / 22% retrieval
precision gain," and per-memory-type retrieval weights of semantic:0.6/episodic:0.3/
procedural:0.1 — that do not appear in the arXiv paper, the Hugging Face paper page, or
either independent architecture breakdown consulted. These figures are not used
anywhere in the synthesis below; they are noted here only so a future reader does not
mistake them for confirmed fact if re-encountered. **This is exactly the kind of
plausible-but-unsourced specificity `AIMWARE_CONCEPT.md`'s evidence discipline exists
to catch.**

**Observed — Zep/Graphiti is graph-first, explicitly modeling episodic vs. semantic
memory.** Zep's memory layer is built on **Graphiti**, "a temporally-aware knowledge
graph engine that dynamically synthesizes both unstructured conversational data and
structured business data while maintaining historical relationships"
([Zep: A Temporal Knowledge Graph Architecture for Agent Memory,
arXiv:2501.13956](https://arxiv.org/abs/2501.13956)). The graph is organized as three
hierarchical subgraphs — an **episode subgraph** (raw conversational/business input,
formatted as messages/text/JSON), a **semantic entity subgraph** (extracted entities
and their relationships), and a **community subgraph** — a structure the researchers
describe as mirroring cognitive science's episodic/semantic memory distinction
([Zep architecture summary](https://www.emergentmind.com/topics/zep-a-temporal-knowledge-graph-architecture);
[What Is a Temporal Knowledge Graph? — Zep](https://www.getzep.com/ai-agents/temporal-knowledge-graph/)).
On the Deep Memory Retrieval (DMR) benchmark, Zep reports 94.8% accuracy versus
MemGPT's 93.4%; on LongMemEval, up to 18.5% accuracy improvement and 90% lower response
latency versus the compared baseline (same sources; exact baseline conditions not
independently re-verified beyond these secondary summaries — the primary arXiv PDF's
full evaluation section was not directly extractable during this research pass).

**Observed — LangGraph/LangMem's explicit three-way memory taxonomy.** LangChain's
LangMem SDK, built for LangGraph agents, names three memory types directly against
cognitive-science terms: **semantic memory** (structured factual knowledge — user
attributes, preferences, domain facts), **episodic memory** (timestamped records of
specific past events/interactions and their outcomes), and **procedural memory**
(learned behavioral patterns, typically instantiated as system-prompt/instruction
material) ([Agentic Memory: Types, Management Strategies, and LangGraph Implementation
— Patronus AI](https://www.patronus.ai/ai-agent-development/agentic-memory);
[Long-term Memory in LLM Applications — LangMem conceptual guide](https://langchain-ai.github.io/langmem/concepts/conceptual_guide/)).

**Observed — the foundational academic precedent: the "memory stream."** Park et al.'s
*Generative Agents* paper (the most-cited origin point for LLM agent memory design,
ACM UIST 2023) introduced a **memory stream** of natural-language observation records,
retrieved via a scoring function combining three factors, and periodically synthesized
into higher-level **reflections**
([Generative Agents: Interactive Simulacra of Human Behavior,
arXiv:2304.03442](https://arxiv.org/abs/2304.03442)). The retrieval score, from the
paper's §4.1, is:

```
score = α_recency · recency + α_importance · importance + α_relevance · relevance
```

with all three components min-max normalized to [0,1], all three α weights set to 1 in
the reference implementation, and an exponential recency decay factor of 0.995 per
simulated hour since last retrieval
([ar5iv full text of arXiv:2304.03442](https://ar5iv.labs.arxiv.org/html/2304.03442)).
**Reflections** (§4.2) are generated when the summed importance score of the most
recent observations exceeds a threshold (150 in the paper's implementation — roughly
two or three times per simulated day): the model is queried with the 100 most recent
records to surface salient questions, those questions become retrieval queries over the
memory stream, and the model extracts cited insights that are stored back into the
stream as a new node one level up — forming, over time, "trees of reflections" with
raw observations as leaves (same source). This importance-weighted, periodically-
consolidating design is the direct conceptual ancestor of Mem0's "salient extraction,"
MemGPT's recursive summarization, and Zep's community-subgraph synthesis; none of the
production systems surveyed invented consolidation from scratch — they are all
production hardenings of this 2023 research pattern.

### 1.3 Consolidation and forgetting, in production practice

**Observed.** Two independent production mechanisms for keeping a memory store from
growing unboundedly recur across the systems above: (1) **similarity-triggered merge/
dedup at write time** — Mem0's UPDATE operation folding a new, more specific statement
into an existing memory rather than storing a duplicate (§1.2); and (2) **explicit
staleness-based deletion at read time** — Anthropic's own operational guidance for the
memory tool states plainly: *"Periodically delete memory files that haven't been
accessed in a long time"* under a section titled "Memory expiration"
([Claude Docs — Memory tool, Security considerations](https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool)).
Neither mechanism is automatic in any surveyed system — all require the owning
application to define the merge/expiry policy; none of the papers or docs reviewed
describe an unsupervised, fully automatic forgetting curve running in production
without an explicit trigger (similarity threshold, access-recency threshold, or
periodic reflection-style batch job).

---

## Part 2 — Storage strategies and Eulen-stack fit

### 2.1 The three storage shapes in production use

**Observed — vector stores.** pgvector (the Postgres extension Supabase ships natively)
supports two index types: HNSW and IVFFlat. Current production guidance is unambiguous
that HNSW is the default choice for anything user-facing: it needs no separate training
pass and degrades more gracefully as data changes, whereas IVFFlat requires periodic
retraining and has worse recall at higher dimensionality
([Vector Search with pgvector — datasops](https://www.datasops.com/blog/pgvector-semantic-search)).
Reported production numbers: sub-10ms p95 query latency is achievable up to roughly
5 million vectors on a standard Supabase Pro instance, and up to 10M+ vectors with a
dedicated, correctly-sized instance; HNSW's memory overhead runs roughly 2–3× the raw
vector size (a 1M-vector, 768-dimension index consumes roughly 2.5GB), so the index
must fit in memory to hit these latencies
([Supabase Vector Database Architecture — Markaicode](https://markaicode.com/architecture/vector-database-architecture-with-supabase/)).
Production guidance for a Supabase-hosted vector workload specifically recommends: a
dedicated Postgres instance (or read replica) isolated from transactional query
traffic, PgBouncer in transaction mode to absorb connection bursts from AI-client
traffic, and an async write queue so index maintenance never blocks the request path
(same source; also [Supabase's own "Going to Production" guide](https://supabase.com/docs/guides/ai/going-to-prod)).

**Observed — structured/relational stores.** Every system surveyed that exposes memory
to an end user as something inspectable — Mem0's extracted-fact JSON objects, Letta's
labeled memory blocks, Anthropic's discrete `/memories` files, ChatGPT's "saved
memories" list (§6.1 below) — represents memory as **discrete, independently-addressable
records**, not as an undifferentiated blob. A relational table (one row per fact, with
a user ID, a plain-language statement, a category/type, a source/provenance reference,
and created/updated timestamps) is architecturally the same shape as all of these.

**Observed — graph stores.** Zep/Graphiti and Mem0g both use a property graph
(Neo4j in Mem0g's reference implementation) to represent facts as entity-relation-entity
triples, enabling multi-hop reasoning ("what does the platform know about how X relates
to Y") that a flat table or a vector store cannot answer directly (§1.2 above). Current
market-adoption data puts this pattern well behind vector-only RAG: *"fewer than 15% of
enterprises have deployed graph-based retrieval in production as of 2025,"* and building
a usable knowledge graph is characterized as "weeks to months of ontology work" against
"days" to stand up a vector pipeline
([Vector DB vs Knowledge Graph in 2026 — FutureAGI](https://futureagi.com/blog/vector-databases-knowledge-graphs-rag-2025/)).
Head-to-head research found neither approach strictly dominates: vector retrieval wins
on single-hop, detail-oriented questions; graph retrieval wins on multi-hop and
"global sensemaking" questions (same source).

**Observed — the emerging default is hybrid, not a single storage shape.**
*"Most 2026 production RAG stacks combine both, using a vector database for recall and
a graph index for structured reasoning"* (same source). Mem0 itself ships base
(fact-store) and graph variants as configuration choices on the same product, not
competing products (§1.2). Zep's own subgraph design embeds a vector-searchable entity
layer *inside* a graph structure rather than choosing one over the other
([Zep architecture, arXiv:2501.13956](https://arxiv.org/abs/2501.13956)).

### 2.2 Fit against Eulen's already-committed stack

**Observed (from `AIMWARE_CONCEPT.md` §4.4.3).** Supabase + Tinybird are already
committed as the data layer for the separate RAG/knowledge-base component, and RunPod
for inference; no vector or graph database beyond that is yet chosen for memory
specifically. **This document does not resolve that gap — it is exactly the [OPEN]
item this research feeds.**

**Inference.** Supabase's native pgvector support means a structured-fact-table-plus-
embeddings design does not require a new infrastructure dependency — it is an
extension already available on the same Postgres instance the rest of the platform
uses, consistent with the production guidance above (dedicated instance/read-replica
sizing still applies once memory read volume is material). This is a meaningful
practical advantage over introducing a dedicated graph database (Neo4j or similar)
purely for the memory layer, which would be new infrastructure, a new operational
surface, and — per the adoption data above — a materially larger build effort than a
relational-plus-vector design, for a benefit (multi-hop relational reasoning over
memory) whose value for Eulen's stated requirements (§4.5.3: user facts, cross-
conversation history, platform-consistency signal) is not established by the concept
document. Nothing in `AIMWARE_CONCEPT.md` §4.5.3 asks for multi-hop relational
reasoning over memory specifically — the graph layer's strongest documented advantage
in the literature above is not a requirement Eulen has actually stated. Whether that
remains true as the product matures is exactly the kind of judgment call the [OPEN]
tag exists to leave to the backend design phase, not to this document.

**Observed, and directly relevant to a stack question the concept document does not
address.** Tinybird is built on ClickHouse and is optimized for append-only,
high-throughput event ingestion feeding real-time analytical queries — its documented
production use cases are dashboards, change-data-capture, fraud-style sliding-window
aggregation, and similar patterns, with one cited production example processing
100TB/month at 62ms p90 query latency *without caching*
([Tinybird — ClickHouse real-time analytics](https://www.tinybird.co/blog/clickhouse-real-time-analytics);
[Tinybird — how to build real-time APIs with ClickHouse](https://www.tinybird.co/blog/build-real-time-apis-clickhouse-tinybird)).
**Inference.** This is an event-log shape, not a per-user mutable-record shape — ideal
for an *episodic audit trail* of memory events (fact created, fact edited, fact
deleted, with timestamps, feeding the same kind of internal reporting Track A's
`AIMWARE_CONCEPT.md` §3 analytics layer already does for other product signals) but a
poor fit for being the live, editable, point-update store the UX panel needs to read
and write against on every settings interaction — ClickHouse-family engines are not
optimized for the frequent single-row UPDATE/DELETE pattern a "click to edit one memory"
interaction implies. This is a structural observation about the storage engines
involved, not a recommendation to adopt any specific product.

---

## Part 3 — Retrieval, relevance, and the shared token budget

### 3.1 Hybrid retrieval as the production default

**Observed.** Current production guidance for retrieval generally (not memory-specific)
converges on combining sparse keyword search (BM25 — strong on exact terms, product
codes, named entities) with dense vector search (strong on paraphrase/conceptual
matches) via **Reciprocal Rank Fusion (RRF)** — a rank-only fusion method chosen
specifically because it avoids the score-normalization problems of naively weighting
raw similarity scores against BM25 scores, which live on incomparable scales
([Hybrid Search: BM25, Vector & Reranking Reference — Digital Applied](https://www.digitalapplied.com/blog/hybrid-search-bm25-vector-reranking-reference-2026)).
One cited figure: hybrid search with RRF fusion reaches roughly 91% recall@10 without
score-normalization complexity (same source). A cross-encoder reranker applied *after*
fusion is described as the single largest additional precision gain, on the explicit
principle that reranking can only reorder what retrieval already surfaced — recall must
come before precision (same source). Mem0's own retrieval pipeline is described as
multi-signal: *"semantic, BM25 keyword, and entity matching"* combined at query time
([Mem0 architecture search summary](https://mem0.ai/blog/long-term-memory-ai-agents) —
this specific claim, unlike the flagged numeric thresholds in §1.2, is corroborated by
the arXiv paper's own description of the system as using multiple signal types, though
the paper does not spell out an RRF-equivalent fusion formula in the sections reviewed).

### 3.2 Recency and importance weighting

**Observed.** The Generative Agents scoring formula (§1.2 above) — recency, importance,
relevance, each normalized and summed — is the most concretely specified relevance
formula found in this research, and remains the most-cited reference point for
"how should stored memories be ranked for injection," even three years after
publication, per its continued citation across the newer papers surfaced in this
research (e.g., [Belief Memory, arXiv:2605.05583](https://arxiv.org/pdf/2605.05583);
[TRUSTMEM, arXiv:2606.25161](https://arxiv.org/pdf/2606.25161), both citing the original
paper's retrieval design as a baseline comparison point in 2026 work).

### 3.3 Fitting retrieval into a shared, dynamic token budget

**Observed.** Two independent, complementary mechanisms address this directly:

- **Selective retrieval instead of bulk inclusion.** Anthropic frames this as the core
  design principle of the memory tool: *"Rather than loading all relevant information
  up front, an agent records what it learns in memory files and reads them back on
  demand"* — the model requests specific files it judges relevant, rather than the
  application injecting everything it has stored
  ([Claude Docs — Memory tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool)).

- **Automatic eviction/summarization when the budget is exceeded.** MemGPT's
  warning-then-forced-eviction mechanism (§1.1) is a direct precedent for a hard,
  automatic budget-management step rather than relying on the model alone to stay
  within bounds. Anthropic's own newer **context editing** and **compaction** features
  serve the same purpose at the platform level: context editing clears specific old
  tool results client-side past a configured threshold; compaction summarizes the whole
  conversation server-side as it approaches the context-window limit; Anthropic states
  the two are complementary specifically *because* memory content must survive
  summarization while transient tool output does not: *"compaction keeps the active
  context small without client-side bookkeeping, and memory preserves the information
  that must survive summarization"*
  ([Claude Docs — Memory tool, "Using with compaction"](https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool)).
  Anthropic separately reports that context editing combined with the memory tool
  produced an 84% token-savings and 39% performance improvement on a 100-turn internal
  benchmark task
  ([search-corroborated summary of Anthropic's memory tool announcement](https://docs.claude.com/en/docs/agents-and-tools/tool-use/memory-tool) —
  this specific figure comes from a secondary summary rather than a page section this
  research directly quoted in full; flagged as a lower-confidence citation than the
  primary-page quotes above, though it is consistent with Mem0's independently-measured
  ~20× token reduction in §1.2).

**Inference.** Both mechanisms point the same direction for a system operating under
Eulen's specific constraint (§4.2.3: one shared, dynamically-allocated token budget
across system prompt, user-specific prompt, RAG passages, memory, and history, with a
preservation guarantee that safety-critical system content can never be silently
dropped): memory retrieval cannot be "include everything the store has on this user" —
it must be a **bounded, ranked, top-k selection** (however the ranking is computed —
recency/importance/relevance scoring, hybrid BM25+vector+RRF, or an LLM-mediated
`view`-on-demand pattern), with a hard cap enforced by the calling application, not left
to model discretion alone — consistent with the concept document's explicit requirement
that the budget allocator, not any individual content source, own the preservation
guarantee for safety-critical content.

---

## Part 4 — Lifecycle management

**Observed — creation.** Every extraction-based system surveyed (Mem0, MemGPT/Letta's
core-memory editing, Anthropic's memory tool) treats fact creation as **LLM-mediated**,
not a fixed rule-based extractor: a model reads recent conversational turns and decides
what is worth persisting, typically guided by a system prompt describing what kinds of
information matter (§1.1–1.2 above).

**Observed — update and merge.** Mem0's UPDATE operation (§1.2) is the most concretely
documented mechanism: new information that refines rather than contradicts an existing
memory triggers an LLM-mediated merge (worked example: "User likes to play cricket" →
"Loves to play cricket with friends") rather than a duplicate row.

**Observed — deletion vs. non-destructive supersession.** Two different philosophies
are documented, not one:

- **Hard delete on contradiction** — Mem0's base DELETE operation removes a memory
  outright when new information contradicts it (§1.2).
- **Non-destructive invalidation** — Graphiti's bi-temporal edge model and Mem0g's graph
  variant both mark a superseded fact/relationship as invalid (setting an
  `expired_at`-style timestamp) rather than deleting the row, explicitly to preserve
  historical accuracy: *"Graphiti intelligently uses the temporal metadata to update or
  invalidate, but not discard, outdated information, preserving historical accuracy"*
  ([Zep — What Is a Temporal Knowledge Graph?](https://www.getzep.com/ai-agents/temporal-knowledge-graph/));
  every graph edge carries explicit validity intervals distinguishing *when an event
  occurred* from *when the system learned it*
  ([Zep, arXiv:2501.13956](https://arxiv.org/abs/2501.13956)).

**Observed — expiration.** Anthropic's explicit operational guidance — *"Periodically
delete memory files that haven't been accessed in a long time"* — is the only
system-level, access-recency-driven (as opposed to contradiction-driven) forgetting
mechanism directly documented in the sources reviewed
([Claude Docs — Memory tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool)).

**Inference.** These two deletion philosophies are not actually in tension for a system
that also has a user-visible edit/delete UI. A user pressing "delete" on a memory-panel
entry is a *user-initiated* deletion and should behave as a hard, real delete from that
user's visible perspective — that is what "editable, deletable individually" in
`EULEN_UX_BLUEPRINT.md` §6.6 requires, and it is also what a plausible future erasure
obligation (§6.2 below) would require regardless of internal representation. The
bi-temporal/non-destructive pattern is a *system-initiated* supersession — the case
where the model itself decides an old fact is stale because a newer one replaced it —
and keeping an internal audit trail there (superseded-but-recoverable, not shown in the
live panel) is closer in spirit to the version-history requirement this same codebase
already treats as load-bearing for legal pages (`CLAUDE.md` §6.7, citing §3 item 3): the
audit trail is the point of the feature for a record a student may later dispute
("Eulen thinks I go to a university I don't attend anymore — when did it decide that,
and why"), even though nothing in `AIMWARE_CONCEPT.md` mandates memory versioning
specifically. This is this document's own reasoning by analogy, not a requirement
stated anywhere in the concept or UX documents — flagged as such, and offered only as a
pattern-level observation for the eventual design to weigh, not a decision.

---

## Part 5 — Consistency and conflict resolution

**Observed.** The mechanism is consistent across every system that addresses it
explicitly: **retrieve semantically similar existing memories first, then let an LLM
adjudicate** ADD vs. UPDATE vs. DELETE vs. NOOP (Mem0, §1.2) or invalidate-vs-create
(Graphiti, §1.2/§4). None of the systems reviewed implement conflict resolution as
deterministic rule-based logic (e.g., "newer timestamp always wins") — Mem0's own
documentation states this as a deliberate choice: *"Instead of implementing complicated,
brittle if/else logic to decide what to do with the new information, [Mem0] delegates
that decision to the LLM"*
([Mem0 & Mem0-Graph breakdown — Dwarves Memo](https://memo.d.foundation/breakdown/mem0)).

**Inference.** This is a direct interaction with a requirement `AIMWARE_CONCEPT.md`
§4.5.1 states in absolute terms: safety guardrails outrank stored user preference,
which outranks default system behavior. An LLM-mediated conflict resolver that treats
all stored facts as fungible text does not, by itself, know which memories are
safety-relevant and which are ordinary preference — that distinction has to be encoded
at the schema level (a `type`/`category` field distinguishing, at minimum, "preference"
from "profile fact" from anything that could ever interact with a guardrail) so the
precedence rule can be enforced deterministically at the point memory is *applied* to
a turn, independent of how loosely or tightly the extraction/consolidation step itself
reasons about the content. None of the systems surveyed document this distinction
explicitly — they treat conflict resolution purely as a factual-consistency problem
(is the cricket preference still current), not a policy-precedence problem (does this
stored fact ever get to override a guardrail). This is a specific gap between the
published patterns and Eulen's stated precedence requirement, not something this
research found already solved elsewhere.

---

## Part 6 — Privacy

### 6.1 Visibility and user control — the closest published precedent to Eulen's requirement

**Observed.** ChatGPT's memory system is documented as two distinct layers: **"saved
memories"** — an explicit, user-editable list of discrete facts the user told it to
remember or that it chose to save, individually deletable, with a "clear all" option
and a full on/off toggle — and **"reference chat history"** — an implicit signal drawn
from patterns across past conversations, without a discrete per-item list, toggled
separately
([ChatGPT memory feature search summary, corroborated across OpenAI Help Center and
third-party guides](https://help.openai.com/en/articles/8590148-memory-faq);
[itechpost.com summary](https://www.itechpost.com/articles/237009/20260811/how-does-chatgpts-memory-feature-work-saved-memories-chat-history-settings-explained.htm)).
This two-layer split — one layer that is discrete, inspectable, and user-editable, and
a separate, coarser layer that is not — is the closest published precedent found to
`EULEN_UX_BLUEPRINT.md` §6.6's requirement, and it is evidence that even a
production system whose underlying retrieval likely also uses embeddings for the
implicit layer still keeps a **separate, explicit, structured layer specifically
because raw embedding similarity is not something a user can meaningfully inspect or
edit.** No source reviewed describes a production consumer memory feature that exposes
raw embedding-space content to end users for editing — every system with an editable
memory UI does so over discrete, structured, human-authored-or-LLM-summarized text.

**Observed — Claude's memory transparency behavior differs.** *"Claude tells you when
it is using a memory — if it references something from a previous session, it will
acknowledge this explicitly, whereas ChatGPT incorporates stored context silently"*
([search-corroborated summary](https://contextbolt.com/blog/claude-long-term-memory/) —
secondary source, not independently verified against Anthropic's own product
documentation in this research pass; included because it is a directly relevant design
choice, not because it is confirmed at primary-source confidence).

### 6.2 Deletion guarantees and the vector-store tension

**Observed.** GDPR Article 17's erasure obligation requires that personal data be not
just deleted from storage but rendered unrecoverable in downstream algorithmic
artifacts derived from it — a requirement that is straightforward for a relational row
(`DELETE FROM memories WHERE id = ...` is unrecoverable and immediate) and materially
harder for embedding-based representations:
*"Embedding-based deletion involves removing vectors from approximate nearest neighbor
structures (e.g., HNSW, FAISS) and masking neighbors in dense retrieval. However,
scalability, cache invalidation, distributed consistency, latency, and the
recall–compliance–performance trade-off are central challenges"*
([SoK: Privacy-Enhancing Technologies in Artificial Intelligence, arXiv:2506.14576](https://arxiv.org/pdf/2506.14576)).
Full retraining is the only approach carrying a "theoretically founded guarantee" that
erased data no longer influences the system, and is acknowledged as generally more
costly than approximate unlearning methods that lack that guarantee
([Machine Unlearning: How to Remove Data From Trained AI Models](https://www.practical-devsecops.com/glossary/machine-unlearning/)).

**Inference — this is the sharpest, most concrete version of the tension the task
framing asked to be surfaced explicitly.** A pure dense-vector-embedding memory store
has two compounding weaknesses against Eulen's stated requirements: (1) it cannot
naturally present "here are the 8 things I remember about you" — there is no discrete
item to enumerate, only a continuous similarity space (§6.1's finding that no reviewed
production system exposes raw embedding content for this reason is direct evidence of
this) — and (2) even a user-initiated delete of one memory does not map cleanly onto
"remove one vector from an HNSW graph and be done," per the ANN-index deletion
challenges above. A discrete-fact relational representation does not have either
problem: enumerable by construction, and a `DELETE` is exactly what it says it is. This
is precisely the axis on which the task brief said an embedding-only design should be
scored as a worse fit "even if [it] scores better on some other axis" (retrieval
recall over large, loosely-related history being the axis where embeddings do
genuinely outperform structured stores, per the retrieval literature in Part 3).

### 6.3 Memory as an attack surface

**Observed.** Persistent memory introduces a qualitatively different security exposure
than single-turn prompt injection: *"Prompt injection produces anomalous behavior
immediately, while memory poisoning produces subtle behavioral drift over time... once
malicious content is written into long-term memory, subsequent benign requests may be
processed under a corrupted internal state"*
([From Untrusted Input to Trusted Memory: A Systematic Study of Memory Poisoning
Attacks in LLM Agents, arXiv:2606.04329](https://arxiv.org/html/2606.04329v1)). The same
paper's key finding is architecturally significant: *"the same memory design choices
that improve agent performance on long-horizon tasks — aggressive memory write and
retrieval policies — also expand the memory poisoning attack surface"* (same source),
and existing prompt-injection defenses are described as providing incomplete coverage
against memory-specific poisoning, indicating a need for purpose-built defenses rather
than reuse of turn-level input sanitization alone (same source).

**Inference.** This is directly relevant given `AIMWARE_CONCEPT.md` §4.8 names prompt
injection/jailbreak defense as explicit MVP-scope security work for Eulen generally.
Whatever memory mechanism is chosen, the write path (what gets proposed as a candidate
memory, from where, under what trust level) is a security boundary in its own right,
not merely a retrieval-quality concern — this applies regardless of whether the
eventual store is structured, embedding-based, or hybrid, since the vulnerability
described above is about the *write/consolidation* step's trust model, not the storage
engine underneath it.

---

## Part 7 — Scalability and reliability

### 7.1 Concrete latency and capacity reference points

**Observed.** Collected from Parts 1–2 for convenient reference against a real-time
chat turn's latency budget: pgvector/HNSW sub-10ms p95 up to ~5M vectors on a standard
managed Postgres instance, up to 10M+ with dedicated sizing
([Markaicode — Supabase Vector DB Architecture](https://markaicode.com/architecture/vector-database-architecture-with-supabase/));
Mem0's own measured P95 end-to-end memory-pipeline latency of 1.44s (base) / 2.59s
(graph variant) on the LOCOMO benchmark
([awesome-agent-memory/mem0-paper.md](https://github.com/Snseam/awesome-agent-memory/blob/main/papers/mem0-paper.md));
Zep reporting up to 90% latency reduction versus its comparison baseline on
LongMemEval ([Zep, arXiv:2501.13956](https://arxiv.org/abs/2501.13956)). **Inference.**
These figures are not directly comparable to each other (different benchmarks,
different baselines, different definitions of what "the memory operation" includes),
but together they establish that a memory *lookup* (vector search alone) is a
single-digit-millisecond operation at Eulen's stated scale (hundreds of concurrent
users is far below the 5–10M-vector regime where these numbers were measured), while a
full extract-consolidate-update *write* pipeline is a low-single-digit-second operation
— meaningfully more expensive, and the kind of cost that argues for running memory
writes asynchronously after a turn completes rather than synchronously blocking the
user-facing response, consistent with how Mem0's own pipeline runs its summary
generator asynchronously (§1.2's "asynchronous summary generator" detail).

### 7.2 Per-user isolation at Eulen's scale

**Observed.** Supabase's documented multi-tenancy pattern for a shared-table,
single-database design (as opposed to schema-per-tenant) is Postgres Row-Level
Security: policies attached to tables so that "a SELECT, INSERT, UPDATE, or DELETE only
succeeds for rows that pass the policy check," enforced at the database layer as
defense-in-depth independent of the application layer
([Supabase Features — Row Level Security](https://supabase.com/features/row-level-security);
[Row-Level Security in Supabase — DEV Community](https://dev.to/issuecapture/row-level-security-in-supabase-multi-tenant-saas-from-day-one-4lon)).
Guidance describes row-level isolation with a tenant/user-ID column as scaling better
for most cases than schema-per-tenant, which "provides complete data separation but
complicates management" (same sources). **No source reviewed provided a concrete
benchmark specifically at Eulen's stated hundreds-of-concurrent-users scale** — flagged
as a gap; the qualitative guidance is consistent but the quantitative validation at
this specific scale was not found.

### 7.3 Graceful degradation when memory is slow or unavailable

**Observed.** General production-reliability guidance for AI systems recommends a
layered response — retries with backoff, circuit breakers (closed/open/half-open
states, fast-failing after a threshold of consecutive failures rather than hanging for
a full timeout on every call), and a defined degraded-but-functional fallback path
rather than failing the whole request
([Graceful Degradation Patterns in AI Agent Systems — Zylos Research](https://zylos.ai/research/2026-02-20-graceful-degradation-ai-agent-systems/);
[AI Error Handling Patterns 2026 — ValueStreamAI](https://valuestreamai.com/blog/ai-error-handling-patterns-2026)).
One general finding cited: naive fallback-to-database-on-cache-failure can itself cause
a cascading outage if the fallback path receives full unshielded load ("the database
receives 100× its normal load from simultaneous fallbacks, turning a slow cache into a
database outage") — an argument for the fallback path being *degrade the feature*, not
*re-route the same load somewhere else that also breaks*
([AI Gateway Patterns — Virtido](https://virtido.com/blog/ai-gateway-patterns-production-guide)).

**Inference.** None of the memory-specific papers or docs reviewed in this research
state an explicit "what happens if the memory store is down" policy — this synthesis
point is this document's own reasoning, applying general production-reliability
practice to the memory-retrieval step specifically. Directly relevant to Eulen: the
concept document already commits, for a different subsystem, to "queueing... never
hard-failing requests" under saturation (`AIMWARE_CONCEPT.md` §4.7, cited in
`CLAUDE.md` §6.5's DON'T list: *"Don't hard-fail on saturation where the concept
specifies queueing"*). The pattern-level implication for memory specifically is that a
memory-store timeout should degrade to "answer without injected memory context" rather
than fail the turn — consistent with the concept's stated philosophy elsewhere, though
`AIMWARE_CONCEPT.md` §4.5.3 does not itself state this failure-mode requirement for
memory. This is offered as a pattern the eventual design should weigh, not a
requirement already established in the concept document.

---

## Synthesis — the general architectural shape the evidence points toward

This section synthesizes Parts 1–7 against Eulen's five stated constraints: (1) the
visible/editable memory panel, (2) the shared, dynamically-budgeted context window,
(3) the existing Supabase/Tinybird stack, (4) a single committed base model with no
multi-model routing, and (5) hundreds-of-concurrent-users launch scale, growing.
**No specific product or library is recommended here** — that evaluation is explicitly
out of scope for this document, per the task framing, and is being conducted by
parallel research. This is the pattern-level shape only.

**1. Structured, discrete facts as the primary representation — not raw embeddings.**
Every system surveyed that exposes memory to an end user for inspection or editing —
ChatGPT's saved memories, Anthropic's `/memories` files, Letta's labeled memory blocks,
Mem0's extracted-fact objects — represents memory as discrete, addressable records, and
no system reviewed exposes raw embedding-space content for end-user editing (§1.2, §6.1).
This is not a coincidence of product design taste; it follows from the same structural
fact this document was asked to weigh explicitly: a continuous similarity space has no
natural unit to enumerate as "the 8 things I remember about you," and no natural,
immediate way to guarantee a single deletion is complete (§6.2). Given
`EULEN_UX_BLUEPRINT.md` §6.6 makes the visible/editable panel non-negotiable, this
evidence base points toward a **relational table of discrete, plain-language facts**
(one row per fact: user ID, statement text, category, provenance/source turn,
created/updated timestamps, active/superseded status) as the primary store, not a
vector index as the primary store.

**2. A vector layer as a secondary, optional retrieval aid — not the memory store
itself.** The retrieval literature (Part 3) is equally clear that pure structured
lookup does not scale to "find the three relevant things out of two hundred stored
facts" as well as embedding similarity does at that volume, and hybrid
keyword+semantic retrieval with RRF fusion is the converged production default for
retrieval generally. The natural synthesis — already the shape both Mem0 and Zep
converge on independently, from different starting points (fact-store-plus-graph vs.
graph-with-embedded-vector-layer) — is a structured fact table as the record of truth,
with embeddings generated *from* each fact's text and stored *alongside* it (pgvector
on the same row, or a parallel index keyed to the same row ID) purely to accelerate
"which facts are relevant to this turn" ranking, never as the only place a fact's
existence is recorded. This directly resolves the tension the task asked to be
surfaced: the discrete-fact requirement is satisfied by the primary representation; the
retrieval-quality benefit of embeddings is captured by the secondary index without
making it load-bearing for what the user sees or can delete.

**3. This fits the existing stack without new infrastructure.** Supabase's native
pgvector support (§2.1–2.2) means the above two-layer design — structured table plus an
embedding column/index on the same Postgres instance — requires no new database
technology beyond what Supabase already provides, and no dedicated graph database. The
graph pattern's most-cited strength (multi-hop relational reasoning over memory,
Part 2) is not a requirement stated anywhere in `AIMWARE_CONCEPT.md` §4.5.3, and its
adoption/build-cost profile (§2.1: "weeks to months of ontology work," <15% production
adoption) is a real cost against a benefit Eulen has not asked for — this is a
pattern-level observation, not a decision, since the requirement could evolve.
Tinybird's append-only, analytics-shaped engine (§2.2) is a good fit for a **memory
event audit log** (fact created/edited/deleted, timestamped, feeding the same kind of
internal reporting the rest of the platform already does) but a poor fit for being the
live, frequently-point-updated store itself — the two systems' roles stay cleanly
separated along the line Tinybird already occupies for the rest of the platform.

**4. Lifecycle should be LLM-mediated at the write path, with non-destructive
supersession internally and hard delete only at explicit user action.** The
ADD/UPDATE/DELETE/NOOP pattern (§1.2, Part 4) — an LLM comparing a candidate new fact
against similar existing ones and choosing an operation, rather than brittle
deterministic rules — is the converged production mechanism for keeping the fact store
from accumulating duplicates or contradictions over a long-lived relationship. Whether
a system-initiated "this fact appears stale" resolution marks the old fact
superseded-but-retained (Graphiti's pattern) or hard-deletes it (Mem0's base pattern)
is a real design choice with no single correct answer in the literature — but a
user-initiated deletion from the visible panel should behave as an unambiguous, real
delete regardless of that internal choice, since that is what the UX requirement and
any future erasure obligation both demand (§4, §6.2).

**5. Retrieval must be bounded and ranked, never bulk-included, to respect the shared
token budget — and the precedence hierarchy needs a schema-level home.** Both
MemGPT-style automatic eviction and Anthropic's just-in-time, on-demand file access
(Part 3) point the same direction: memory injection into a turn must be a capped,
ranked selection (recency/importance/relevance scoring, hybrid retrieval with a
top-k cutoff, or model-mediated on-demand lookup), enforced by the calling application
rather than left entirely to model discretion, so it competes correctly for space
inside the one shared budget `AIMWARE_CONCEPT.md` §4.2.3 mandates. Separately, and not
solved by any system surveyed (§5's gap finding), whatever schema is chosen needs an
explicit field distinguishing memory *type* (ordinary preference vs. anything that
could ever interact with a safety guardrail) so that the precedence rule in §4.5.1 —
guardrails, then stored preference, then default behavior — can be enforced
deterministically at the point memory is applied, independent of how the underlying
consolidation logic reasons about factual consistency.

**6. Memory writes should be asynchronous; memory reads need a defined degraded
fallback.** The measured latency gap between a bare vector lookup (single-digit
milliseconds, §7.1) and a full extract-consolidate-update pipeline (low seconds, same
section) argues for running the write side after a turn completes rather than blocking
the response on it — the pattern Mem0's own production implementation already uses
(§1.2). On the read side, no source reviewed states an explicit memory-outage policy,
but the concept document's own committed philosophy elsewhere (queue, never hard-fail
saturation) generalizes naturally to: a memory-store timeout degrades a turn to
"answer without injected memory context," not a failed turn — a pattern-level
implication of Part 7, not a stated requirement.

None of the above resolves `AIMWARE_CONCEPT.md` §4.5.3's `[OPEN]` tag — it narrows the
shape of the decision (structured-primary, vector-secondary, hybrid; LLM-mediated
lifecycle; bounded ranked retrieval; async writes with a graceful-degradation read
path) without naming a specific product, library, or exact schema. That remains for
the backend design phase, informed by this research alongside the parallel product/
library evaluation being conducted separately.
