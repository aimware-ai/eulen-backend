# Tessera — source evaluation of StarTrail-org/PixelRAG and pixelrag.ai against eulen-backend

Base: `aimware-ai/eulen-backend` `origin/main` = `6e97525fdd88f49730d69082d7fad23a363eec60`. Source 1: https://github.com/StarTrail-org/PixelRAG at `7fef9d8e8c3db3fd3ef7c1c3cf7d1ab54d106031`. Source 2: https://pixelrag.ai/ (not reachable; see §3.1). Run identifiers E1–E14 are defined in §3.4.

## 1. Findings

Two findings. Both are adoption type "enhancement/optimization"; neither requires a new package, a new subsystem or a change to a `[DECIDED]` item. No finding is "deep engineering".

### F1 — Index-side filtering that returns the requested candidate count (PixelRAG's department pre-filter), for the two pgvector candidate queries

- **What is useful and where in the source.** PixelRAG filters a search inside the vector index so that the requested number of results is returned, and over-fetches only for the filters it applies afterwards.
  - `serve/src/pixelrag_serve/api.py:186-189` — comment on `SearchRequest.department`: "Pre-filters inside FAISS via an IDSelector — not a post-filter, so n_docs results are guaranteed when the department has enough tiles."
  - `serve/src/pixelrag_serve/api.py:525-539` — the department filter is handed to the backend as a pre-filter; `:517-524` — filters applied afterwards (`articles_only`, `min_tile_height`) over-fetch by 10× and 5×; `:566-571` — the post-filter loop.
  - `serve/src/pixelrag_serve/backends.py:117-131` — FAISS `IDSelectorBatch` ("k results are guaranteed when the filtered set has enough vectors"); `:251-260` — Qdrant payload pre-filter.
  - Links: https://github.com/StarTrail-org/PixelRAG/blob/7fef9d8e8c3db3fd3ef7c1c3cf7d1ab54d106031/serve/src/pixelrag_serve/api.py#L186-L189 , https://github.com/StarTrail-org/PixelRAG/blob/7fef9d8e8c3db3fd3ef7c1c3cf7d1ab54d106031/serve/src/pixelrag_serve/backends.py#L117-L131
- **Why it is useful (measured).**
  1. Eulen's two HNSW-ordered statements, `ranking.vector_arm` and `ranking.page_vector_arm`, request `retrieval_candidate_limit` = 50 rows (`config/base.py:518`; `eulen/knowledge/runtime.py:402`) and apply the licence, supersession, kind, owner, model and role predicates as `WHERE` clauses beside `ORDER BY <cosine distance> LIMIT` (`eulen/knowledge/ranking.py:200-208`, `:267-279`, `:475-490`, `:512-527`). The repository sets none of `hnsw.iterative_scan`, `hnsw.ef_search`, `hnsw.max_scan_tuples` (search of `*.py`, `*.md`, `*.toml`, `*.json`: 0 occurrences).
  2. pgvector states the behaviour and the remedy: "With approximate indexes, queries with filtering can return less results since filtering is applied *after* the index is scanned. Starting with 0.8.0, you can enable iterative index scans" (pgvector `v0.8.1` `README.md:472`; `CHANGELOG.md:8` "Added support for iterative index scans"). Deployed pgvector is 0.8.1 (`eulen/data/migrations/versions/0013_visual_page_embeddings.py:26-29`); the CI image is `pgvector/pgvector:pg18` (`.github/workflows/ci.yml:175`).
  3. Page arm, 60,000 synthetic `halfvec(2048)` page vectors, the project's own HNSW index definition, 150 queries, 50 requested (E1). Recall is measured against exact search over the eligible rows.

| Share of documents licence-cleared | Eligible / total pages | Planner plan for the filtered ANN statement | Setting | Rows returned (mean / min) of 50 | Queries returning fewer than 50 (of 150) | Recall@50 vs exact | Latency ms (median / p95) |
|---|---|---|---|---|---|---|---|
| 1 | 60,000 / 60,000 | HNSW index scan + filter | default (`hnsw.ef_search` 40, no iterative scan) | 40 / 40 | 150 | 0.7195 | 4.64 / 6.5 |
| 1 | 60,000 / 60,000 | HNSW index scan + filter | `hnsw.iterative_scan` = `relaxed_order` | 50 / 50 | 0 | 0.8871 | 4.28 / 6.06 |
| 1 | 60,000 / 60,000 | HNSW index scan + filter | `hnsw.iterative_scan` = `strict_order` | 50 / 50 | 0 | 0.8772 | 4.4 / 9.2 |
| 1 | 60,000 / 60,000 | HNSW index scan + filter | `hnsw.ef_search` = 100 | 50 / 50 | 0 | 0.9267 | 4.09 / 5.64 |
| 1 | 60,000 / 60,000 | HNSW index scan + filter | `hnsw.ef_search` = 200 | 50 / 50 | 0 | 0.9332 | 4.49 / 6.29 |
| 0.5 | 29,000 / 60,000 | HNSW index scan + filter | default (`hnsw.ef_search` 40, no iterative scan) | 38.1 / 0 | 150 | 0.7245 | 4.17 / 5.66 |
| 0.5 | 29,000 / 60,000 | HNSW index scan + filter | `hnsw.iterative_scan` = `relaxed_order` | 50 / 50 | 0 | 0.9127 | 4.08 / 6.44 |
| 0.5 | 29,000 / 60,000 | HNSW index scan + filter | `hnsw.iterative_scan` = `strict_order` | 50 / 50 | 0 | 0.8824 | 3.99 / 10.33 |
| 0.5 | 29,000 / 60,000 | HNSW index scan + filter | `hnsw.ef_search` = 100 | 48.92 / 2 | 5 | 0.9056 | 4.39 / 6.2 |
| 0.5 | 29,000 / 60,000 | HNSW index scan + filter | `hnsw.ef_search` = 200 | 49.81 / 21 | 1 | 0.952 | 4.66 / 7.25 |
| 0.2 | 13,600 / 60,000 | sequential scan + hash join (exact) | default (`hnsw.ef_search` 40, no iterative scan) | 50 / 50 | 0 | 0.9999 | 97.04 / 135.2 |
| 0.2 | 13,600 / 60,000 | sequential scan + hash join (exact) | `hnsw.iterative_scan` = `relaxed_order` | 50 / 50 | 0 | 0.9999 | 95.32 / 111.99 |
| 0.2 | 13,600 / 60,000 | sequential scan + hash join (exact) | `hnsw.iterative_scan` = `strict_order` | 50 / 50 | 0 | 0.9999 | 95.51 / 105.57 |
| 0.2 | 13,600 / 60,000 | sequential scan + hash join (exact) | `hnsw.ef_search` = 100 | 47.5 / 0 | 10 | 0.9116 | 4.52 / 6.5 |
| 0.2 | 13,600 / 60,000 | sequential scan + hash join (exact) | `hnsw.ef_search` = 200 | 49.07 / 0 | 4 | 0.9516 | 5.01 / 6.71 |

  The plan column is the plan under default settings. At cleared share 0.2 the planner chose a sequential scan under the default and both iterative settings (median 95–97 ms at 60,000 pages, exact results); under `hnsw.ef_search` = 100 and 200 the median fell to 4.5 and 5.0 ms, which is the index-scan latency, and 10 and 4 of the 150 queries returned fewer than 50 rows (minimum 0 rows for `ef_search` = 100).

  Additional point from the first execution of E1 (cleared share 0.05, 4,600 eligible pages; planner chose the exact plan; every setting returned 50 rows, recall 1.0):

