# WP-S part 2 — the chat, knowledge and memory surfaces: target layout and plan

**Status: plan only, awaiting the founder's approval.** No code, contract or manifest is changed by this document. It re-derives the target public interface of `chat`, `knowledge` and `memory` from the import graph and the 21 contracts on `origin/main` `caeb51fb` (2026-11-01), and lays out the work that would reach it. Section numbers of `EULEN_MODULAR_MONOLITH.md` are cited as "MM §n".

---

## 1. Summary

- **Measured, not carried over.** On `caeb51fb`, other blocks import **45** modules of these three blocks (chat 10, knowledge 32, memory 3) along **139** importer→module edges, written as **220** import statements in **46** importing modules. That is exactly the frozen surfaces in `pyproject.toml`. The brief's figure, "33 modules imported from 72 places", does not reproduce on this commit under any slicing I tried (all importers; top-tier importers only: 37 modules, 101 edges, 33 importing modules; block→module pairs: 74). This plan uses the measured numbers. Where the brief's figure came from is worth confirming, in case it describes a different cut.
- **Recommended target: 38 public modules** (chat 8, knowledge 27, memory 3). **13 import sites move**, in three work packages. One module becomes public in place of another (`knowledge.ingestion.render` for `knowledge.ingestion.ocr`). Edges go 139 → 127.
- **No new port, no tier admission, no kernel change, no manifest change, no table or migration change.** Every import that remains runs downward through the `layers` contract. Ports are this codebase's tool for an import that would run upward or sideways (D3(a)). Adding one for a legal downward import would be an abstraction with one user (CLAUDE.md §2).
- **No module the hold record fingerprints is edited.** Two routes edit modules D7 declared that are still awaiting D9's calibration run (`agent/tasks.py`, `workspace/card_generation.py`). The package carrying them, S2c, must merge **before** that paid run, or be split (§8).
- **The contracts tighten in two ways**, both in one final package owned by the `pyproject.toml` owner. Eight entries leave and one arrives. And, as recommended, each entry names the blocks allowed to use it. The second change closes a gap: no tool currently holds MM §2.3's claim that every entry on a block surface has an outside importer (§6.3).
- **The proposed contracts were run against today's code** (§6.4). Today's surfaces in the scoped form pass, with 139 ignored imports. The target surfaces break on exactly the 13 sites §5 re-routes and nowhere else.
- **Review addendum (§12):** local test capability and the one paid dispatch, S2c's construction sites and its verbatim checks, the route-table/OpenAPI tool, the `env.py` guard, and the count question.
- **Five decisions are the founder's** (§10). The largest is whether to accept this evidence-based target in place of the MM §3.2 targets. As written, those targets cannot be reached: two of the modules they would make private are ports, and a port is public by construction (§4.4).

---

## 2. Evidence and method

**Graph.** `grimp` 3.17 (the version `import-linter` resolves in `uv.lock`) over `eulen` and `config`: 318 modules on `caeb51fb`. Cross-checked against an AST walk of every `import` and `from … import` statement under `eulen/`, at every position (module level, inside functions, under `TYPE_CHECKING`). Both give the same 139 importer→module edges once the process roles are excluded, since the contracts allow `main`, `registry`, `scheduler` and `worker` to import anything.

