# Evaluation: anthropics/anthropic-retrieval-demo

| | |
|---|---|
| Source | https://github.com/anthropics/anthropic-retrieval-demo |
| Revision examined | `a032154b93fdb82304040115468a2e6fe89ae00a` (single commit, 2023-09-08) |
| Source licence | MIT (`LICENSE`, 21 lines) |
| Our base | `origin/main` at `da18230f9366baa45b7ed1577c615df272bc4dd1` |
| Our declared runtime | CPython 3.13 (`.python-version`) |
| Result | 0 findings proven; 14 items rejected |

## 1. Findings

None were proven. Every source unit was either already realised in this project (with the file and line cited under Rejected), contradicted by a `[DECIDED]` item, or could not be demonstrated useful with executed output or a traced code path.

## 2. Rejected

Source paths are relative to the source repository root. Project paths are relative to this repository root. "Not executed" states a verification that could not be run, and why.

| # | Source item | Where in source | Reason rejected | Proof |
|---|---|---|---|---|
| R1 | The `ClientWithRetrieval` package as a dependency (`claude_retriever`) | `setup.py:1-68`, `claude_retriever/client.py:1-185` | Conflicts with `AIMWARE_CONCEPT.md` §4.2.1 `[DECIDED]` (DeepInfra serving DeepSeek-V4-Flash-0731 is the fixed pairing). The package is written for Anthropic's legacy Completions API (`client.py:2`, `client.py:68`, `HUMAN_PROMPT`/`AI_PROMPT`), pins `anthropic==0.3.4` (`requirements.txt`), and declares `Private :: Do Not Upload` (`setup.py`). | Executed: `uv pip install --dry-run -r requirements.txt` on CPython 3.13 fails: "torch==2.0.1 has no wheels with a matching Python ABI tag (e.g., `cp313`)" (wheels exist for `cp38`–`cp311` only). Importing the package without `anthropic` installed fails at `claude_retriever/client.py:2` (`ModuleNotFoundError`). |
| R2 | Stop-sequence retrieval loop: model emits `<search_query>`, client intercepts and injects `<search_result>` | `claude_retriever/client.py:10-22`, `client.py:43-84`, `client.py:139-166`, `client.py:168-185` | Already realised natively and more completely. Eulen uses wire tool-calling with a repeat guard, a call ceiling, per-tool timeouts, concurrent group execution, and cancellation. The source loop has none of these. Its token budget (`client.py:65`, `client.py:75`) is decremented by `count_tokens` of the completion only. | `eulen/agent/toolloop.py:141` (`canonicalise`), `:248` (`run_tool_loop`), `:352` (`_admit`); `eulen/agent/research_tools.py:90-110` (`SEARCH_TOOL_DEFINITION`), `:377` (`run_searches`). |
| R3 | Query decomposition and "search again with a different query" instruction | `claude_retriever/client.py:17` | Already present. | `eulen/agent/deep_research.py:168-174` (`PLANNING_INSTRUCTION`: break into angles/sub-questions) and `:176-183` (`BATCH_INSTRUCTION_TEMPLATE`: search for what is missing rather than repeating). `eulen/agent/toolloop.py:97-100` (`REPEAT_TOOL_REMINDER`). |
| R4 | `<search_quality>` self-reflection after each result | `claude_retriever/client.py:13` | Already present in equivalent form, applied per round rather than per result. | `eulen/agent/deep_research.py:180-182` ("briefly note … what you found and what still feels thin"). |
| R5 | Retriever that "does not answer" the query, separate answer step (`retrieve` then `answer_with_results`) | `claude_retriever/client.py:19`, `client.py:86-111`, `client.py:113-136` | Already present: classification step with "Do not answer it", and a separate synthesis step in Deep Research. | `eulen/knowledge/routing.py:86-87` (`ROUTING_INSTRUCTION`); `eulen/agent/deep_research.py:185` (`SYNTHESIS_INSTRUCTION`). |
| R6 | Hybrid dense+sparse query strategies `split_return` and `weighted` | `claude_retriever/searcher/vectorstores/local.py:208-246`, `vectorstores/pinecone.py:90-165` | Already realised, and ours is stronger. Ours normalises each arm within the candidate set before the weighted sum (`ranking.py:392-403`, `:421-427`); the source's `_query_weighted` sums raw cosine values (`local.py:242`). Ours then applies silo boost, quality penalties, a relevance floor and a cross-encoder rerank (`ranking.py:461-500`). | `eulen/knowledge/ranking.py:77-79` (`LEXICAL_WEIGHT`/`VECTOR_WEIGHT`), `:371-389` (`merge`), `:406-437` (`blend`), `:461-500` (`rank`). Executed: source `tests/test_vectorstores.py` run on CPython 3.13 (numpy 2.5.4, scipy 1.18.1): 9 passed — confirms the source behaves as read; no capability beyond ours was shown. |
| R7 | Learned sparse encoder (SPLADE `naver/splade-cocondenser-ensembledistil`) as the lexical arm | `claude_retriever/constants.py:2`, `searcher/embedders/local.py:31-75`, `:49-64` | Not proven useful. Requires `torch` + `transformers` loaded in-process and a GPU-class model host; `EULEN_BACKEND_ARCHITECTURE.md` line 957 records that a CPU-hosted multilingual model measured ~2.4 s per candidate (`eval/launch/free_stack_rerank.json`) against an 8 s descent, so in-process models are not a path this project takes. Our lexical arm is Postgres full-text with per-language configuration (`ranking.py:252-285`). No Arabic benefit could be demonstrated. | Model licence and language coverage: not executed — `huggingface.co` is denied by the session egress policy (HTTP 403 on CONNECT; WebFetch `ENOTFOUND`). No value measurement exists for this model on this corpus. |
| R8 | Dense embedder `sentence-transformers/all-mpnet-base-v2` (default) and `HuggingFaceEmbedder` | `claude_retriever/constants.py:1`, `searcher/embedders/huggingface.py:6-46`, `embedders/local.py:9-28` | Conflicts with `[DECIDED]` managed-inference posture (`AIMWARE_CONCEPT.md` §4.14) and with the schema: chunk vectors are `vector(1024)` and keyed by `model` (`eulen/knowledge/models.py:73`, `ranking.py:340-346`); the source model is 768-d (`examples/embeddings-retrieval.ipynb` cell 9: `dimension=768`). `HuggingFaceEmbedder.embed_batch` returns an empty list silently when the response is a dict without an `error` key (`huggingface.py:40-46`). | `eulen/inference/client.py:1312-1344` (`embed`: usage required, errors translated); `eulen/knowledge/ingest.py:97-142` and `eulen/knowledge/corpus.py:93-108` (`storable_embedding` length/finiteness/magnitude gate). |
| R9 | Pinecone and Elasticsearch search tools, `LocalVectorStore` JSONL store | `searcher/vectorstores/pinecone.py`, `searchtools/elasticsearch.py`, `vectorstores/local.py:15-84`, `utils.py:119-164` | Conflicts with `[DECIDED]` Supabase/Postgres + pgvector (`AIMWARE_CONCEPT.md` §4.4.3, §4.5.3). Defects in the source also make them unusable as references: `LocalVectorStore.upsert` appends then re-reads the whole file and re-appends every row into `self.embeddings` (`local.py:78-84` with `:48-59`); Pinecone ids are derived from index size (`pinecone.py:56-60`). | `eulen/knowledge/ranking.py:306-349` (`vector_arm` on pgvector HNSW with iterative scan, `ITERATIVE_SCAN_MODE`); `eulen/knowledge/models.py:646`. Executed (CPython 3.13, throwaway copy): two `LocalVectorStore.upsert` calls of one record each leave 2 rows on disk and 3 records in memory. |
| R10 | Query-conditioned LLM summary of each fetched web page, fed to the answerer in place of page text (`claude_extract`) | `claude_retriever/utils.py:200-264`, `searchtools/websearch.py:106-134` | Conflicts with `[DECIDED]` citation contract: quotes must be literal substrings of the cited chunk (`eulen/knowledge/citations.py:25`, `verify` at `:223`); a summary is not source text, so quotes from it fail verification. The source prompt instructs the model to disguise the summary as page output and to never mention "summary" (`utils.py:242-244`), which contradicts the disclosure rule of `eulen/knowledge/passages.py` (`DISCLOSURE_INSTRUCTION`) (`passages.py:105`). Ours extracts page text, chunks, materialises and reranks, with no generation cost. | `eulen/knowledge/external/websearch.py:813-868` (`_consult`: read → `materialise_all` → `reranker.rerank`); `eulen/knowledge/external/boundary.py:437` (`extract`). |
| R11 | Brave response handling: `mixed.main` ordering, `news` and `faq` result types | `searcher/searchtools/websearch.py:64-95`, `:137-207` | Not proven useful. Ours reads `web.results` only (`eulen/knowledge/external/websearch.py:494-498`), then fetches each URL's page and reranks passages (`:813-868`), so snippet-shaped `faq`/`news` content would not reach the model. The source's own docstring states `faq` is "only on paid Brave tier" (`websearch.py:142`). No Brave credential is present in this environment, so the live response shape and the gain from `news`/`mixed` could not be measured. | Not executed: `env` contains no Brave, Tavily or Firecrawl key. Source parsing is also unsafe on mismatched lists (`web_items.pop(0)` at `websearch.py:178` raises `IndexError` if `mixed` names more web items than `web.results` holds). |
| R12 | Tool description steering queries to short, generalised keywords (Wikipedia tool) | `searcher/searchtools/wikipedia.py:23-25` | Tuned to `wikipedia.search` title matching (`wikipedia.py:256`); no Wikipedia rung exists in the hierarchy (`grep -ri wikipedia eulen --include=*.py` returns nothing). Our tool definition asks for the opposite — "specific, focused", one aspect per query (`eulen/agent/research_tools.py:101-105`) — and no measurement shows the keyword form better on our rungs. | `eulen/agent/research_tools.py:90-110`. |
| R13 | Token-window chunking with stride (`chunk_document`), `tokens_per_chunk=384` | `claude_retriever/utils.py:53-112` | Conflicts with decided chunking design: chunks are character-sized for bilingual parity, never span a page, carry bbox and quality flags, and overlap at block granularity (`eulen/knowledge/ingestion/chunking.py:51-60`, `:73-95`). The source decodes token slices (`utils.py:108-109`), which does not preserve page or rectangle addresses required by `EULEN_BACKEND_ARCHITECTURE.md` §10.12 quote verification. | `eulen/knowledge/ingestion/chunking.py:73` (`DEFAULT_CHARACTERS = 1_400`), `:88` (`DEFAULT_OVERLAP = 150`). |
| R14 | `<search_results><item index><page_content>` formatting; `truncate_to_n_tokens`; `examples/data/amazon-products.jsonl`; notebooks; tests | `utils.py:18-38`, `searchtools/elasticsearch.py:43-47`, `searchtools/wikipedia.py:38-42`, `examples/*`, `tests/*` | Formatting and truncation already realised with citation numbering, source disclosure, untrusted-data delimiters and priority-based eviction (`eulen/knowledge/passages.py`, `GROUNDING_OPEN`/`CITATION_INSTRUCTION`; `eulen/knowledge/ingestion/chunking.py` token-effect block). The dataset is 10,002 Amazon product records (all rows `{"text": …}`, no metadata, 71–2,777 characters, mean 548.1), unrelated to the university-study domain. Notebooks pin `claude-2` and the retired Completions API. Tests exercise the source's own classes only. | Executed: structural scan of `examples/data/amazon-products.jsonl` (10,002 rows, 0 parse errors, 0 empty `text`, single key set `("text",)`, no `metadata` key anywhere). |