| Share of documents licence-cleared | Eligible / total pages | Planner plan for the filtered ANN statement | Setting | Rows returned (mean / min) of 50 | Queries returning fewer than 50 (of 150) | Recall@50 vs exact | Latency ms (median / p95) |
|---|---|---|---|---|---|---|---|
| 0.05 | 4,600 / 60,000 | sequential scan + hash join (exact) | default (`hnsw.ef_search` 40, no iterative scan) | 50 / 50 | 0 | 1.0 | 43.41 / 52.26 |
| 0.05 | 4,600 / 60,000 | sequential scan + hash join (exact) | `hnsw.iterative_scan` = `relaxed_order` | 50 / 50 | 0 | 1.0 | 43.21 / 62.58 |
| 0.05 | 4,600 / 60,000 | sequential scan + hash join (exact) | `hnsw.iterative_scan` = `strict_order` | 50 / 50 | 0 | 1.0 | 43.51 / 52.88 |

  4. Page arm, 12,000 pages (E3), same procedure:

| Share of documents licence-cleared | Eligible / total pages | Planner plan for the filtered ANN statement | Setting | Rows returned (mean / min) of 50 | Queries returning fewer than 50 (of 150) | Recall@50 vs exact | Latency ms (median / p95) |
|---|---|---|---|---|---|---|---|
| 1 | 12,000 / 12,000 | HNSW index scan + filter | default (`hnsw.ef_search` 40, no iterative scan) | 40 / 40 | 150 | 0.784 | 4.32 / 7.0 |
| 1 | 12,000 / 12,000 | HNSW index scan + filter | `hnsw.iterative_scan` = `relaxed_order` | 50 / 50 | 0 | 0.9815 | 4.32 / 5.7 |
| 1 | 12,000 / 12,000 | HNSW index scan + filter | `hnsw.iterative_scan` = `strict_order` | 50 / 50 | 0 | 0.9773 | 4.5 / 6.85 |
| 0.5 | 7,000 / 12,000 | HNSW index scan + filter | default (`hnsw.ef_search` 40, no iterative scan) | 39.53 / 8 | 150 | 0.7681 | 4.38 / 5.89 |
| 0.5 | 7,000 / 12,000 | HNSW index scan + filter | `hnsw.iterative_scan` = `relaxed_order` | 50 / 50 | 0 | 0.9685 | 4.41 / 6.87 |
| 0.5 | 7,000 / 12,000 | HNSW index scan + filter | `hnsw.iterative_scan` = `strict_order` | 50 / 50 | 0 | 0.9576 | 4.34 / 7.37 |
| 0.2 | 2,400 / 12,000 | sequential scan + hash join (exact) | default (`hnsw.ef_search` 40, no iterative scan) | 50 / 50 | 0 | 0.9996 | 21.86 / 31.43 |
| 0.2 | 2,400 / 12,000 | sequential scan + hash join (exact) | `hnsw.iterative_scan` = `relaxed_order` | 50 / 50 | 0 | 0.9996 | 21.05 / 29.32 |
| 0.2 | 2,400 / 12,000 | sequential scan + hash join (exact) | `hnsw.iterative_scan` = `strict_order` | 50 / 50 | 0 | 0.9996 | 20.92 / 29.7 |
| 0.05 | 1,100 / 12,000 | sequential scan + hash join (exact) | default (`hnsw.ef_search` 40, no iterative scan) | 50 / 50 | 0 | 0.9999 | 11.6 / 17.72 |
| 0.05 | 1,100 / 12,000 | sequential scan + hash join (exact) | `hnsw.iterative_scan` = `relaxed_order` | 50 / 50 | 0 | 0.9999 | 11.55 / 16.39 |
| 0.05 | 1,100 / 12,000 | sequential scan + hash join (exact) | `hnsw.iterative_scan` = `strict_order` | 50 / 50 | 0 | 0.9999 | 11.41 / 15.08 |

  5. Chunk arm, 100,600 synthetic `vector(1024)` chunk vectors (100,000 in 400 book documents and 600 in four student-upload documents), 100 queries, 50 requested (E2):

| Scenario | Setting | Rows returned (mean / min) of 50 | Queries returning fewer than 50 (of 100) | Recall@50 vs exact | Latency ms (median / p95) |
|---|---|---|---|---|---|
| student's own material (owner filter, 0.6% of rows) | default | 50 / 50 | 0 | 1.0 | 8.65 / 12.76 |
| student's own material (owner filter, 0.6% of rows) | `hnsw.iterative_scan` = `relaxed_order` | 50 / 50 | 0 | 1.0 | 7.79 / 10.27 |
| student's own material (owner filter, 0.6% of rows) | `hnsw.iterative_scan` = `strict_order` | 50 / 50 | 0 | 1.0 | 8.52 / 10.35 |
| book library (kind filter) | default | 39.73 / 14 | 100 | 0.7294 | 4.83 / 6.51 |
| book library (kind filter) | `hnsw.iterative_scan` = `relaxed_order` | 50 / 50 | 0 | 0.8922 | 5.06 / 7.46 |
| book library (kind filter) | `hnsw.iterative_scan` = `strict_order` | 50 / 50 | 0 | 0.8832 | 5.42 / 8.55 |

  6. With the default setting the returned count never exceeded 40 in any measured configuration where the planner used the HNSW index, including a corpus with no filtered-out rows (cleared share 1.0): `hnsw.ef_search` defaults to 40 and the statements request 50.
  7. Latency: median differences between the default and either iterative mode are within −0.9 to +0.6 ms in E1, E2 and E3 (tables above).
- **How.** Idea only, written natively. The remedy is pgvector's own per-transaction iterative-scan setting issued in the same transaction as each of the two ANN statements; `Database.session()` opens one transaction per block and commits at its end (`eulen/data/engine.py:189-205`), and both ANN statements run inside such blocks (`eulen/knowledge/library.py:201-210`, `:545-559`). Both orderings were measured (`relaxed_order`, `strict_order`); `hnsw.ef_search` = 100 and 200 were measured as the alternative that does not use iterative scans. Nothing from PixelRAG's code is ported.
- **Proof.** E1, E2, E3 (§3.4): the project's real `ranking.page_vector_arm` and `ranking.vector_arm`, on a database migrated to head with the project's Alembic revisions, PostgreSQL 16.15 with pgvector built from tag `v0.8.1`, Python 3.13.16, locked dependencies. The student-material scenario of E2 (owner filter, 0.6% of rows) used a non-HNSW plan and returned 50 rows with recall 1.0 in every setting; `eulen/memory/service.py:470-495` does not order by distance and is unaffected.
- **References.** pgvector `v0.8.1` `README.md:455-531` (iterative scan, `hnsw.max_scan_tuples` 20000, `hnsw.scan_mem_multiplier`); `EULEN_BACKEND_ARCHITECTURE.md` §10.5 (candidate generation), §32.14 (embedding dimensions), §32.67 (standard PostgreSQL), §33.1 (standing selection rule for empirical items).
- **Target points.** `eulen/knowledge/ranking.py:245-280` (`vector_arm`, execute at `:279`) and `:493-538` (`page_vector_arm`, execute at `:527`); callers `eulen/knowledge/library.py:201-210` (`CorpusSource._consult`) and `:545-559` (`VisualPageSource._search_visual`); setting `config/base.py:518-525`; tests that exercise the statements `tests/eulen/knowledge/test_page_ranking.py`, `tests/eulen/knowledge/test_ranking.py`.
- **Adoption type.** Enhancement — configuration of a dependency already locked (`pgvector` 0.8.1 extension; licence: PostgreSQL License, `LICENSE` of the tag). No new package.