**One blind spot, and it is not a contract import.** `eulen/data/migrations/env.py` imports `chat.attachments`, `chat.models`, `knowledge.models`, `knowledge.external.models` and `memory.models` (and every other block's models). `eulen/data/migrations/` has no `__init__.py`, so grimp, and with it every contract, never sees the file. It is Alembic's composition root and must see every table (MM §2.5). Its status is a founder decision (§10, FD5), and nothing in this plan moves a model.

**Names, not just modules.** For each edge, the symbols the importer actually uses were resolved: a `from pkg import module` import counts the attributes read off its alias. Those names are the "Names used" column of §5. The scripts and their JSON output are in this session's scratchpad (`surface.py`, `usage.py`, `contracts.py`, `mapping.py`). They can be committed under `tools/` if the founder wants the measurement repeatable. This plan does not add them.

**Commands run, all local and bounded:** `lint-imports` (21 kept, 0 broken on `caeb51fb`); `lint-imports --config` over the three candidate contract files of §6.4; `pytest tests/tools/test_economics_calibration.py -k shipped_record` (4 passed: the shipped hold record is fresh on `main`); grimp and AST reads. No GitHub Actions run was triggered.

---

## 3. Design rules, derived from the contracts

1. **A module stays public when it is one of:** a port the block declares for a block above it to fill; the block's runtime, handed out by the composition roots; an operations module other blocks call; the table vocabulary (`models`), which other blocks query read-only; or a value vocabulary that crosses the boundary in a signature.
2. **A module becomes private when its outside use is incidental:** a constant or helper living in a module whose purpose is something else; an *implementation* at an extension point (MM §3.3), which consumers should reach only through its protocol; or a process entry module (`python -m …`).
3. **Route by moving the borrowed name to where it belongs, never by adding a port for a downward import** (CLAUDE.md §2; D3(a) is for direction). A re-export is used only where the name is already part of the re-exporting module's own signatures, as `ingestion.ocr` re-exporting `render` (B11) and `inference.reasoning` (B10) did.
4. **No byte of a fingerprinted module changes** (§8). A module a fingerprinted importer uses stays public.
5. **Kernel read-only (F3), manifest frozen (F4), contracts are law (F2).** No layer entry, independence entry or kernel signature changes, and no table, model or Alembic revision moves.

---

## 4. Target interfaces

### 4.1 `chat` — 10 → 8

| Role | Public module | Used by (blocks) |
|---|---|---|
| Ports this block declares | `agent_reads` (B6), `attachment_references` (B5, D3(a)) | agent, retention, workspace |
| Operations | `service`: the message DAG, the active path, delivery, sharing; **gains `wire_history`** | agent, workspace |
| | `conductor`: the turn queue's `publish_turns` and `depart` (§7.9, §16.5.1) | agent |
| | `streaming`: generation and notification streams, events, thread activity; **gains `SSE_MEDIA_TYPE`, `SSE_HEADERS`** | agent |
| Vocabulary | `models`, `attachments`: the tables (read-only queries) | agent, analytics, retention, workspace |
| | `schemas`: `ThreadPage`, `ThreadResponse`, which agent's shared-thread routes return; **gains `THREAD_PAGE_SIZE`, `MAX_PAGE_SIZE`** | agent |

**Private:** `router` (only agent borrowed four constants from it) and `turn` (only agent borrowed `wire_history`). This is MM §3.2's "router and turn private", reached.

### 4.2 `knowledge` — 32 → 27

| Role | Public modules |
|---|---|
| Grounding a turn | `runtime` (`KnowledgeRuntime`), `retrieval`, `sources`, `passages` ‡, `citations` ‡, `routing` ‡, `scope` (**gains `unavailable_scope_ids`**), `silos`, `events` |
| The corpus | `corpus` (**gains `build_embedder`, `EMBEDDING_BATCH`**), `models` (**gains `RETRIEVABLE_KINDS`**), `lifecycle`, `reembed` (B8), `ranking` (the licence gate, `eligible`), `text` |
| The upload door, which chat attachments and Library uploads share | `ingestion.upload` (**re-exports `Pipeline`, `Extraction`, `GrobidClient`**), `ingestion.registry`, `ingestion.runtime`, `ingestion.metering`, `ingestion.render` (**new to the surface**) |
| Reading external content | `external.fetch`, `external.boundary` ‡, `external.guard`, `external.sanitize`, `external.credibility`, `external.preprints`, `external.preprint_resolution` |

‡ fingerprinted by the hold record. Kept public, and not edited.

**Private:**
- `ingest`: the batch process's entry module.
- `library`: an implementation under the `retrieval-sources` independence contract.
- `ingestion.ocr`: an implementation under `document-engines`.
- `ingestion.pipeline` and `ingestion.grobid`: reached through the door's vocabulary instead.
- `external.firecrawl`: both its outside users already hold the same client on `KnowledgeRuntime`.

### 4.3 `memory` — 3 → 3

`service` (panel operations, retrieval, embeddings), `models` (`UserMemory`, `MemoryStatus`), and `lifecycle` ‡, the judge's vocabulary for the post-turn job.

MM §3.2's target, "lifecycle private once B7 inverts it", assumed the memory job would come to rest in `memory`. B7 resolved the cycle the other way: the turn-row rules moved into `chat.jobs`, beside the job that applies them (MM §4.3). So `chat` drives the judge, and `lifecycle` is the vocabulary it drives it with. Making it private now means moving the judge's orchestration out of `chat.jobs` into a new memory operation (FD2).

### 4.4 Why not the MM §3.2 targets

- **chat, "service, streaming, read-only models".** This would make `agent_reads` and `attachment_references` private. They are ports: the block above imports the port to fill it (`agent.queries`, `workspace.reference_export`), so they cannot be private. It would also make `schemas` private, but agent's study-group routes return `ThreadPage` and `ThreadResponse`, and a second copy of those classes would add duplicate component names to the OpenAPI document. And it would make `conductor` private, though its two operations are the turn queue's own (a departing participant's withdrawn turns; activity publication).
- **knowledge, 8 modules.** This would close 19 more modules that have a legitimate downward consumer:
  - agent's page monitoring reads a student's URL down the same fetch ladder and boundary web search uses (`fetch`, `boundary`, `guard`);
  - workspace writes and retires corpus documents and applies the licence gate to Library items (`lifecycle`, `ranking`, `models`);
  - the reference-manager import labels preprints (`preprints`, `preprint_resolution`, `credibility`);
  - chat routes and scopes each turn (`routing`, `scope`, `silos`, `events`);
  - both upload doors meter through one meter (`metering`).

  Each would need a provider facade or a consumer port for an import that breaks no rule. And one of them, `external.sanitize`, is used only by `chat.titles`, which is fingerprinted.
- **memory, "service".** See §4.3.

---

## 5. Every cross-block import site and its route

The table lists the 139 importer→module edges. Line numbers are the import statements' lines on `caeb51fb`. ‡ marks an importer the hold record fingerprints; † marks one of D7's modules awaiting D9's run. "keep — public" means the module stays on the surface and the import does not change.

| # | Module | Importer (line) | Names used | Route | WP |
|---|---|---|---|---|---|
| 1 | `chat.agent_reads` | `agent.queries` (l.42) | `AgentReads`, `CouncilDeliberation`, `SkillSuggestion`, `TaskDeadline`, `TaskResult` | existing port (B6) | — |
| 2 | `chat.agent_reads` | `agent.skills` ‡ (l.66) | `SkillNotInvocableError` | existing port (B6) | — |
| 3 | `chat.agent_reads` | `retention.dashboard` (l.43) | `agent_reads` | existing port (B6) | — |
| 4 | `chat.agent_reads` | `retention.recap` ‡ (l.70) | `agent_reads` | existing port (B6) | — |
| 5 | `chat.agent_reads` | `workspace.exports` (l.26) | `agent_reads` | existing port (B6) | — |
| 6 | `chat.attachment_references` | `workspace.reference_export` (l.30) | `ReferenceFormat` | existing port (B5, D3(a)) | — |
| 7 | `chat.attachments` | `analytics.account_export` (l.101) | `Attachment`, `MessageAttachment` | keep — public | — |
| 8 | `chat.attachments` | `workspace.library` (l.30) | `Attachment` | keep — public | — |
| 9 | `chat.conductor` | `agent.router` (l.82) | `publish_turns` | keep — public | — |
| 10 | `chat.conductor` | `agent.study_groups` (l.81) | `depart`, `publish_turns` | keep — public | — |
| 11 | `chat.models` | `agent.context` (l.39) | `Message`, `Thread` | keep — public | — |
| 12 | `chat.models` | `agent.deep_research` ‡ (l.120) | `MessageCitation`, `Thread` | keep — public | — |
| 13 | `chat.models` | `agent.router` (l.84) | `Message` | keep — public | — |
| 14 | `chat.models` | `agent.study_groups` (l.83) | `Message`, `Thread` | keep — public | — |
| 15 | `chat.models` | `agent.tasks` † (l.85) | `Thread` | keep — public | — |
| 16 | `chat.models` | `analytics.account_export` (l.102) | `Generation`, `Message`, `MessageCitation`, `Thread`, `TurnRequest` | keep — public | — |
| 17 | `chat.models` | `analytics.metrics` (l.57) | `ANSWERED`, `Generation`, `Message`, `MessageCitation` | keep — public | — |
| 18 | `chat.models` | `retention.dashboard` (l.44) | `Message`, `Thread` | keep — public | — |
| 19 | `chat.models` | `retention.jobs` (l.44) | `ANSWERED`, `Generation` | keep — public | — |
| 20 | `chat.models` | `retention.recap` ‡ (l.71) | `Message`, `Thread` | keep — public | — |
| 21 | `chat.models` | `retention.streak` (l.51) | `ANSWERED`, `Generation` | keep — public | — |
| 22 | `chat.models` | `workspace.exports` (l.27) | `Message`, `MessageRole` | keep — public | — |
| 23 | `chat.models` | `workspace.jobs` (l.27) | `MessageCitation` | keep — public | — |
| 24 | `chat.models` | `workspace.library` (l.31) | `Message`, `MessageCitation` | keep — public | — |
| 25 | `chat.router` | `agent.router` (l.85) | `MAX_PAGE_SIZE`, `SSE_HEADERS`, `SSE_MEDIA_TYPE`, `THREAD_PAGE_SIZE` | move: `SSE_MEDIA_TYPE`, `SSE_HEADERS` → `chat.streaming`; `THREAD_PAGE_SIZE`, `MAX_PAGE_SIZE` → `chat.schemas` | S2a |
| 26 | `chat.schemas` | `agent.router` (l.86) | `ThreadPage`, `ThreadResponse` | keep — public | — |
| 27 | `chat.service` | `agent.context` (l.40) | `active_path`, `author_of` | keep — public | — |
| 28 | `chat.service` | `agent.deep_research` ‡ (l.119) | `deliver` | keep — public | — |
| 29 | `chat.service` | `agent.router` (l.83) | `postable`, `readable`, `shared_threads`, `thread_for`, `thread_for_participant` | keep — public | — |
| 30 | `chat.service` | `agent.study_groups` (l.82) | `author_of`, `message_for_participant`, `share`, `unshare`, `unshare_group` | keep — public | — |
| 31 | `chat.service` | `agent.tasks` † (l.84) | `deliver` | keep — public | — |
| 32 | `chat.service` | `workspace.exports` (l.25) | `origin`, `readable` | keep — public | — |
| 33 | `chat.service` | `workspace.library` (l.29) | `readable` | keep — public | — |
| 34 | `chat.streaming` | `agent.council` ‡ (l.95) | `GenerationStream`, `NotificationStream`, `council_stage`, `done`, `error`, `stopped` | keep — public | — |
| 35 | `chat.streaming` | `agent.deep_research` ‡ (l.121) | `GenerationStream`, `NotificationStream`, `ThreadActivity`, `done`, `error`, `research_progress`, `stopped` | keep — public | — |
| 36 | `chat.streaming` | `agent.router` (l.87) | `Event`, `GenerationStream`, `KEEP_ALIVE`, `TERMINAL`, `done`, `error`, `stopped` | keep — public | — |
| 37 | `chat.streaming` | `agent.runtime` (l.20) | `GenerationStream`, `NotificationStream`, `StreamHub`, `ThreadActivity` | keep — public | — |
| 38 | `chat.streaming` | `agent.study_groups` (l.84) | `ThreadActivity` | keep — public | — |
| 39 | `chat.streaming` | `agent.tasks` † (l.86) | `NotificationStream` | keep — public | — |
| 40 | `chat.turn` | `agent.context` (l.41) | `wire_history` | move: `wire_history` → `chat.service` | S2a |
| 41 | `knowledge.citations` | `agent.deep_research` ‡ (l.145) | `Citation`, `corrective`, `log_outcome`, `strip_all`, `strip_bare`, `verify`, `withdrawn` | keep — public | — |
| 42 | `knowledge.citations` | `chat.turn` (l.108) | `Citation`, `Verification`, `corrective`, `log_outcome`, `strip_all`, `strip_bare`, `verify`, `withdrawn` | keep — public | — |
| 43 | `knowledge.citations` | `workspace.export.message_content` (l.53) | `CITATION_PATTERN` | keep — public | — |
| 44 | `knowledge.corpus` | `agent.deep_research` ‡ (l.146) | `Embedded`, `chunk_texts` | keep — public | — |
| 45 | `knowledge.corpus` | `agent.research_tools` ‡ (l.82) | `Embedded` | keep — public | — |
| 46 | `knowledge.corpus` | `chat.ingestion` (l.38) | `EmbedManyFn` | keep — public | — |
| 47 | `knowledge.corpus` | `chat.runtime` (l.45) | `Embedded` | keep — public | — |
| 48 | `knowledge.corpus` | `chat.turn` (l.109,110) | `Embedded`, `chunk_texts` | keep — public | — |
| 49 | `knowledge.corpus` | `memory.reembed` (l.53) | `EmbedManyFn` | keep — public | — |
| 50 | `knowledge.corpus` | `memory.service` (l.74) | `UnstorableEmbeddingError`, `storable_embedding` | keep — public | — |
| 51 | `knowledge.corpus` | `workspace.indexing` (l.37,38) | `EmbedManyFn`, `add_embedding` | keep — public | — |
| 52 | `knowledge.corpus` | `workspace.ingestion` (l.34) | `EmbedManyFn` | keep — public | — |
| 53 | `knowledge.corpus` | `workspace.library` (l.32) | `add_chunk`, `add_document` | keep — public | — |
| 54 | `knowledge.corpus` | `workspace.reference_manager.service` (l.28) | `add_chunk`, `add_document` | keep — public | — |
| 55 | `knowledge.corpus` | `workspace.runtime` (l.27) | `EmbedManyFn` | keep — public | — |
| 56 | `knowledge.corpus` | `workspace.writer` (l.35) | `CitableChunk`, `chunk_texts_readable` | keep — public | — |
| 57 | `knowledge.events` | `chat.turn` (l.109) | `record_safely` | keep — public | — |
| 58 | `knowledge.external.boundary` | `agent.monitoring` (l.63) | `BlockedContentError`, `Disposition`, `RawResponse`, `disposition`, `extract` | keep — public | — |
| 59 | `knowledge.external.credibility` | `workspace.jobs` (l.32) | `normalise_doi` | keep — public | — |
| 60 | `knowledge.external.credibility` | `workspace.reference_manager.entries` (l.17) | `normalise_doi` | keep — public | — |
| 61 | `knowledge.external.fetch` | `agent.monitoring` (l.64) | `AuthenticationWallError`, `FetchError`, `FetchLadder`, `ThrottledError` | keep — public | — |
| 62 | `knowledge.external.firecrawl` | `agent.runtime` (l.31) | `FirecrawlClient` | existing collaborator: drop `AgentRuntime.firecrawl`, read `knowledge.firecrawl` | S2c |
| 63 | `knowledge.external.firecrawl` | `agent.tasks` † (l.101) | `FirecrawlClient` | existing collaborator: drop `TaskCollaborators.firecrawl`, read `knowledge.firecrawl` | S2c |
| 64 | `knowledge.external.guard` | `agent.monitoring` (l.70) | `SSRFRejectedError` | keep — public | — |
| 65 | `knowledge.external.guard` | `agent.tasks` † (l.102) | `SSRFRejectedError`, `admissible_url` | keep — public | — |
| 66 | `knowledge.external.preprint_resolution` | `workspace.jobs` (l.33) | `PreprintResolver` | keep — public | — |
| 67 | `knowledge.external.preprints` | `workspace.reference_manager.service` (l.29) | `is_preprint` | keep — public | — |
| 68 | `knowledge.external.sanitize` | `chat.titles` ‡ (l.32) | `strip_invisible_characters` | keep — public | — |
| 69 | `knowledge.ingest` | `memory.reembed` (l.54) | `build_embedder` | move: `build_embedder` (+`EMBEDDING_BATCH`) → `knowledge.corpus` | S2b |
| 70 | `knowledge.ingest` | `workspace.runtime` (l.26) | `build_embedder` | move: `build_embedder` → `knowledge.corpus` | S2b |
| 71 | `knowledge.ingestion.grobid` | `chat.ingestion` (l.39) | `GrobidClient` | re-export from `ingestion.upload` (type of `UploadIngestor.grobid`) | S2b |
| 72 | `knowledge.ingestion.grobid` | `workspace.ingestion` (l.35) | `GrobidClient` | re-export from `ingestion.upload` (type of `UploadIngestor.grobid`) | S2b |
| 73 | `knowledge.ingestion.metering` | `chat.attachment_router` (l.68) | `one_page_hold` | keep — public | — |
| 74 | `knowledge.ingestion.metering` | `chat.ingestion` (l.40) | `UploadMetering` | keep — public | — |
| 75 | `knowledge.ingestion.metering` | `workspace.ingestion` (l.36) | `UploadMetering` | keep — public | — |
| 76 | `knowledge.ingestion.metering` | `workspace.library_router` (l.34) | `one_page_hold` | keep — public | — |
| 77 | `knowledge.ingestion.metering` | `workspace.runtime` (l.28) | `UploadMetering` | keep — public | — |
| 78 | `knowledge.ingestion.ocr` | `workspace.export.pdf_export` (l.45) | `render_pages` | import from `ingestion.render`, where `render_pages` lives (B11); drop `ocr`'s re-export | S2b |
| 79 | `knowledge.ingestion.pipeline` | `chat.ingestion` (l.41) | `Extraction`, `Pipeline` | re-export from `ingestion.upload` (`UploadIngestor.pipeline`, `UploadStore.mark_ready`) | S2b |
| 80 | `knowledge.ingestion.pipeline` | `workspace.ingestion` (l.37) | `Extraction`, `Pipeline` | re-export from `ingestion.upload` (`UploadIngestor.pipeline`, `UploadStore.mark_ready`) | S2b |
| 81 | `knowledge.ingestion.registry` | `chat.attachment_router` (l.69) | `AUDIO_MAX_BYTES`, `AcceptedType`, `DOCUMENT_MAX_BYTES`, `by_mime` | keep — public | — |
| 82 | `knowledge.ingestion.registry` | `workspace.library_router` (l.35) | `by_mime` | keep — public | — |
| 83 | `knowledge.ingestion.runtime` | `chat.runtime` (l.46) | `IngestionRuntime` | keep — public | — |
| 84 | `knowledge.ingestion.runtime` | `workspace.runtime` (l.29) | `IngestionRuntime` | keep — public | — |
| 85 | `knowledge.ingestion.upload` | `chat.attachment_router` (l.75) | `IngestErrorReason` | keep — public | — |
| 86 | `knowledge.ingestion.upload` | `chat.ingestion` (l.42) | `IngestErrorReason`, `UploadIngestor`, `UploadOutcome`, `UploadSubject` | keep — public | — |
| 87 | `knowledge.ingestion.upload` | `workspace.ingestion` (l.38) | `IngestErrorReason`, `UploadIngestor`, `UploadOutcome`, `UploadSubject` | keep — public | — |
| 88 | `knowledge.ingestion.upload` | `workspace.jobs` (l.34) | `UploadJob` | keep — public | — |
| 89 | `knowledge.ingestion.upload` | `workspace.library_router` (l.36) | `IngestErrorReason` | keep — public | — |
| 90 | `knowledge.library` | `chat.conductor` (l.92) | `unavailable_scope_ids` | move: `unavailable_scope_ids` (+`_standing_for`, `_LIBRARY_ITEMS`) → `knowledge.scope` | S2c |
| 91 | `knowledge.library` | `workspace.card_generation` † (l.60) | `RETRIEVABLE_KINDS` | move: `RETRIEVABLE_KINDS` → `knowledge.models`, beside `DocumentKind` | S2c |
| 92 | `knowledge.lifecycle` | `workspace.library` (l.32) | `forget_pages`, `purge` | keep — public | — |
| 93 | `knowledge.models` | `analytics.account_export` (l.106) | `CorpusChunk`, `CorpusDocument`, `CorpusDocumentReferences`, `RetrievalEvent` | keep — public | — |
| 94 | `knowledge.models` | `analytics.metrics` (l.59) | `CorpusDocument`, `RetrievalEvent` | keep — public | — |
| 95 | `knowledge.models` | `chat.attachment_context` ‡ (l.67) | `CorpusChunk` | keep — public | — |
| 96 | `knowledge.models` | `chat.service` (l.69) | `CorpusChunk`, `CorpusDocument`, `CorpusPageImage` | keep — public | — |
| 97 | `knowledge.models` | `workspace.card_generation` † (l.62) | `CorpusChunk` | keep — public | — |
| 98 | `knowledge.models` | `workspace.indexing` (l.39) | `CorpusChunk` | keep — public | — |
| 99 | `knowledge.models` | `workspace.jobs` (l.35) | `CorpusChunk`, `CorpusDocument` | keep — public | — |
| 100 | `knowledge.models` | `workspace.library` (l.33) | `CorpusChunk`, `CorpusDocument`, `DocumentKind` | keep — public | — |
| 101 | `knowledge.models` | `workspace.reference_export` (l.31) | `CorpusDocumentReferences` | keep — public | — |
| 102 | `knowledge.models` | `workspace.reference_manager.service` (l.30) | `CorpusChunk`, `DocumentKind` | keep — public | — |
| 103 | `knowledge.passages` | `agent.checkpoint` (l.37) | `Passage` | keep — public | — |
| 104 | `knowledge.passages` | `agent.deep_research` ‡ (l.146,147) | `CITATION_INSTRUCTION`, `Passage`, `block` | keep — public | — |
| 105 | `knowledge.passages` | `agent.research_tools` ‡ (l.81,83) | `Passage`, `block`, `render` | keep — public | — |
| 106 | `knowledge.passages` | `agent.tasks` † (l.100) | `GROUNDING_CLOSE`, `GROUNDING_OPEN`, `block`, `defang`, `token_ceiling` | keep — public | — |
| 107 | `knowledge.passages` | `chat.turn` (l.109) | `block` | keep — public | — |
| 108 | `knowledge.ranking` | `workspace.card_generation` † (l.61) | `eligible` | keep — public | — |
| 109 | `knowledge.reembed` | `memory.reembed` (l.55) | `PAGE`, `RecordFn`, `reembed_corpus` | keep — public | — |
| 110 | `knowledge.retrieval` | `agent.research_tools` ‡ (l.81) | `Grounding`, `descend` | keep — public | — |
| 111 | `knowledge.retrieval` | `agent.tasks` † (l.100) | `descend` | keep — public | — |
| 112 | `knowledge.retrieval` | `chat.turn` (l.109) | `Grounding`, `descend` | keep — public | — |
| 113 | `knowledge.routing` | `chat.turn` (l.109) | `RoutingDecision`, `escalation_applies` | keep — public | — |
| 114 | `knowledge.runtime` | `agent.deep_research` ‡ (l.148) | `KnowledgeRuntime` | keep — public | — |
| 115 | `knowledge.runtime` | `agent.research_tools` ‡ (l.84) | `KnowledgeRuntime` | keep — public | — |
| 116 | `knowledge.runtime` | `agent.runtime` (l.32) | `KnowledgeRuntime` | keep — public | — |
| 117 | `knowledge.runtime` | `agent.tasks` † (l.103) | `KnowledgeRuntime` | keep — public | — |
| 118 | `knowledge.runtime` | `chat.runtime` (l.47) | `KnowledgeRuntime` | keep — public | — |
| 119 | `knowledge.runtime` | `chat.turn` (l.111) | `KnowledgeRuntime` | keep — public | — |
| 120 | `knowledge.scope` | `chat.conductor` (l.93,94) | `Scope`, `of` | keep — public | — |
| 121 | `knowledge.scope` | `chat.router` (l.76,77) | `Scope`, `of` | keep — public | — |
| 122 | `knowledge.scope` | `chat.schemas` (l.45) | `ScopeKind` | keep — public | — |
| 123 | `knowledge.scope` | `chat.turn` (l.112) | `Scope` | keep — public | — |
| 124 | `knowledge.silos` | `chat.turn` (l.113) | `Silo` | keep — public | — |
| 125 | `knowledge.sources` | `agent.research_tools` ‡ (l.85) | `SourceRequest` | keep — public | — |
| 126 | `knowledge.sources` | `agent.tasks` † (l.104) | `SourceRequest` | keep — public | — |
| 127 | `knowledge.sources` | `chat.turn` (l.114) | `SourceRequest` | keep — public | — |
| 128 | `knowledge.text` | `agent.deep_research` ‡ (l.149) | `query_language` | keep — public | — |
| 129 | `knowledge.text` | `agent.research_tools` ‡ (l.86) | `query_language` | keep — public | — |
| 130 | `knowledge.text` | `agent.stopcondition` (l.28) | `is_arabic` | keep — public | — |
| 131 | `knowledge.text` | `memory.service` (l.73) | `configuration` | keep — public | — |
| 132 | `knowledge.text` | `workspace.export.message_content` (l.52) | `comparable` | keep — public | — |
| 133 | `knowledge.text` | `workspace.writer` (l.36) | `contains` | keep — public | — |
| 134 | `memory.lifecycle` | `chat.jobs` (l.52) | `COMPARISON_LIMIT`, `MemoryAction`, `MemoryJudgement`, `Outcome`, `apply`, `instruction_message`, `now` | keep — public (FD2) | — |
| 135 | `memory.models` | `analytics.account_export` (l.112) | `UserMemory` | keep — public | — |
| 136 | `memory.models` | `chat.jobs` (l.54) | `MemoryStatus`, `UserMemory` | keep — public | — |
| 137 | `memory.service` | `chat.jobs` (l.53) | `apply_embedding`, `comparison_set`, `context_of`, `locked`, `needs_embedding` | keep — public | — |
| 138 | `memory.service` | `chat.runtime` (l.48) | `Lexing` | keep — public | — |
| 139 | `memory.service` | `chat.turn` (l.115) | `Lexing`, `retrieve` | keep — public | — |

**One new edge** follows from the routes: `workspace.export.pdf_export → knowledge.ingestion.render` (row 78). Every other route lands in a module the importer already imports: `agent.router` imports `chat.streaming` and `chat.schemas`; `agent.context`, `chat.service`; `memory.reembed` and `workspace.runtime`, `knowledge.corpus`; `chat.ingestion` and `workspace.ingestion`, `ingestion.upload`; `chat.conductor`, `knowledge.scope`; `workspace.card_generation`, `knowledge.models`; and `agent.runtime` and `agent.tasks`, `knowledge.runtime`.

**Considered and not proposed:**
- **Extending D6 to chat, knowledge and memory.** It would remove no module from any surface, because `chat.models`, `chat.attachments`, `knowledge.models` and `memory.models` keep other block importers (rows 7–24, 93–102, 136).
- **Moving `knowledge.text` or `credibility.normalise_doi` onto the tier.** Both sit beneath every importer already, so there is no layering problem to solve. `normalise_doi` defines the form knowledge's own `source_records.doi` stores, which is ownership rather than shared, unowned code.
- **Making `knowledge.silos` private** by flattening `chat.turn`'s `Prepared.silo` into two ids. `Silo` is the corpus's own vocabulary (`corpus` imports it). The change would reshape a dataclass `tests/eulen/chat/test_compaction.py` constructs, to save one module.

---

## 6. Contract changes

### 6.1 What leaves and what arrives

| Contract | Entries removed | Entry added |
|---|---|---|
| `chat-surface` | `chat.router`, `chat.turn` | — |
| `knowledge-surface` | `knowledge.ingest`, `knowledge.library`, `knowledge.ingestion.ocr`, `knowledge.ingestion.pipeline`, `knowledge.ingestion.grobid`, `knowledge.external.firecrawl` | `knowledge.ingestion.render` |
| `memory-surface` | — (FD2) | — |

Nothing else changes in any contract. `layers` keeps its empty `ignore_imports`, and so do the five independence contracts. Also unchanged: the other eleven surface contracts, the kernel's surfaces and `services-surface`, `allowed_importers` everywhere, and the `config` contract. **No baselined violation is added.** A surface entry is a published module, not a violation, and the one entry added publishes the module whose content was already reached through `ocr`'s re-export.

### 6.2 Recommended: name each entry's consumers (FD3)

Today every block-surface entry reads `"eulen.** -> eulen.<block>.<module>"`. The recommendation is to scope the three surfaces this plan touches to the consuming blocks, for example `"eulen.agent.** -> eulen.chat.conductor"`. The full target lists, generated from §5, have 63 entries:

```toml
# chat-surface
"eulen.agent.** -> eulen.chat.agent_reads",
"eulen.retention.** -> eulen.chat.agent_reads",
"eulen.workspace.** -> eulen.chat.agent_reads",
"eulen.workspace.** -> eulen.chat.attachment_references",
"eulen.analytics.** -> eulen.chat.attachments",
"eulen.workspace.** -> eulen.chat.attachments",
"eulen.agent.** -> eulen.chat.conductor",
"eulen.agent.** -> eulen.chat.models",
"eulen.analytics.** -> eulen.chat.models",
"eulen.retention.** -> eulen.chat.models",
"eulen.workspace.** -> eulen.chat.models",
"eulen.agent.** -> eulen.chat.schemas",
"eulen.agent.** -> eulen.chat.service",
"eulen.workspace.** -> eulen.chat.service",
"eulen.agent.** -> eulen.chat.streaming",
# knowledge-surface
"eulen.agent.** -> eulen.knowledge.citations",
"eulen.chat.** -> eulen.knowledge.citations",
"eulen.workspace.** -> eulen.knowledge.citations",
"eulen.agent.** -> eulen.knowledge.corpus",
"eulen.chat.** -> eulen.knowledge.corpus",
"eulen.memory.** -> eulen.knowledge.corpus",
"eulen.workspace.** -> eulen.knowledge.corpus",
"eulen.chat.** -> eulen.knowledge.events",
"eulen.agent.** -> eulen.knowledge.external.boundary",
"eulen.workspace.** -> eulen.knowledge.external.credibility",
"eulen.agent.** -> eulen.knowledge.external.fetch",
"eulen.agent.** -> eulen.knowledge.external.guard",
"eulen.workspace.** -> eulen.knowledge.external.preprint_resolution",
"eulen.workspace.** -> eulen.knowledge.external.preprints",
"eulen.chat.** -> eulen.knowledge.external.sanitize",
"eulen.chat.** -> eulen.knowledge.ingestion.metering",
"eulen.workspace.** -> eulen.knowledge.ingestion.metering",
"eulen.chat.** -> eulen.knowledge.ingestion.registry",
"eulen.workspace.** -> eulen.knowledge.ingestion.registry",
"eulen.workspace.** -> eulen.knowledge.ingestion.render",
"eulen.chat.** -> eulen.knowledge.ingestion.runtime",
"eulen.workspace.** -> eulen.knowledge.ingestion.runtime",
"eulen.chat.** -> eulen.knowledge.ingestion.upload",
"eulen.workspace.** -> eulen.knowledge.ingestion.upload",
"eulen.workspace.** -> eulen.knowledge.lifecycle",
"eulen.analytics.** -> eulen.knowledge.models",
"eulen.chat.** -> eulen.knowledge.models",
"eulen.workspace.** -> eulen.knowledge.models",
"eulen.agent.** -> eulen.knowledge.passages",
"eulen.chat.** -> eulen.knowledge.passages",
"eulen.workspace.** -> eulen.knowledge.ranking",
"eulen.memory.** -> eulen.knowledge.reembed",
"eulen.agent.** -> eulen.knowledge.retrieval",
"eulen.chat.** -> eulen.knowledge.retrieval",
"eulen.chat.** -> eulen.knowledge.routing",
"eulen.agent.** -> eulen.knowledge.runtime",
"eulen.chat.** -> eulen.knowledge.runtime",
"eulen.chat.** -> eulen.knowledge.scope",
"eulen.chat.** -> eulen.knowledge.silos",
"eulen.agent.** -> eulen.knowledge.sources",
"eulen.chat.** -> eulen.knowledge.sources",
"eulen.agent.** -> eulen.knowledge.text",
"eulen.memory.** -> eulen.knowledge.text",
"eulen.workspace.** -> eulen.knowledge.text",
# memory-surface
"eulen.chat.** -> eulen.memory.lifecycle",
"eulen.analytics.** -> eulen.memory.models",
"eulen.chat.** -> eulen.memory.models",
"eulen.chat.** -> eulen.memory.service",
```

Each entry keeps the comment conventions the contract file already uses (B5, B8 and so on) for the entries that carry one today.

### 6.3 The gap the scoped form closes

MM §2.3 states that every entry on every surface has an importer outside its package. For the tier, `tests/eulen/test_services.py` holds that by counting. For the block surfaces, nothing does: `eulen.** -> X` also matches `X`'s importers inside its own block. So when the last outside importer goes, the entry stays matched, `unmatched_ignore_imports_alerting = error` never fires, and the module stays published. A scoped entry matches outside importers only. That gives two guarantees with no new test: an entry whose consumer leaves fails the next `lint-imports`, and a block that starts using a published module it was not named for fails until the edit is reviewed (F2, MM §4.2).

Under FD3(a), the plan keeps the `eulen.**` form and the gap stays open. In that case, the claim in MM §2.3 should say it is true but not held.

### 6.4 Proof run against today's code

The three candidate files contain only `[tool.importlinter]` and the three protected contracts, and were run with `lint-imports --config <file> --no-cache` on `caeb51fb`:

| Candidate | Result | What it shows |
|---|---|---|
| Today's 45 modules, scoped (74 entries) | **3 kept**, 40 + 93 + 6 = 139 ignored imports | the scoped form is expressible and describes today exactly |
| Target 38 modules, `eulen.**` form | chat and knowledge **broken** at exactly 13 imports (rows 25, 40, 62, 63, 69–72, 78–80, 90, 91); memory kept | the route list is complete: no other import depends on a module this plan makes private |
| Target 38 modules, scoped (63 entries) | fails on one unmatched entry, `eulen.workspace.** -> eulen.knowledge.ingestion.render` | expected: the route that creates that import (row 78) has not landed |

The full `pyproject.toml` still reports 21 kept, 0 broken.

---

## 7. Work packages

Routes land first, contracts last. That is possible because the `eulen.**` entries on `main` stay matched by internal imports while the routes merge. So no route package edits `pyproject.toml`, and only the final package touches it. Each package keeps behaviour fixed, the routes are mechanical moves, and every one is reversible by revert.

### WP-S2a — chat: `router` and `turn` off the surface

- **Moves.** `SSE_MEDIA_TYPE` and `SSE_HEADERS` go from `chat/router.py` to `chat/streaming.py`. `THREAD_PAGE_SIZE` and `MAX_PAGE_SIZE` go to `chat/schemas.py`. `wire_history` goes from `chat/turn.py` to `chat/service.py`, which gains downward kernel imports only (`inference.context`, `inference.wire`). `chat/router.py`, `chat/turn.py` and `chat/jobs.py` import the moved names from their new homes.
- **Files:** `eulen/chat/{router,streaming,schemas,turn,service,jobs}.py`, `eulen/agent/{router,context}.py`, and the tests that import `wire_history` from `chat.turn`: `tests/eulen/chat/test_dag.py` and `test_compaction.py`. No tool imports `wire_history`. Every module touched is unfingerprinted and none is D7-pending.
- **Route table and OpenAPI.** `MAX_PAGE_SIZE` and `THREAD_PAGE_SIZE` appear in `Query(le=…)` and defaults at `chat/router.py:196` and `agent/router.py:1363`, so the values reach the schema. Moving them by value is byte-neutral, and **F7's proof is required**: dump the flattened route table (path, methods, name, endpoint, `include_in_schema`) and canonical `app.openapi()` JSON on the base commit and on the package head, and show both identical (MM §5.5). The repository has no committed tool for this dump, so the package writes it as a local, uncommitted script, as Phase 0 did.
- **Depends on:** nothing. **Parallel-safe with S2b** (disjoint files).

### WP-S2b — knowledge: the upload door and the batch entry point

- **Moves.**
  - `build_embedder` and `EMBEDDING_BATCH` go from `knowledge/ingest.py` to `knowledge/corpus.py`, beside `EmbedManyFn` and `Embedded`, which they produce. Its dependencies are `inference.client`, `accounts.ledger`, `corpus` and `models`, so it carries no new import into `corpus`. `ingest.py` imports it from there, and `python -m eulen.knowledge.ingest` behaves as before.
  - `chat.ingestion` and `workspace.ingestion` take `Pipeline`, `Extraction` and `GrobidClient` from `ingestion.upload`. `UploadIngestor`'s own fields and `UploadStore.mark_ready` already name those types (`upload.py:204`, `:216`, `:241–242`), so `upload.py` adds the three names to its `__all__`.
  - `workspace.export.pdf_export` takes `render_pages` from `ingestion.render`, where B11 put it. With that, the reason `ocr.py` re-exports `render_pages` (its docstring: "`ingestion.ocr` is the module the knowledge surface publishes") no longer holds. The re-export goes per CLAUDE.md §8.9, and its two remaining users move to `render`: `tools/pixel_retrieval.py:790` and `tests/eulen/knowledge/ingestion/test_ocr.py`.
- **Files:**
  - `eulen/knowledge/{ingest,corpus,reembed}.py` (`reembed.py:28`'s docstring cites `knowledge.ingest.EMBEDDING_BATCH`);
  - `eulen/knowledge/ingestion/{upload,ocr}.py`;
  - `eulen/memory/reembed.py`;
  - `eulen/workspace/{runtime,ingestion}.py`, `eulen/workspace/export/pdf_export.py`;
  - `eulen/chat/ingestion.py`;
  - `tools/{pixel_retrieval,relevance_floor_eval}.py`;
  - `tests/eulen/knowledge/test_ingest_entry_point.py`, whose `build_embedder` tests follow it to `corpus`, and `tests/eulen/knowledge/ingestion/test_ocr.py`.

  None is fingerprinted. `chunking.py` and `source.py`, the fingerprinted ingestion modules, are not touched.
- **Single-owner file:** `eulen/worker.py:114` imports `build_embedder` from `knowledge.ingest`. Pointing it at `corpus` is a one-line request to the worker's owner (F5). It is not functionally required, because `ingest` still binds the name. But leaving a role importing a corpus function through the batch entry module would keep a pointer that no longer describes where the function lives.
- **Route table and OpenAPI:** no router touched. **Depends on:** nothing. **Parallel-safe with S2a.**

### WP-S2c — knowledge: `library` and `firecrawl` off the surface

- **Moves.**
  - `unavailable_scope_ids`, with `_standing_for` and the `_LIBRARY_ITEMS` table clause it shares with `resolve_scope`, goes from `knowledge/library.py` to `knowledge/scope.py`. `library.py` imports the helper back. `scope.py` gains `sqlalchemy` and `knowledge.models`, whose only Eulen import is `data.base`, so no cycle forms. `scope` is outside the `retrieval-sources` independence list, so `library` may import it.
  - `RETRIEVABLE_KINDS` goes from `library.py` to `knowledge/models.py`, beside `DocumentKind`.
  - `AgentRuntime.firecrawl` and `TaskCollaborators.firecrawl` are removed. Both are always assigned `knowledge.firecrawl` (`agent/runtime.py:134`, `worker.py:849`), so they duplicate a field the same objects already hold. The readers use `runtime.knowledge.firecrawl` and `collaborators.knowledge.firecrawl` instead (`agent/router.py:748`, `agent/tasks.py:1008`).
- **Files:**
  - `eulen/knowledge/{library,scope,models}.py`;
  - `eulen/chat/conductor.py`;
  - `eulen/workspace/card_generation.py` †;
  - `eulen/agent/{runtime,tasks †,router}.py`;
  - tests: `tests/eulen/knowledge/test_library.py` and `test_library_scopes.py` (`unavailable_scope_ids`), and `tests/eulen/agent/test_run_recovery.py` and `test_task_jobs.py`, whose four `firecrawl=` doubles move onto their `knowledge` doubles. Every other construction site of either dataclass must be found by grep, not by a targeted selection (the lesson of PR #28's doubles).
- **Single-owner file:** `eulen/worker.py:849` drops `firecrawl=knowledge.firecrawl`, a one-line request to the worker's owner.
- **Hold record:** `agent/tasks.py` and `workspace/card_generation.py` are D7's modules awaiting D9's run (`AWAITING_CALIBRATION`, `tests/eulen/test_blocks.py:575`). See §8.
- **Route table and OpenAPI.** `agent/router.py:748` is inside a handler. Its behaviour is unchanged, but F7's dump is cheap and the package edits a router module, so run it.
- **Depends on:** S2a, which edits `agent/router.py` at line 85, a different hunk, and S2b, which edits `worker.py`. Sequencing after both avoids rebasing over shared files. If the worker's owner takes both one-line `worker.py` edits in one change, S2c can run beside S2b and merge after S2a.

### WP-S2z — the contracts and the record (single owner, last)

- **Files:** `pyproject.toml` (the three surface contracts, §6.1, plus §6.2 under FD3(b)) and `EULEN_MODULAR_MONOLITH.md`: §2.3's counts, §3.2's table and "target interface" column, §8.2's WP-S row, and the status line.
- **Depends on:** S2a, S2b and S2c all merged. Under FD3(b), any new consumer that appears before S2z merges shows up as an unmatched or broken entry in its own run.

### Shared and single-owner files at a glance

| File (F5 owner) | S2a | S2b | S2c | S2z |
|---|---|---|---|---|
| `pyproject.toml` | — | — | — | contracts |
| `config/base.py` | — | — | — | — |
| `eulen/registry.py`, manifests | — | — | — | — |
| `eulen/main.py`, `eulen/scheduler.py` | — | — | — | — |
| `eulen/worker.py` | — | l.114 import | l.849 kwarg | — |
| Entry points `python -m eulen.knowledge.ingest`, `python -m eulen.memory.reembed` | — | import moves; behaviour fixed | — | — |
| Alembic revisions, `migrations/env.py` | — | — | — | — |
| `eulen/agent/router.py` (block file, shared) | l.85 | — | l.748 | — |

**Block `needs` are unchanged.** Every importer keeps at least one import of the block it imports today: agent keeps `knowledge.runtime`, memory keeps `knowledge.corpus`, workspace keeps `knowledge.corpus`, chat keeps many. So `tests/eulen/test_block_needs.py` and every manifest stay as they are.

### Verification each package runs (local, bounded, no Actions)

1. `ruff check`, `ruff format --check`, `mypy` as CI invokes it (`--all-groups`), and `lint-imports` (21 kept).
2. The tests named under each package, plus the suites of every module whose imports change. **Locally, only service-free tests run.** This machine has no Postgres, Redis, Docker or WSL (§12.1), so every Postgres-, Redis- or bucket-backed test skips here and is proved in CI only. The PR gate runs the Postgres- and Redis-backed ones. The bucket-backed files it ignores get the one approved dispatch of §12.1.
3. For S2a and S2c, F7's route-table and OpenAPI identity.
4. `python -m tools.model_experience .` and `tests/tools/test_economics_calibration.py -k shipped_record` stay green. For S2a, S2b and S2z this proves no fingerprinted byte moved. For S2c, see §8.

---

## 8. The hold record and D9's paid run

The record fingerprints the full LF-normalised bytes of every module in `[tool.eulen.model_experience].paths` (`tools/economics_calibration.py:407–422`). On `caeb51fb` the shipped record is fresh.

| Fingerprinted, in or beside these blocks | Role in this plan |
|---|---|
| `knowledge/routing.py`, `passages.py`, `citations.py`, `external/boundary.py`, `memory/lifecycle.py` | public, untouched |
| `knowledge/ingestion/chunking.py`, `ingestion/source.py`, `chat/compaction.py` | not on any cross-block edge; untouched |
| `chat/titles.py`, `chat/attachment_context.py`, `agent/{council,deep_research,research_tools,skills,toolloop}.py`, `retention/recap.py` | importers (‡ in §5); every module they import stays public, so none is edited |
| D7's three, awaiting D9's run: `agent/tasks.py`, `workspace/card_generation.py`, `workspace/drafting.py` | **S2c edits the first two** (rows 63 and 91) |

- **Why S2c lands before D9's run.** D9's one calibration run at the end of Phase 1 moves D7's three into `paths` (MM §7). After that run, any edit to `agent/tasks.py` or `workspace/card_generation.py` stales the record it just bought, and refreshing it costs another paid run (about $0.62 and 1.5 runner-hours per this project's last measurement). Before the run, the same edit is free, because the run measures whatever tree it is given. **Recommendation (FD4):** schedule D9's run after S2c merges.
- **If D9 must run first,** split the two edits out of S2c: `firecrawl` stays public and `card_generation` keeps importing `library`, for 40 public modules instead of 38. They can follow at the next re-measure, or under D9(b)'s reconciliation path if an extractor covers those modules.
- **Nothing in the plan touches a settings field** in `holds.py`'s token-shape list, so the settings half of the fingerprint is also unaffected.

---

## 9. Risks

| Risk | Where | Mitigation |
|---|---|---|
| A double constructs `AgentRuntime` or `TaskCollaborators` with `firecrawl=` and its `knowledge` double lacks `.firecrawl` | S2c | every site is listed in §12.2; a leftover keyword fails `mypy` (`call-arg`, which the sites' `type: ignore[arg-type]` does not cover) and raises `TypeError` at construction |
| A re-export does not stop a caller importing any other name in `ingestion.upload`'s namespace | S2b | Python cannot prevent it; `__all__` states the door's vocabulary, which this codebase already treats as the public surface (`writer_content`, 62b3a957) |
| `unavailable_scope_ids` carries the no-probe rule ("one answer for every reason") | S2c | moved verbatim with `_standing_for`; `test_library_scopes.py` and `test_library.py` move their imports, not their assertions; needs Postgres |
| Storage-backed tests the PR gate skips | S2b, S2c | dispatch the skipped files on the PR head, with the founder's approval (paid) |
| Route-table or OpenAPI drift from moved constants | S2a, S2c | F7 dump; the values move, they do not change |
| Under FD3(b), every new consumer of a published module needs a `pyproject.toml` edit by its owner | S2z onward | the same rule F2 already sets for growing a surface; the cost is one reviewed line |
| Between the route merges and S2z, nothing stops a new import of a module about to go private | S2a–S2z window | S2z's run catches it as a broken contract; the window is short |
| Removing `knowledge.ingest` from `workspace.runtime`'s and `memory.reembed`'s imports changes their import closure | S2b | the change can only shrink the closure; no import-time claim is made without measuring it |
| D9's run scheduled before S2c | §8 | FD4 |

---

## 10. Open founder decisions

| ID | Decision | Options | Recommendation |
|---|---|---|---|
| FD1 | The target layout | (a) the evidence-based 38 of §4; (b) MM §3.2's targets, which need ports or facades for 19+ downward imports and cannot make the two chat ports private (§4.4) | **(a)**, and MM §3.2's target column is rewritten to match in S2z |
| FD2 | `memory.lifecycle` | (a) stays public as the judge's vocabulary `chat.jobs` drives (B7's actual resolution); (b) a new memory operation takes over the judge's orchestration from `chat.jobs` (prompt, structured parse, apply), with `chat` passing the metered call in, and `lifecycle` goes private | **(a)**. (b) moves code around a paid post-turn call to remove one module, and needs its own cost proof. `lifecycle.py` itself would not change under either option |
| FD3 | The surface contracts' form | (a) keep `eulen.** -> X`; (b) name each entry's consumer blocks for chat, knowledge and memory (§6.2), which closes §6.3's gap | **(b)** for these three block surfaces; the kernel and tier surfaces serve every block and stay as they are |
| FD4 | Order relative to D9's paid calibration run | (a) S2c merges before the run; (b) the run goes first and S2c's two D7-pending edits wait (40 modules, not 38) | **(a)** |
| FD5 | `eulen/data/migrations/env.py` imports every block's models outside the contracts' view (§2) | (a) record it in MM §2.5 as Alembic's composition root, invisible to grimp by construction; (b) bring it into the graph, which means placing it in `layers` and listing it as an allowed importer on every surface | **(a)**. It is a script Alembic runs, not a module any process imports, and (b) would edit every contract to describe it |

---

## 11. Findings surfaced while planning (CLAUDE.md §8.8)

1. **MM §2.3's claim is not held by any tool for block surfaces** (§6.3). Resolved by FD3(b). Under FD3(a), S2z rewrites the claim.
2. **`migrations/env.py` is outside grimp's graph** (§2). Escalated as FD5.
3. **The brief's surface count does not reproduce** on `caeb51fb` (§1). Flagged for the founder to confirm the intended cut. This plan uses the measured 45 modules and 139 edges.
4. **Two docstring pointers go stale once S2b lands:** `knowledge/ingestion/ocr.py`'s reason for re-exporting `render_pages`, and `knowledge/reembed.py:28`'s citation of `knowledge.ingest.EMBEDDING_BATCH`. Both are corrected inside S2b, not left behind.
5. **The PR gate's ignore count is stated wrongly in two places** (§12.6). Escalated to the `ci.yml` owner.

---

## 12. Addendum — review round 1 (2026-11-01)

### 12.1 Local test capability, and the one paid dispatch

**What this machine supports, checked rather than assumed:**
- no Postgres service, and no `C:\Program Files\PostgreSQL`, which the October private-copy recipe copied from;
- no Redis service or binary;
- no `docker`;
- WSL not installed ("The Windows Subsystem for Linux is not installed").

The fixtures skip without their service: `postgres_url` and `redis_url` without `DATABASE_URL` and `REDIS_URL` (`tests/conftest.py:193–195`, `:313–315`), and `object_storage_environment` without the four bucket variables (`:371–372`). This matches the standing rule: fast, service-free tests run locally, and everything backed by a service runs in CI. So **storage-backed tests skip locally and are proved in CI only.**

**A sample run here,** six service-free files plus `knowledge/test_library_scopes.py` (`pytest -r s`, no services): 66 passed, 8 skipped in 2.7 s. All 8 skips are `test_library_scopes.py` ("DATABASE_URL is not set"). In other words, the no-probe tests S2c depends on cannot run on this machine.

**Classification.** A test file is in scope when it imports a module the package edits or names a moved symbol. Its needs are the storage fixtures its tests reach through the fixture graph, read from source as `tests/eulen/test_ci_live_provider.py` does. A "storage" file still runs its service-free tests locally. "PR gate" means `Test (pull request)`, which has Postgres (`pgvector/pgvector:pg18`) and Redis services but no bucket.

| Package | Service-free (run locally) | Storage, run by the PR gate | Storage, **ignored** by the PR gate (needs the bucket) |
|---|---|---|---|
| S2b (63 files) | 12: `knowledge/external/test_pdf.py`, `knowledge/ingestion/test_{bakeoff,capture_advisory,checkpoint,ocr_window,pipeline,pipeline_closure,upload_logic}.py`, `memory/test_reembed_command.py`, `workspace/export/test_{export_text,pdf}.py`, `tests/tools/test_ocr_bakeoff.py` | 39: `agent/test_{research_jobs,research_tools,run_lifecycle,shared_threads,study_groups}.py`, `chat/test_{grounded_turn,ingestion_failures,jobs,route_edges,turn_library_scope}.py`, `knowledge/external/test_materialise.py`, `knowledge/ingestion/test_{ocr (Redis only),pages,runtime}.py`, `knowledge/test_{candidate_recall,citation_authorization,corpus,ingest_entry_point,library,library_scopes,licence_gate,lifecycle,page_ranking,stalled_ingestions,visual_page_source}.py`, `memory/test_{memory,reembed}.py`, `workspace/test_{cards_routes,drafting_routes,indexing,library,library_import_lifecycle,library_lifecycle,pagination_lists,reference_connection_jobs,writer,writer_citations,writer_routes}.py`, `tests/tools/test_pixel_retrieval_arms.py` | **12**: `chat/test_ingestion.py`, `knowledge/ingestion/test_batch.py`, `knowledge/ingestion/test_jobs.py`, `knowledge/test_jobs.py`, `workspace/test_erase.py`, `workspace/test_export_formats.py`, `workspace/test_export_lifecycle.py`, `workspace/test_exports.py`, `workspace/test_library_ingestion.py`, `workspace/test_library_routes.py`, `workspace/test_reference_import_jobs.py`, `workspace/test_reference_manager_routes.py` |
| S2c (25 files) | 4: `chat/test_broker_degradation.py`, `chat/test_reattached_outcomes.py`, `knowledge/test_scope.py`, `workspace/test_card_generation.py` | 21: `accounts/test_authorization.py`, `agent/test_{group_limits,group_routes,research_jobs,research_routes,research_tools,run_recovery,shared_threads,skill_privacy,skill_routes,study_groups,task_jobs,task_routes}.py`, `chat/test_turn_queue.py`, `knowledge/test_{library,library_scopes,runtime (Redis only),visual_page_source}.py`, `test_worker.py`, `workspace/test_card_sets_from_tasks.py`, `workspace/test_cards_routes.py` | **0** |

The paths are relative to `tests/eulen/` unless prefixed `tests/`. S2a, measured the same way, has one ignored file, `workspace/test_exports.py`, which is already in S2b's twelve.

**The S2b ingestion files are not run locally by this plan.** `test_pipeline*.py` and `test_bakeoff.py` load the parser stack, and this machine has crashed under unbounded local runs before. Each runs alone, bounded by a timeout, or goes to CI.

**Minimum paid dispatch: one run.**
- **Head:** a `verify/wp-s2` branch that merges the S2a, S2b and S2c heads after each one's PR gate is green. `verify/*` has run against the `ci` environment before (run 40890174387). Pushing it starts nothing, because `ci.yml`'s `push` trigger is `main` only.
- **Command:** `gh workflow run ci.yml --ref verify/wp-s2 -f tests="<the 12 files above>"`.
- **Pass:** green, with 0 skipped among those files (`-r s` prints any skip).
- **Cost:** comparable scoped dispatches (runs 40443938720 and 40807768494) took about 15 minutes wall-clock and 16–19 runner-minutes across Lint, Audit, Type check, Test, Build and Evidence, with no inference spend: no live-provider module is selected, and calibration is off. The only external activity is a handful of bucket operations. Neither the repository nor this project's records state a dollar rate per runner-minute, so the estimate is given in runner-minutes.
- **Approval:** needs the founder's go before it is dispatched. Nothing has been triggered.

If the founder prefers one run per package, it is one run for S2b, because S2c needs none and S2a's file is in S2b's set. But S2a's change to `test_exports.py`'s subject is then unproved until S2a is in a dispatched head, which is why the combined branch is recommended.

### 12.2 S2c hardening

**Every construction and reader site** (grep over `eulen/`, `tests/` and `tools/`, `AgentRuntime(`, `TaskCollaborators(`, `\.firecrawl\b`, `replace(`):

| Site | What it does | Change |
|---|---|---|
| `eulen/agent/runtime.py:127` (`build_agent_runtime`) | constructs `AgentRuntime(…, firecrawl=knowledge.firecrawl)` (l.134) | drop the keyword |
| `eulen/worker.py:843` | constructs `TaskCollaborators(…, firecrawl=knowledge.firecrawl)` (l.849) | drop the keyword (worker owner) |
| `tests/eulen/agent/test_run_recovery.py:360` | `AgentRuntime(…, firecrawl=None)` (l.367); nothing in recovery reads it | drop the keyword |
| `tests/eulen/agent/test_task_jobs.py:237` (`_collaborators`) | `TaskCollaborators(…, knowledge=replace(runtime.knowledge, ladder=…), firecrawl=chosen)`, where `chosen` may be a double that differs from `runtime.knowledge.firecrawl` (l.236, l.242–243) | `knowledge=replace(runtime.knowledge, ladder=ladder or _ladder(chosen), firecrawl=chosen)`, and `chosen = firecrawl if firecrawl is not None else runtime.knowledge.firecrawl`. That keeps the double where `tasks.py:1008` now reads it |
| `eulen/agent/router.py:748` | reads `runtime.firecrawl.is_configured` | `runtime.knowledge.firecrawl` |
| `eulen/agent/tasks.py:1008` † | reads `collaborators.firecrawl` | `collaborators.knowledge.firecrawl` |
| `tests/eulen/agent/test_task_routes.py:140` | monkeypatches `FirecrawlClient.is_configured` on the class | unchanged: the same class is reached through `knowledge.firecrawl` |
| `tests/eulen/agent/conftest.py:172` and the `agent` fixtures | build through `build_agent_runtime` | follow the builder |

No tool constructs either class, and the only `replace()` of either is the `test_task_jobs.py` row. **Both safety nets fire on a missed site.** `mypy --strict` reports a removed keyword as `call-arg`, which the test sites' `type: ignore[arg-type]` does not suppress, and a frozen dataclass raises `TypeError` on an unexpected keyword at construction.

**The verbatim check for `unavailable_scope_ids`,** run in the package and pasted into the PR description, follows B11's "byte-identical by AST" precedent (MM §4.3). Parse `knowledge/library.py` at the base commit and `knowledge/scope.py` at the head. Then require `ast.dump(node, include_attributes=False)` to be equal for three nodes: the `unavailable_scope_ids` and `_standing_for` function definitions and the `_LIBRARY_ITEMS` assignment. Docstrings are included in the comparison. Also require that `resolve_scope`'s dump is unchanged in `library.py` and that `library.py` at the head defines none of the three. `_standing_for` keeps its name, so the move stays verbatim, and `library.py` imports it from `scope`.

**The assertions-unchanged check.** Read `tests/eulen/knowledge/test_library.py` and `test_library_scopes.py` at the base commit, apply exactly one textual substitution, `library.unavailable_scope_ids` → `scope.unavailable_scope_ids`, and parse. Then require the same set of test and fixture functions as the head, with an identical `ast.dump` for every one. Only the import block may differ. The tests stay in their files. These are the no-probe rule's tests (`test_library.py:844–903`, `test_library_scopes.py:199–213`), and they need Postgres, so the PR gate proves them (§12.1).

**Split fallback if D9 must run first.**
- No reconciliation extractor covers `agent/tasks.py` or `workspace/card_generation.py` (`_MODEL_FACING`, `tools/economics_calibration.py:996`). So once D9 has listed them, any edit to either needs a paid re-measure.
- Neither `library` nor `firecrawl` can go private without one of those two edits: `card_generation` imports `library` and `tasks` imports `firecrawl`.
- **The fallback is therefore to defer S2c whole.** S2z narrows to **40** modules (chat 8, knowledge 29, memory 3), and a follow-up S2c plus S2z′ lands with the next re-measure.
- Optionally, S2c's parts that touch no D7 file can land before D9 to shrink the later diff: the `scope` move and `chat/conductor.py`, and `AgentRuntime.firecrawl`. That narrows nothing on its own.

### 12.3 The route-table and OpenAPI tool

- **Path:** `tools/route_surface.py`, with `tests/tools/test_route_surface.py`. **Owner:** S2a, the first package that needs F7. S2c reuses it.
- **How it is run:** `python -m tools.route_surface dump OUT.json` in a checkout of each tree (base and head, for example two worktrees), then `python -m tools.route_surface compare BASE.json HEAD.json`. It exits 0 on identity, and otherwise prints JSON pointers to each difference (at most 50) and exits 1.
- **What it reads:** `create_app(load_settings(Environment.TEST))`, without a lifespan, so nothing connects (as `tests/eulen/test_main.py:239` already does). FastAPI 0.143 keeps each included router as one `app.routes` entry (`original_router`). A naive walk sees 22 entries; the first prototype did exactly that. So the tool flattens the tree the way `tests/eulen/accounts/test_authorization.py:98`'s `_walk` does.
- **Output:** JSON holding, per route in mount order, `router`, `kind`, `path` (with prefix), sorted `methods`, `name`, `endpoint` (`module:qualname`) and `include_in_schema`; the OpenAPI document; and the SHA-256 of that document serialised exactly as Starlette's `JSONResponse` serves it (`ensure_ascii=False`, `separators=(",", ":")`, key order kept). So "identical" means byte-identical as served.
- **Dependencies:** stdlib, `fastapi`, `config`, `eulen.main`. Nothing new.
- **Prototype run on `caeb51fb`** (scratchpad, not committed): **140 routes across 19 routers** (137 `APIRoute`, 3 `Route`; 124 in schema; 94 OpenAPI paths), OpenAPI SHA-256 `a286c8a5…3cb4`. That matches MM §5.5's 140 routes and 19 routers. Two dumps compared identical. A copy with one route name and one OpenAPI leaf changed exited 1, naming `/routes/5/name` and `/openapi/info/version`.
- **Its test,** service-free: two dumps are equal; `compare` flags a mutated route field and a mutated OpenAPI leaf, with exit codes 0 and 1. It is needed because `[tool.coverage.run]` measures `tools/` against the 95 % floor, `mypy --strict` covers `tools/`, and the dead-code gate reads it.

**The surface-measurement scripts: not committed, by recommendation.** Under FD3(b), the scoped contract is the standing measurement: `unmatched_ignore_imports_alerting = error` fails an entry whose consumer left, and `lint-imports` prints the ignored-import counts §6.4 cites. A second tool would restate it. Under FD3(a), commit one `tools/surface_edges.py` (grimp plus AST edges, and the names used) with a test, owned by S2z. The scratchpad that holds the current scripts is volatile: a restart empties it. If the founder wants §5's table regenerable before S2z, the scripts can be added to this plan branch as evidence (under `eval/`), not as shipped tools.

### 12.4 A guard on `migrations/env.py` (supports FD5(a))

The existing test, `tests/eulen/test_package_layout.py::test_the_migration_environment_imports_every_mapped_model`, holds completeness: every mapped table is in `MAPPED_MODELS`. Nothing holds the converse, that `env.py` imports nothing else from the application.

**Proposed:** `test_the_migration_environment_imports_only_mapped_models`, beside it in the same file, owned by S2z. It reads `env.py` by AST, never importing it (its existing helper explains why), and asserts four things:

1. Every `eulen` import is a module-level, absolute `from … import`; there is no `import eulen…` form.
2. Names from `eulen.data.base` ⊆ `{"Base"}`, and names from `eulen.data.engine` ⊆ `{"DatabaseNotConfiguredError", "normalise_database_url"}`.
3. Every other imported name, looked up on its module, is a class that subclasses `eulen.data.base.Base` and has `__table__`.
4. The set of imported model names equals `MAPPED_MODELS`.

Each failure names the line and symbol. **The prototype** (scratchpad) holds on `caeb51fb`. Given a copy with `from eulen.chat.service import readable` inserted, it reports `l.70: eulen.chat.service.readable is not a mapped model`. It is service-free and costs one import of the model modules, which the neighbouring test already pays.

### 12.5 The brief's "33 modules / 72 places"

**It cannot be determined from the code.** The surface measures the same at `a820890b`, `ee6b8e9b` (#78, WP-S), `6ee0404a` (#84) and `caeb51fb`: 45 modules and 139 edges. Searching every combination found no exact match. The combinations were five importer sets (all blocks, blocks plus roles, top tier, top tier plus roles, chat/knowledge/memory), the seven non-empty subsets of the three target blocks, four exclusions (none, table modules, ports, both), and six units (edges, statements, names, block→module pairs, importing modules, files). The closest results:
- 33 modules / 73 edges, with importers "top tier plus process roles" and targets "knowledge and memory". No sensible reading produces that cut.
- Among readings someone might have intended: the top tier into all three blocks, table modules excluded, gives 33 modules / 76 edges / 75 statements.
- Today's block→module pairs number 74.

### 12.6 One more finding (CLAUDE.md §8.8)

`ci.yml`'s comment ("Seventeen modules … sixteen reach `object_storage_environment`") and the `CREDENTIAL_MODULES` docstring in `tests/eulen/test_ci_live_provider.py` ("Sixteen … The seventeenth") undercount by one. The set holds **18**: 17 bucket-backed modules plus `test_live_provider.py`. The guard test passes (23 passed locally), because it compares sets, not prose. The fix is two numbers. `ci.yml` is a workflow file, so the fix belongs to its owner. It is escalated here rather than edited, because this task is planning only.