## 3. Coverage ledger

Classification: **Rejected** = listed in §2; **Evidence-only** = examined, no candidate arose; **Governing** = defines source licence/runtime. Method codes: **READ** = full-text read of all lines; **STRUCT** = structure/schema/spot validation; **EXEC** = executed; **PARSE** = `ast.parse` under CPython 3.13.

### 3.1 Source repository (`a032154`)

| Unit | Lines | Classification | Method |
|---|---|---|---|
| `LICENSE` | 21 | Governing (MIT) | READ |
| `.env.example` | 6 | Evidence-only | READ |
| `.gitignore` | 165 | Evidence-only | STRUCT (head; standard Python template) |
| `README.md` | 369 | Evidence-only (describes R2, R5) | READ |
| `setup.py` | 68 | R1 | READ |
| `requirements.txt` | 90 | R1 | READ; EXEC (`uv pip install --dry-run`, CPython 3.13: unsatisfiable) |
| `claude_retriever/__init__.py` | 0 | Evidence-only | PARSE |
| `claude_retriever/client.py` | 185 | R1, R2, R3, R4, R5 | READ; PARSE |
| `claude_retriever/constants.py` | 1 | R7, R8 | READ; PARSE |
| `claude_retriever/utils.py` | 264 | R9, R10, R13, R14 | READ; PARSE |
| `claude_retriever/searcher/types.py` | 140 | Evidence-only | READ; PARSE |
| `searcher/embedders/huggingface.py` | 46 | R8 | READ; PARSE |
| `searcher/embedders/local.py` | 82 | R7, R8 | READ; PARSE |
| `searcher/searchtools/elasticsearch.py` | 64 | R9, R14 | READ; PARSE |
| `searcher/searchtools/embeddings.py` | 28 | Evidence-only | READ; PARSE |
| `searcher/searchtools/websearch.py` | 211 | R10, R11 | READ; PARSE |
| `searcher/searchtools/wikipedia.py` | 58 | R12, R14 | READ; PARSE |
| `searcher/vectorstores/local.py` | 269 | R6, R9 | READ; PARSE; EXEC via `tests/test_vectorstores.py` |
| `searcher/vectorstores/pinecone.py` | 201 | R6, R9 | READ; PARSE. Not executed: needs a Pinecone account and `pinecone-client`. |
| `searcher/__init__.py`, `embedders/__init__.py`, `searchtools/__init__.py`, `vectorstores/__init__.py` | 0 each | Evidence-only | STRUCT (empty) |
| `tests/test_vectorstores.py` | 117 | R6 | READ; EXEC: 9 passed (CPython 3.13, numpy 2.5.4, scipy 1.18.1, with `claude_retriever/__init__.py` emptied in a throwaway copy because it imports the Anthropic client chain) |
| `tests/test_searchers.py` | 47 | Evidence-only | READ. Not executed: imports `LocalEmbedder` → `sentence_transformers`/`torch` (no `cp313` wheel at the pinned version). |
| `tests/test_utils.py` | 68 | Evidence-only | READ. Not executed: imports `claude_retriever.utils` → `torch` chain and Anthropic tokenizer. |
| `tests/test_embedders.py` | 59 | Evidence-only | READ. Not executed: needs `HUGGINGFACE_API_KEY` and `torch`. |
| `tests/__init__.py` | 0 | Evidence-only | STRUCT |
| `tests/data/local_db.jsonl` | 2 lines (3 records) | Evidence-only | READ |
| `examples/data/amazon-products.jsonl` | 10,002 | R14 | STRUCT (schema, key sets, length distribution) + spot reads of rows 0, 1, 5000, 9999 |
| `examples/elasticsearch-retrieval.ipynb` | 353 (22 cells) | R14 | READ (every cell via nbformat 4 JSON) |
| `examples/embeddings-retrieval.ipynb` | 832 (24 cells) | R8, R9, R14 | READ (every cell; cell 9 source truncated at 2,000 characters in my dump; outputs of cells 13, 17, 19, 21, 23 read to the first 600 characters) |
| `examples/web-retrieval.ipynb` | 231 (13 cells) | R11, R14 | READ (every cell) |
| `examples/wikipedia-retrieval.ipynb` | 402 (13 cells) | R12, R14 | READ (every cell; outputs read to the first 600 characters) |