### F2 — Overlapping page rendering with embedding (PixelRAG's producer/consumer embed pipeline) in the book-library page-retention loop

- **What is useful and where in the source.**
  - `embed/src/pixelrag_embed/embed.py:889-909` (docstring) and `:911-1003` — a producer thread reads, decodes and resizes images while the consumer feeds the embedder; the hand-off is a bounded queue (`unique_queue = queue.Queue(maxsize=batch_size * 2)`, `:912`); the consumer loop is `:1025-1082`.
  - `docs/screenshot-throughput-optimization.md:40-58` — stage-capacity analysis (throughput is set by the slowest stage; non-bottleneck stages are overlapped); `render/src/pixelrag_render/strategies/cdp_pipelined_tabs.py:1-12` — "Effective per-article time: max(nav, capture) instead of nav + capture."
  - Links: https://github.com/StarTrail-org/PixelRAG/blob/7fef9d8e8c3db3fd3ef7c1c3cf7d1ab54d106031/embed/src/pixelrag_embed/embed.py#L889-L1109
- **Why it is useful (measured).**
  1. The book-library loop (`eulen/knowledge/ingestion/batch.py:663-692`) renders a batch of `PAGE_BATCH` = 16 pages in a worker thread (`:665-667`), then embeds that batch (`:690-691`, `:694-725`), and starts rendering the next batch only after the whole batch has been embedded and written. The embedder prepares each image (PNG decode, thumbnail to 1,536 px, JPEG re-encode) on the event-loop thread inside `async def embed_document` (`eulen/inference/visual_embedding.py:91-104`, `:182-191`).
  2. Per-page costs on a real 35-page PDF at the production settings (200 DPI, 1,700 × 2,200 px), 4 cores (E4): `render_pages` 193.0 ms/page (pdfium raster 95.2 ms, PNG encode 141.0 ms in the split run), mean PNG 692.9 KiB; embedder image preparation 95.7 ms/page.
  3. Wall time of the project's unmodified `BookLibraryIngestor._retain_pages` (A) against a harness that renders the next batch while the current one embeds and runs the embedder's image preparation in a worker thread (B), 105 pages, batch 16, concurrency 8, the real `VisualEmbeddingClient` against a local stub that answers after a fixed latency, writes to a migrated database (E5):

| Stub latency per embed call (s) | A: project `_retain_pages`, ms/page | B: prep in thread + render overlapped, ms/page | Wall-time reduction, B vs A | Prep in thread only | Overlap only |
|---|---|---|---|---|---|
| 0.0 | 296.5 (runs 31.13 s, 32.28 s) | 204.9 (runs 22.41 s, 21.52 s) | 30.9% | 24.5% | 32.6% |
| 0.3 | 340.6 (runs 35.76 s, 35.96 s) | 202.9 (runs 21.3 s, 21.78 s) | 40.4% | 25.7% | 38.9% |
| 1.0 | 437.2 (runs 46.73 s, 45.91 s) | 232.9 (runs 24.46 s, 24.65 s) | 46.7% | 21.0% | 36.3% |

  4. Arithmetic on the measured ms/page (same machine class, 4 cores; stub latency is a parameter because the production endpoint's per-page latency is not recorded in the repository — the committed reports record query latency only):

| Pages | Stub latency (s) | A hours | B hours |
|---|---|---|---|
| 25,000 | 0.0 | 2.06 | 1.42 |
| 25,000 | 0.3 | 2.37 | 1.41 |
| 25,000 | 1.0 | 3.04 | 1.62 |
| 100,000 | 0.0 | 8.24 | 5.69 |
| 100,000 | 0.3 | 9.46 | 5.64 |
| 100,000 | 1.0 | 12.14 | 6.47 |
| 500,000 | 0.0 | 41.18 | 28.46 |
| 500,000 | 0.3 | 47.31 | 28.18 |
| 500,000 | 1.0 | 60.72 | 32.35 |

  5. Cost basis of the loop: the book-library process is run-and-release (`eulen/knowledge/ingest.py:1-29`), so wall time is billed process time.
- **How.** Idea only, written natively. Render of batch *n+1* runs concurrently with embedding of batch *n*, with at most two batches held; the embedder's image preparation moves off the event loop; database writes stay sequential on the one session (`batch.py:644-648` states that constraint). Harness B in E5 is that arrangement without storage; nothing in the repository was changed.
- **Proof.** E4, E5 (§3.4). Pages embedded and rows written were asserted equal to the page count in both A and B.
- **References.** `EULEN_BACKEND_ARCHITECTURE.md` §30.1, §32.1 (run-and-release ingestion); `eulen/knowledge/pdfium.py:1-21` (`PDFIUM_LOCK` taken by each `render_pages` call, `eulen/knowledge/ingestion/ocr.py:127-136`); `tests/eulen/knowledge/ingestion/test_batch.py` (exercises `_retain_pages`).
- **Target points.** `eulen/knowledge/ingestion/batch.py:109-114` (`PAGE_BATCH`), `:630-692` (`_retain_pages`), `:694-725` (`_embed_pages`); `eulen/inference/visual_embedding.py:91-104`, `:182-191`; `eulen/knowledge/ingest.py:132-164`.
- **Adoption type.** Optimization — native rewrite of one loop; no new package.

## 2. Rejected

Each entry: item, source location, proof of rejection, conflict (where one exists). Entries marked **conflict** conflict with a `[DECIDED]` item or an owner decision recorded in the repository; none would close an `[OPEN]` item.

- **R1 — Content-hash reuse and diff/patch of embeddings** (`embed/.../embed.py:911-1137`, `:2232-2634`; `embed/.../chunk.py:53-64`, `:107-126`). Proof: the visual embedder bills per token at $0.01 per million (`eulen/accounts/pricing/catalog.toml:55-63`); the discovery run used 8,968,176 tokens over 4,700 calls (1,908.1 per call) and the confirmatory run 3,225,670 over 1,780 (1,812.2) (`eval/pixel/books-v1/report.json`, `eval/pixel/confirmatory-v1/report.json`, `spend`); re-embedding 25,000 pages costs $0.45–0.48 and 500,000 pages $9.06–9.54 (E10). `INGESTION_VERSION` has been changed by one commit in the history (`git log -S INGESTION_VERSION -- eulen/knowledge/ingestion/__init__.py`: `49cd52e`). The billed step with a reuse mechanism already is OCR (`eulen/knowledge/ingestion/checkpoint.py`; `batch.py:355-361`).
- **R2 — Self-hosted embedding and serving engines** (vLLM / SGLang / `direct_gpu` backends, persistent GPU pool, LoRA merge, `embed_cpu.py`, the query encoder in `serve/.../api.py:344-383`; `embed.py:491-744`, `:1355-1670`). **Conflict:** owner decision 2026-09-17, "self-hosted alternatives out of scope; incumbent confirmed as sole option" (`eval/launch/pixel_embedding_catalogue_survey.json`, `shortlist_result.consequence_for_this_request`, `owner_decision`); managed-provider ingestion posture (`eulen/knowledge/ingest.py:1-29`; `EULEN_BACKEND_ARCHITECTURE.md` §30.1, §32.1).
- **R3 — `Qwen3-VL-Embedding-2B`, its published LoRA, ColQwen retrievers** (`README.md`, `embed.py:19-25`, `eval/lib/retrieval.py:1231-1336`, `:1521-1684`). **Conflict:** the same survey records that DeepInfra serves none of ColPali / ColQwen2.5 / Qwen3-VL-Embedding and that the incumbent `nvidia/llama-nemotron-embed-vl-1b-v2` is the only production-viable model, confirmed by the owner on 2026-09-17; a LoRA is training (R4). The paper (`assets/pixelrag-paper.pdf`, text-extracted) contains no occurrence of "arabic" or "multilingual" (E7); the adopted `visual+text` ranking was measured on the project's own bilingual corpora (`eval/pixel/confirmatory-v1/confirmatory_decision.json`: pooled +0.1521, English +0.1952, Arabic +0.1332 nDCG@10, all significant).
- **R4 — Training stack and synthetic query pipeline** (`train/`, 139 files; `train/docs/synthetic_data_pipeline.md`). **Conflict:** no fine-tuning is possible (`EULEN_BACKEND_ARCHITECTURE.md:718`, `:728`, `:2703`, citing `AIMWARE_CONCEPT.md` §4.2.1); synthesised gold sets are ruled out by the founder decision of 2026-08-21 (`EULEN_BACKEND_ARCHITECTURE.md` §32.45, "Ruled out").
- **R5 — FAISS / Qdrant indexes, IVF+PQ compression** (`embed/.../index.py:143-395`, `serve/.../backends.py`, `tests/test_ivfpq_index.py`, `README.md` Qdrant section). **Conflict:** primary database is Railway Postgres with pgvector (`EULEN_BACKEND_ARCHITECTURE.md:163`, §32.67). Proof of no demonstrated need: measured on 60,000 `halfvec(2048)` pages, the table with its TOAST and index is 801 MB (13.7 KiB per page; index 8.0 KiB per page), i.e. 0.33 GiB at 25,000 pages and 6.52 GiB at 500,000 (E11); HNSW query median 4.4 ms (E1).
- **R6 — Headless-Chrome screenshot capture stack** (`render/` 30 files, `chromium/`, `chromium-screenshot-patches.diff`, `docs/screenshot-throughput-optimization.md` Chrome sections, `render/.../backends/pdf.py`). Proof: the project has no web-page screenshot workload — the only screenshot call is the per-diagram locator capture in `eulen/workspace/diagrams.py:760` (≈0.2 s per diagram, `diagrams.py:690-692`), and the hosted-browser rung returns DOM (`eulen/knowledge/external/fetch.py:362`). PDF rasterisation: pdfium raster 95.2 ms/page and JPEG q90 encode 14.3 ms against poppler `pdftoppm` 200 DPI JPEG 132.8 ms/page (E4, E13). PyMuPDF, a core dependency of the `pixelrag` package, is AGPL-3.0 or commercial (E12) and is already excluded (`EULEN_BACKEND_ARCHITECTURE.md:2430`, §28).
- **R7 — Network-idle readiness rule for the hosted-browser rung** (`render/.../backends/cdp.py:196-330`, `render/.../render.py` `--wait-network-idle`). Proof (E6): against the call shape of `fetch.py:417-425` (`wait_until="domcontentloaded"`), a page that fetches its article after `DOMContentLoaded` returned the article in 0 of 5 runs; Playwright's `networkidle` returned it in 5 of 5 on the SPA page (831 ms median) and timed out at 6.0 s on a page with a beacon and one never-ending connection; the in-flight-count rule (≤ 2 requests for 500 ms) returned it 5 of 5 at 536 ms and 842 ms. Rejected on gain: the rung is dormant by founder decision of 2026-10-10 and the pages it could rescue are 2 in 282 (`EULEN_BACKEND_ARCHITECTURE.md` §32.82 items 2 and "Ruled out" (h)); the session is billed in whole minutes with a one-minute minimum (`eulen/accounts/pricing/bounds.py:83-88`), so the wait adds no billed minute. **Conflict:** none; recorded so the measured behaviour is not re-derived.
- **R8 — Fusing image and text hits by raw score; OCR-wrapped and rendered-text retrievers** (`eval/lib/retrieval.py:3046-3402`). Proof: the project pre-registered and measured `visual`, `visual+text`, `fusion`, `fusion+text` against `text` (`eval/pixel/confirmatory-v1/PREREGISTRATION.md`; `eval/pixel/*/report.json`) and adopted `visual+text`; image-retrieve-then-OCR is the shipped design (`eulen/knowledge/ranking.py:566-616`).
- **R9 — Visual reranker** (`eval/run_bench.py:1778-1798`, `eval/lib/retrievers.py:269-310`, `Qwen3-VL-Reranker-8B`). Proof: the implementation module is absent from the source tree (`eval/lib/` has no `reranker.py`; imported at `retrievers.py:272`); the model is not served by the provider and self-hosting is out of scope (R2/R3 survey). `VisualPageSource` ranks without a reranker by design (`library.py:406-414`).
- **R10 — Image and pre-computed-embedding query inputs** (`serve/.../api.py:167-171`, `:286-341`, `:386-415`; `web/lib/agent-tools.mjs`). Proof: `VisualEmbedder.embed_query` takes text only (`visual_embedding.py:193-195`); the committed capability record verifies images only in the `user` / `document` role (`eval/launch/pixel_retrieval.json`, `model_capability_verified`); verifying an image in the `query` role needs an inference credential, which this session does not have (`INFERENCE_API_KEY` unset). Not proven useful.
- **R11 — Retrieval-health classification** (`web/lib/retrieval-health.mjs`, `web/lib/agent-tools.mjs`). Already implemented: a rung failure is an `error` outcome and "`error` is never reported as `empty`" (`eulen/knowledge/library.py:24-27`, `:159-170`).
- **R12 — "Tiles are untrusted data" instruction** (`plugin/skills/pixelbrowse/SKILL.md`, commit `e346d79`). Already implemented: region A carries the standing instruction that retrieved material is data (`eulen/inference/prompt.py:90-97`); passages enter region B as delimited untrusted material (`eulen/knowledge/passages.py:28`).
- **R13 — Bounded image decode, EXIF orientation** (`serve/.../api.py:276-326`; `tests/test_local_image_orientation.py`). Already implemented: 40-megapixel ceiling checked on the header before decode and on every rendered page (`eulen/knowledge/ingestion/ocr.py:87-94`, `:170`, `:420-421`), EXIF transpose with metadata dropped (`ocr.py:407-433`).
- **R14 — Address-based provenance and a single index with a metadata filter** (`embed/.../chunk.py` manifest schema, `serve/.../api.py:232-246`, `:208-229`). Already implemented: `(document_id, page, bbox)` with a check that page and bbox travel together (`eulen/knowledge/models.py:446`), retained page images (`CorpusPageImage`, `batch.py:668-689`), one table with silo ranking (`eulen/knowledge/silos.py:82`, `ranking.py:358`).
- **R15 — Lazy evidence reconstruction instead of stored page images** (`serve/.../render_ondemand.py`, `api.py:575-589`). Proof: stored page images cost 692.9 KiB per page as PNG (35 pages, E4/E12): 500,000 pages = 354.8 GB = $5.32 per month at $0.015 per GB-month (`EULEN_BACKEND_ARCHITECTURE.md:1912`); JPEG q85 progressive is 425.0 KiB (−38.7%, $2.06 per month saved) and q90 586.1 KiB (−15.4%, $0.82) (E12). The PNG choice is stated at `ocr.py:147-150`.
- **R16 — Agent navigation over neighbouring pages (`article_pages`, tile tool)** (`web/lib/agent-tools.mjs`, `serve/.../api.py:457-478`). Not proven useful: Deep Research has one tool (`eulen/agent/research_tools.py:62`, `:232-246`) and no committed trace shows an answer split across neighbouring pages.
- **R17 — The hosted index, `api.pixelrag.ai`, and the `pixelrag.ai` site** (`web/app/docs/page.tsx`, `history/`). Proof: the index is 8.28M English Wikipedia articles (`README.md`; `web/app/docs/page.tsx` overview); Eulen's corpus is licensed textbooks (`batch.py:1-54`). Neither host is reachable from this environment (§3.1).
- **R18 — Frontend, chat agent server, deployment and CI** (`web/`, `deploy/`, `.github/`). Proof: Next.js on Vercel, a Node agent, systemd + nginx blue-green on a self-hosted runner (`deploy/README.md:1-60`); Eulen deploys on Railway (`Procfile`, `railway.json`).
- **R19 — Evaluation harness** (`eval/`). Proof: Eulen's two-tier harness is a `[DECIDED]` design (`EULEN_BACKEND_ARCHITECTURE.md` §32.45); the source harness references two modules that are not in the tree (`eval/lib/reranker.py` at `retrievers.py:272`, `eval/lib/text_renderer.py` at `retrieval.py:3272`) and its grader maps a reply without A/B/C to "unattempted" (`eval/lib/grader.py`).
- **R20 — Capture-completeness flag** (`render/.../backends/page_metrics.py:57-81`, `backends/pdf.py` `complete`). Proof: no web-capture path exists (R6); page coverage of a book is already reported as `visual_pages` per document and per run (`batch.py:123-125`, `:162-169`).
- **R21 — Adopting the `pixelrag` package as is.** Proof: core dependency `pymupdf` is "GNU AFFERO GPL 3.0 or Artifex Commercial License" (installed metadata, E12); AGPL packages are excluded (`EULEN_BACKEND_ARCHITECTURE.md:2430-2431`, §28). PixelRAG's own licence is Apache-2.0 (`LICENSE`).
- **R22 — Sub-page strip chunking for dense pages** (`embed/.../chunk.py:142-228`). Not proven useful: measuring it needs paid embedding calls and a new pre-registered arm; no inference credential is present, and the embedder's own record states the model tiles an image into at most six 512-px tiles plus a thumbnail (`visual_embedding.py:94-100`).

## 3. Coverage ledger

### 3.1 Sources and environment

| Item | Value |
|---|---|
| Source 1 | https://github.com/StarTrail-org/PixelRAG — full clone, 117 commits, HEAD `7fef9d8e8c3db3fd3ef7c1c3cf7d1ab54d106031` (2026-10-14); 367 tracked files; licence Apache-2.0 (`LICENSE`) |
| Source 2 | https://pixelrag.ai/ and https://api.pixelrag.ai — not reachable: WebFetch returned ENOTFOUND for `pixelrag.ai`; `curl` through the egress proxy returned `CONNECT tunnel failed, response 403` for `pixelrag.ai`, `www.pixelrag.ai`, `api.pixelrag.ai`, `status.pixelrag.ai`; `api.pixelrag.ai:30001` did not resolve. Live behaviour of the site and the hosted API: UNVERIFIED. The site's own source is `web/` of Source 1 (read as listed in §3.2) |
| Prior evaluation of Source 1 | `docs/evaluations/diligence/GROUP3_PIXELRAG_UNLIMITEDOCR.md` (read in full). Its §1.8 opportunities are, in the current tree: #1 address provenance — implemented (R14); #2 hybrid page-image ranking — adopted as `visual+text` (`library.VisualPageSource`); #3 one index plus metadata filter — implemented (R14); #4 dimension ceiling — implemented as `halfvec(2048)` (migration 0013); #5 lazy reconstruction — R15; #6–#9 — R6, R4, R5/R10 |
| Project base | `origin/main` `6e97525fdd88f49730d69082d7fad23a363eec60`; worktree branch `claude/tessera-evaluation` |
| Runtime | Python 3.13.16 (`requires-python >=3.13,<3.14`); `uv sync --frozen --all-groups` from `uv.lock`; Pillow 12.3.0, pypdfium2 5.13.0, SQLAlchemy 2.0.52, asyncpg 0.31.0, httpx2 2.12.0, Playwright 1.62.0, Alembic 1.19.1 |
| Services | PostgreSQL 16.15 (Ubuntu package) with pgvector built from tag `v0.8.1` (CI image is `pgvector/pgvector:pg18` — version delta), Redis (local). Machine: 4 cores, 16 GB |
| Not verified | `SHOW hnsw.ef_search` on the deployed database; production per-page latency of the visual embedder; any DeepInfra call (no inference credential) |
| Baseline | `pytest tests/eulen/knowledge tests/eulen/inference tests/tools/test_pixel_corpus.py tests/tools/test_pixel_retrieval_arms.py tests/eulen/data -p no:cacheprovider` on the base: 37 failed, 2899 passed, 24 skipped (14 failures show `httpx.ProxyError: 403 Forbidden` raised under docling; 2 are Arabic text-search lexing tests that fail because the scratch cluster's encoding is SQL_ASCII with collation C; the other 21 end in the same document-parse path and were not separately reproduced — UNVERIFIED cause) in 276 s |

Method codes: **R** read in full; **R(a-b)** lines read; **O** module docstring and top-level definitions extracted by AST (headings for Markdown); **G** 12-signal regular-expression sweep over all text sources (dedup/hash, retry, concurrency, cache, bounds, injection/sanitise, normalise, atomic/resume, rerank/fusion, language/RTL, OCR, blank) with the hit-richest files opened; **I** scripted inventory (path, size, lines); **X** executed; **U** not examined. Classification codes: F# finding source, R# rejected item, N/A no counterpart or no actionable content.

### 3.2 Source units (Source 1)

The 367 tracked files are accounted for by the rows below (a row naming a count covers that many files; the counts sum to 367, asserted by the generator).

| Unit | Lines | Classification | Method | Note |
|---|---|---|---|---|
| `.claude-plugin/marketplace.json` | 16 | N/A | I | marketplace manifest |
| `.gitattributes` | 9 | N/A | I | repository metadata |
| 3 files matching `^\.github/.*` | 167 | R18 | I G | workflows |
| `.github/workflows/ci.yml` | 106 | R18 | R | CI |
| `.gitignore` | 49 | N/A | I | repository metadata |
| `.pre-commit-config.yaml` | 7 | N/A | I | repository metadata |
| `CLAUDE.md` | 28 | R3 | R |  |
| `LICENSE` | 202 | R21 | R(1-5) | Apache-2.0 |
| `README.md` | 364 | R3 | R |  |
| `RELEASING.md` | 58 | N/A | I G | release and disclosure policy |
| `SECURITY.md` | 59 | N/A | I G | release and disclosure policy |
| 2 files matching `^assets/.*` | 0 | N/A | I | media |
| `assets/pixelrag-paper.pdf` | 3895978 B | R3, R22 | R(pdftotext, grep) X | 35 pages; no occurrence of `arabic` or `multilingual` |
| `chromium-screenshot-patches.diff` | 252 | R6 | I G | Chromium patch |
| 2 files matching `^chromium/.*` | 384 | R6 | I G | Chromium screenshot patches |
| 8 files matching `^demos/.*` | 1091 | N/A | O | demos and notebook (notebook not opened) |
| 8 files matching `^deploy/.*` | 278 | R18 | I G | systemd units, switch script |
| `deploy/README.md` | 77 | R18 | R(1-60) | blue-green search API on systemd + nginx |
| 3 files matching `^docs/assets/.*` | 0 | N/A | I | image |
| `docs/screenshot-throughput-optimization.md` | 171 | F2, R6 | R | stage-capacity analysis 40-58; Chrome ablations |
| `embed/src/pixelrag_embed/__init__.py` | 0 | N/A | I | empty |
| `embed/src/pixelrag_embed/chunk.py` | 493 | R1, R22 | R | tile hash gating (53-64, 107-126); 2-D strip chunking (142-228) |
| `embed/src/pixelrag_embed/embed.py` | 2842 | F2, R1, R2 | R(1-470, 860-1200, 1240-1262, 1355-1440, 1827-2420) O G X | producer/consumer embed pipeline 889-1109 (F2); hash dedup 911-1137, diff/patch 2232-2634 (R1); vLLM/SGLang/direct_gpu engines 491-744 (R2); remainder is GPU process management, O only |
| `embed/src/pixelrag_embed/embed_cpu.py` | 266 | R2 | O G | CPU/MPS embedder for the Qwen model |
| `embed/src/pixelrag_embed/index.py` | 562 | R5 | R(1-120) O G | FAISS IVF build, Qdrant build |
| `eval/.gitignore` | 6 | R19 | I G | reproduction assets and locks |
| `eval/README.md` | 279 | R19 | R(1-120) | reproduction instructions |
| `eval/dump_bench.sh` | 43 | R19 | I G | reproduction assets and locks |
| 9 files matching `^eval/lib/.*` | 4284 | R19 | O G | reader/benchmark plumbing |
| `eval/lib/grader.py` | 258 | R19 | R | LLM-judge grader; verdict default `C` when no letter |
| `eval/lib/retrieval.py` | 3951 | R8, R9, R19 | R(1-60, 3046-3110, 3238-3410) O G | hybrid/OCR-wrapped/rendered-text retrievers; references absent `.text_renderer` |
| `eval/lib/retrievers.py` | 532 | R9, R19 | R(1-40) O G | references absent `.reranker` |
| `eval/pack_bench.py` | 124 | R19 | O G | benchmark drivers |
| `eval/pyproject.toml` | 38 | R19 | I G | reproduction assets and locks |
| `eval/repro_assets/judge_worldvqa_prompt.txt` | 102 | R19 | I G | reproduction assets and locks |
| `eval/repro_assets/simpleqa_grader_template.txt` | 78 | R19 | I G | reproduction assets and locks |
| `eval/reproduce.sh` | 122 | R19 | I G | reproduction assets and locks |
| 3 files matching `^eval/run_.*` | 4669 | R19 | O G | benchmark drivers |
| `eval/serve_up.sh` | 63 | R19 | I G | reproduction assets and locks |
| `eval/uv.lock` | 3706 | R19 | I G | reproduction assets and locks |
| 6 files matching `^history/.*` | 127 | R17 | R(summary.json 1-30) I | uptime history of the hosted API |
| `index/src/pixelrag_index/__init__.py` | 1 | N/A | I |  |
| `index/src/pixelrag_index/config.py` | 46 | N/A | R | yaml parameter forwarding |
| `index/src/pixelrag_index/distributed.py` | 391 | N/A | O G | S3 shard coordination and multi-machine dashboard; Eulen's ingest is one run-and-release process |
| `index/src/pixelrag_index/monitor.py` | 1026 | N/A | O G | S3 shard coordination and multi-machine dashboard; Eulen's ingest is one run-and-release process |
| `index/src/pixelrag_index/pipelines.py` | 524 | R14, R6 | R(1-200) O G | render-once tile directories, `_needs_render`, department derivation |
| `index/src/pixelrag_index/sources/__init__.py` | 13 | N/A | R | document sources; `pdf.py` is a directory walker |
| `index/src/pixelrag_index/sources/base.py` | 20 | N/A | R | document sources; `pdf.py` is a directory walker |
| `index/src/pixelrag_index/sources/kiwix.py` | 624 | N/A | O G | Kiwix ZIM source (Wikipedia-specific) |
| `index/src/pixelrag_index/sources/local.py` | 55 | N/A | R | document sources; `pdf.py` is a directory walker |
| `index/src/pixelrag_index/sources/pdf.py` | 25 | N/A | R | document sources; `pdf.py` is a directory walker |
| `index/src/pixelrag_index/sources/web.py` | 88 | N/A | R | document sources; `pdf.py` is a directory walker |
| `package-lock.json` | 1103 | N/A | I | lock |
| `package.json` | 5 | N/A | I | lock |
| 7 files matching `^plugin/.*` | 277 | N/A | I G | Claude Code / opencode plugin packaging |
| `plugin/skills/pixelbrowse/SKILL.md` | 119 | R12 | R | untrusted-tile instruction; completeness manifest reading |
| `pyproject.toml` | 176 | R21 | R(1-80) | core dependencies include PyMuPDF |
| 3 files matching `^render/chrome-build/.*` | 555 | R6 | I G | patched Chromium build |
| `render/src/pixelrag_render/__init__.py` | 8 | R6 | O G | headless-Chrome screenshot throughput engineering; docstrings catalogued |
| `render/src/pixelrag_render/backends/__init__.py` | 1 | R6 | O G | headless-Chrome screenshot throughput engineering; docstrings catalogued |
| `render/src/pixelrag_render/backends/cdp.py` | 1062 | R7, R6 | R(1-140, 196-560) O G | networkidle2 state machine 196-330; readiness probe 333-402; capture 405-557 |
| `render/src/pixelrag_render/backends/fast_cdp.py` | 742 | R6 | O G | headless-Chrome screenshot throughput engineering; docstrings catalogued |
| `render/src/pixelrag_render/backends/page_metrics.py` | 80 | R20, R6 | R | content-bottom measurement and `truncation_reason` |
| `render/src/pixelrag_render/backends/pdf.py` | 146 | R6 | R | poppler (pdf2image) PDF -> JPEG tiles; `complete` flag |
| `render/src/pixelrag_render/bench/__init__.py` | 22 | R6 | O G | headless-Chrome screenshot throughput engineering; docstrings catalogued |
| `render/src/pixelrag_render/bench/bench_throughput.py` | 509 | R6 | O G | headless-Chrome screenshot throughput engineering; docstrings catalogued |
| `render/src/pixelrag_render/chrome.py` | 294 | R6 | O G | headless-Chrome screenshot throughput engineering; docstrings catalogued |
| `render/src/pixelrag_render/render.py` | 401 | R6 | R(1-400) | public API and CLI |
| 17 files matching `^render/src/pixelrag_render/strategies/.*` | 4473 | R6 | O G | headless-Chrome screenshot throughput engineering; docstrings catalogued |
| `serve/src/pixelrag_serve/__init__.py` | 0 | N/A | I | empty |
| `serve/src/pixelrag_serve/api.py` | 973 | F1, R10, R13 | R X | department pre-filter 186-189, 208-229, 517-539; image/embedding query inputs 167-171, 286-341, 386-415; bounds 276-326 |
| `serve/src/pixelrag_serve/backends.py` | 297 | F1, R5 | R X | FAISS IDSelector 117-131; Qdrant payload filter 251-260 |
| `serve/src/pixelrag_serve/render_ondemand.py` | 197 | R15 | O G | lazy tile reconstruction from a Kiwix ZIM |
| `serve/src/pixelrag_serve/zim_server.py` | 99 | N/A | O | ZIM HTTP servers for benchmarking |
| `serve/src/pixelrag_serve/zim_server_async.py` | 94 | N/A | O | ZIM HTTP servers for benchmarking |
| `skill/pixelrag.md` | 112 | R12 | R(1-80) | agent skill text |
| `src/pixelrag/__init__.py` | 5 | N/A | R(cli via prior outline) O | stage dispatcher |
| `src/pixelrag/cli.py` | 64 | N/A | R(cli via prior outline) O | stage dispatcher |
| 22 files matching `^tests/.*` | 2471 | N/A | X | executed under Python 3.13.16; result in E9 |
| `tests/test_department_filter.py` | 56 | F1 | R X | department pre-filter tests |
| `tests/test_department_search.py` | 39 | F1 | R X | department pre-filter tests |
| `tests/test_ivfpq_index.py` | 71 | R5 | X | IVF+PQ build test |
| 5 files matching `^tests/.*` | 454 | R13 | X G | orientation and bounded-input tests |
| `tests/test_network_idle.py` | 192 | R7 | X | networkidle2 state machine tests |
| `train/.cursor/rules/code-critic.md` | - | R4 | I G | training configs, recipes, docs, locks |
| `train/.gitignore` | 56 | R4 | I G | training configs, recipes, docs, locks |
| `train/CLAUDE.md` | 484 | R4 | I G | training configs, recipes, docs, locks |
| `train/CONTRASTORS.md` | 147 | R4 | I G | training configs, recipes, docs, locks |
| `train/README.md` | 413 | R4 | I G | training configs, recipes, docs, locks |
| 44 files matching `^train/.*\.py$` | 14522 | R4 | O G | training, filtering, hard-negative mining, hub upload |
| 9 files matching `^train/docs/.*` | 1328 | R4 | I G | training configs, recipes, docs, locks |
| `train/docs/synthetic_data_pipeline.md` | 503 | R4 | R(1-60) | LLM-generated query pipeline |
| `train/pyproject.toml` | 36 | R4 | I G | training configs, recipes, docs, locks |
| `train/recipes/v8s_ablation.sh` | 149 | R4 | I G | training configs, recipes, docs, locks |
| `train/run_all_evals.sh` | 102 | R4 | I G | training configs, recipes, docs, locks |
| `train/run_generate_batches.sh` | 80 | R4 | I G | training configs, recipes, docs, locks |
| `train/run_remaining_evals.sh` | 62 | R4 | I G | training configs, recipes, docs, locks |
| `train/serving/vllm/pyproject.toml` | 8 | R4 | I G | training configs, recipes, docs, locks |
| `train/serving/vllm/uv.lock` | 4139 | R4 | I G | training configs, recipes, docs, locks |
| `train/sft/RESULTS.md` | 142 | R4 | I G | training configs, recipes, docs, locks |
| 18 files matching `^train/sft/.*\.py$` | 3716 | R4 | O G | training, filtering, hard-negative mining, hub upload |
| `train/sft/eval_fanout.sh` | 96 | R4 | I G | training configs, recipes, docs, locks |
| `train/sft/eval_think_comparison.sh` | 49 | R4 | I G | training configs, recipes, docs, locks |
| `train/sft/run_eval_matrix.sh` | 52 | R4 | I G | training configs, recipes, docs, locks |
| 50 files matching `^train/sft/.*\.yaml$` | 2393 | R4 | I G | training configs, recipes, docs, locks |
| `train/uv.lock` | 1768 | R4 | I G | training configs, recipes, docs, locks |
| `uv.lock` | 2737 | N/A | I | lock |
| `web/.env.production` | 3 | R18 | I G | Next.js frontend and Node agent server |
| `web/.gitignore` | 38 | R18 | I G | Next.js frontend and Node agent server |
| `web/.prettierignore` | 7 | R18 | I G | Next.js frontend and Node agent server |
| `web/.prettierrc` | 11 | R18 | I G | Next.js frontend and Node agent server |
| `web/README.md` | 21 | R18 | I G | Next.js frontend and Node agent server |
| `web/agent-server.mjs` | 281 | R18 | I G | Next.js frontend and Node agent server |
| 10 files matching `^web/app/.*` | 1971 | R18 | I G | Next.js frontend and Node agent server |
| `web/app/docs/page.tsx` | 549 | R17 | R(1-330) | hosted API documentation page |
| `web/components.json` | 25 | R18 | I G | Next.js frontend and Node agent server |
| 19 files matching `^web/components/.*` | 1813 | R18 | I G | Next.js frontend and Node agent server |
| `web/eslint.config.mjs` | 18 | R18 | I G | Next.js frontend and Node agent server |
| `web/hooks/.gitkeep` | 0 | R18 | I G | Next.js frontend and Node agent server |
| `web/lib/.gitkeep` | 0 | R18 | I G | Next.js frontend and Node agent server |
| `web/lib/agent-tools.mjs` | 119 | R16, R10 | R(agent-tools 1-80) | agent tools, MCP adapter, history |
| `web/lib/api.ts` | 50 | R18 | I G | Next.js frontend and Node agent server |
| `web/lib/codex-backend.mjs` | 118 | R18 | I G | Next.js frontend and Node agent server |
| `web/lib/codex-backend.test.mjs` | 101 | R18 | I G | Next.js frontend and Node agent server |
| `web/lib/codex-mcp.mjs` | 29 | R16, R10 | R(agent-tools 1-80) | agent tools, MCP adapter, history |
| `web/lib/history.ts` | 42 | R16, R10 | R(agent-tools 1-80) | agent tools, MCP adapter, history |
| `web/lib/retrieval-health.d.mts` | 28 | R18 | I G | Next.js frontend and Node agent server |
| `web/lib/retrieval-health.mjs` | 75 | R11 | R | backend-down classification |
| `web/lib/retrieval-health.test.mjs` | 73 | R18 | I G | Next.js frontend and Node agent server |
| `web/lib/types.ts` | 81 | R18 | I G | Next.js frontend and Node agent server |
| `web/lib/utils.ts` | 6 | R18 | I G | Next.js frontend and Node agent server |
| `web/next.config.ts` | 31 | R18 | I G | Next.js frontend and Node agent server |
| `web/package-lock.json` | 11846 | R18 | I G | Next.js frontend and Node agent server |
| `web/package.json` | 49 | R18 | I G | Next.js frontend and Node agent server |
| `web/postcss.config.mjs` | 8 | R18 | I G | Next.js frontend and Node agent server |
| `web/public/.gitkeep` | 0 | R18 | I G | Next.js frontend and Node agent server |
| `web/public/berkeley-logo.png` | 140869 B | R18 | I G | Next.js frontend and Node agent server |
| `web/public/logo.png` | 132202 B | R18 | I G | Next.js frontend and Node agent server |
| `web/tsconfig.json` | 34 | R18 | I G | Next.js frontend and Node agent server |

Other source units examined: the paper `assets/pixelrag-paper.pdf` text-extracted with `pdftotext -layout` (2,382 lines) and swept for "arabic", "multilingual", "language", "resolution", "tile height" — no occurrence of the first two. Python function-level units read in full: `chunk.chunk_article`, `chunk._compute_tile_hashes`, `embed._embed_tile_infos_with_engine`, `embed._embed_vllm`, `embed._embed_sglang`, `embed._embed_direct_gpu`, `embed.embed_shard`, `embed.diff_shard_hashes`, `api.search`, `api._parse_queries`, `api._normalize_query_embeddings`, `api.tile_by_id`, `backends.FaissBackend.raw_search`, `backends.QdrantBackend.raw_search`, `cdp._NetIdleState`, `cdp._wait_load_and_network_idle`, `cdp._readiness_expr`, `cdp.capture_url`, `page_metrics.truncation_reason`, `pdf.render_pdf`, `pipelines._needs_render`, `pipelines._department_of`, `grader.grade_file`. HTTP endpoints documented by the source and read: `POST /search`, `GET /status`, `GET /health`, `GET /departments`, `POST /reconstruct`, `GET /tile`, `GET /tile/{article_id}/{tile_index}/{chunk_index}` (code in `api.py`; live behaviour UNVERIFIED).

### 3.3 Project units examined

| Unit | Method | Used for |
|---|---|---|
| `CLAUDE.md` | R | governing rules |
| `eulen/knowledge/ranking.py`, `library.py`, `corpus.py`, `ingest.py` | R | F1 target points, R8, R11, R14 |
| `eulen/knowledge/ingestion/batch.py`, `ocr.py` | R | F2 target points, R13, R15 |
| `eulen/knowledge/ingestion/pipeline.py` | R(405-555), G | ingestion flow |
| `eulen/inference/visual_embedding.py`, `eulen/knowledge/pdfium.py` | R | F2, R10 |
| `eulen/data/migrations/versions/0013_visual_page_embeddings.py` | R | pgvector version, `halfvec(2048)` |
| `eulen/data/engine.py` | R(187-206) | session transaction scope |
| `eulen/knowledge/models.py` | R(619-700), G | page-embedding table, indexes |
| `eulen/knowledge/external/fetch.py` | R(340-470) | hosted-browser rung (R7) |
| `eulen/workspace/diagrams.py` | R(690-765) | only screenshot call (R6) |
| `eulen/agent/research_tools.py` | R(225-258), G | R16 |
| `eulen/memory/service.py` | R(470-500) | confirms no ANN ordering |
| `config/base.py` | R(510-525, 736-745), G | candidate limit, visual settings |
| `eulen/accounts/pricing/catalog.toml`, `bounds.py` | R(55-66, 103-108), R(83-88) | prices, billed minutes |
| `pyproject.toml`, `tests/conftest.py`, `.github/workflows/ci.yml` | R(1-140, 367-465), R(120-180), G | dependency groups, test harness, CI image |
| `EULEN_BACKEND_ARCHITECTURE.md` | R(header, §32.45, §32.82, §33), G | `[DECIDED]` / `[OPEN]` check |
| `eval/pixel/*`, `eval/launch/pixel_retrieval.json`, `eval/launch/pixel_embedding_catalogue_survey.json` | schema + values | R1, R3, R10 |
| `doc/repo-research/GROUP3_PIXELRAG_UNLIMITEDOCR.md` | R | prior evaluation |
| Remaining ~1,850 tracked project files | I (`git ls-files`), G (ANN-statement search: `cosine_distance`, `<=>`, `l2_distance`: 5 occurrences, all read) | not read; no statement in this document depends on them |

### 3.4 Executed runs

| ID | What was run | Result recorded in |
|---|---|---|
| E1 | Real `ranking.page_vector_arm`; 300 documents × 200 pages = 60,000 `halfvec(2048)` vectors; data synthetic: 40 topic centres (unit Gaussian), page = unit(0.75 · topic + 0.45 · document offset + 0.9 · unit noise), seed 20261015; HNSW index created as `USING hnsw (embedding halfvec_cosine_ops)` after bulk load; 150 queries = unit(cleared page + 0.9 · unit noise); exact truth by matrix product over eligible rows; document-level random clearance; limit 50 | F1 |
| E2 | Real `ranking.vector_arm`; 400 book documents × 250 chunks + 4 student-upload documents × 150 chunks, 1,024-d, same generator; 100 queries per scenario; limit 50 | F1 |
| E3 | As E1 with 120 × 100 = 12,000 pages | F1 |
| E4 | Per-page cost of `render_pages` (200 DPI, batches of 16), pdfium raster alone, PNG and JPEG encode, `_image_data_uri` (1,536 px, q90), and `pdftoppm -r 200 -jpeg` (quality 85 progressive), on `assets/pixelrag-paper.pdf` (35 pages) | F2, R6 |
| E5 | Project `BookLibraryIngestor._retain_pages` (unmodified) vs harness B on `assets/pixelrag-paper.pdf` merged three times (105 pages); stub embedder latency 0, 0.3, 1.0 s; two runs per cell; migrated database for writes | F2 |
| E6 | Playwright 1.62.0, Chromium 1194, local HTTP server; pages `static`, `spa` (article fetched on `DOMContentLoaded`, 300 ms API), `noisy` (plus a beacon every 150 ms and one never-ending request); four wait rules, five runs each | R7 |
| E7 | Inventory and 12-signal sweep of Source 1; paper text sweep | §3.2 |
| E8 | Source 1 `tests/` (31 files) run one file at a time on Python 3.13.16 with the `dev` extra: 30 files pass, `test_pdf_manifest.py` skipped (1 test) | §3.2 |
| E9 | Baseline of the project (row "Baseline", §3.1) | §3.1 |
| E10 | Arithmetic: tokens per call from the two `report.json` `spend` blocks × catalogue price | R1 |
| E11 | `pg_relation_size` / `pg_total_relation_size` on the E1 database (60,000 pages) and the E2 database (100,600 chunks: index 786 MB) | R5 |
| E12 | PNG vs JPEG sizes of the 35 rendered pages (PNG 692.9 KiB, JPEG q90 586.1 KiB, JPEG q85 progressive 425.0 KiB); installed-package licence metadata of `pymupdf`, `cef-capi-py`, `pyturbojpeg` | R15, R21 |
| E13 | pdfium raster 95.2 ms + JPEG q90 encode 14.3 ms per page against `pdftoppm` 132.8 ms per page | R6 |
| E14 | Real `ranking.vector_arm`; 100 documents × 1,000 chunks + three documents of 250 / 100 / 50 = 100,400 synthetic `vector(1024)` chunk vectors in 103 documents (seed 20261018, document-clustered centres, licence-uncleared documents carrying vectors and rejected by `eligible()`), the scales of E2 with the density edges added; eight filter shapes — whole corpus (95,400 eligible), kind `paper` (23,050), `owned_only` (10,000), `document_ids` scope of 10 documents (10,000) and of 1 (1,000), single documents of 250 / 100 / 50 chunks; 10 queries per shape (5 near an eligible document's centre, 5 near a licence-uncleared one), limit 50; `hnsw.max_scan_tuples` 20,000 / 200,000 / 1,000,000 at `hnsw.iterative_scan` = `relaxed_order`, EXPLAIN ANALYZE of the arm's own statement, and `hnsw.scan_mem_multiplier` 1 / 4 / 16 at 20,000; PostgreSQL 18.4, pgvector 0.8.1, `work_mem` 4 MB, `hnsw.ef_search` 40 | `ITERATIVE_SCAN_MODE` residual note (`eulen/knowledge/ranking.py`) |