### 3.2 Our project (read to fix target points)

| Unit | Lines | Method |
|---|---|---|
| `CLAUDE.md` / `AGENTS.md` | full | READ |
| `AIMWARE_CONCEPT.md` (+ `.provenance.md`) | 570 | READ in full; `[OPEN]` count 2 (definition rows only, lines 16 and 18) |
| `eulen/knowledge/retrieval.py` | 243 | READ |
| `eulen/knowledge/ranking.py` | 768 | READ |
| `eulen/agent/toolloop.py` | 489 | READ |
| `eulen/agent/research_tools.py` | 516 | READ |
| `eulen/agent/deep_research.py` | 1459 | READ lines 160-195 (prompts) + grep of the rest |
| `eulen/knowledge/external/websearch.py` | 1109 | READ lines 1-140, 400-550, 810-870; grep of the rest |
| `eulen/knowledge/passages.py` | 303 | READ lines 1-120 |
| `eulen/knowledge/ingestion/chunking.py` | 339 | READ lines 1-110 |
| `eulen/knowledge/routing.py` | 499 | READ lines 1-120 |
| `eulen/knowledge/corpus.py`, `eulen/knowledge/ingest.py` | 504, 296 | READ the embedding-validity sections |
| `eulen/inference/client.py` | 1419 | READ lines 1305-1419 (`embed`) |
| `eulen/knowledge/citations.py` | 358 | grep + docstring (lines 22-25, 223) |
| `EULEN_BACKEND_ARCHITECTURE.md` | 568 KB | grep for hybrid / self-host / reranker; lines 957, 1071 read |

### 3.3 Unverified

| Item | Why |
|---|---|
| Licence and language coverage of `naver/splade-cocondenser-ensembledistil` and `sentence-transformers/all-mpnet-base-v2` | `huggingface.co` denied by session egress policy (403); WebFetch `ENOTFOUND`. |
| Live Brave Search API response shape (`mixed`, `news`, `faq`) | No Brave credential in this environment. |
| Behaviour of source code requiring `torch`, Pinecone, Elasticsearch, Brave, or Anthropic credentials | Dependencies unsatisfiable on CPython 3.13 at pinned versions (R1) or credentials absent. |
| Reasons for R2–R5 apply to the 2023 revision only | Only the single commit `a032154` exists upstream. |
