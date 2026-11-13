# SOURCE-TRIAGE — pre-screening of 40 external sources against Eulen

Pre-screening only. Nothing below was run, installed, tested, benchmarked or implemented. Each source was read through its README, LICENSE file, PyPI listing and third-party listings only.

## 1. Basis

**Eulen baseline.** `origin/main` at `3379b3f`. Python `>=3.13,<3.14` (`pyproject.toml`); FastAPI; Postgres with pgvector holding transactional data and vectors (`EULEN_BACKEND_ARCHITECTURE.md` §32.20); inference through the `openai` SDK at DeepInfra serving DeepSeek-V4-Flash-0731 behind an Eulen-owned serialization layer (§32.9, `AIMWARE_CONCEPT.md` §4.2.1); every provider call is metered to the credit ledger (§18.6, `eulen/inference/metered.py`). `uv.lock` pins `openai` 2.54.0, `fastapi` 0.143.0, `starlette` 1.7.0, `pydantic` 2.14.1, `numpy` 2.3.5, `pdfplumber` 0.11.10 and contains no `litellm`; it carries `langchain` 1.4.6 and `langgraph` 1.2.16 transitively. Eulen's own `LICENSE` grants no rights (proprietary).

**Founder clarification applied (2026-10-20).** `[DECIDED]` items are trade-offs, not walls. Exclusions of LangChain, LangGraph, LangMem, LlamaIndex, third-party memory servers, non-Postgres stores and similar may be revisited when a source, or what it builds on, shows real benefit to Eulen; the Founder settles each trade-off. Consequences for this ranking:
1. Rank is by expected benefit to Eulen's end result. A conflict is never by itself a reason for LOW.
2. A conflicting element excludes only that element. The rest of the source is judged on its merits.
3. A datastore mismatch is not a rejection reason. The idea is judged rebuilt natively on Eulen's Postgres (one instance or several); no additional store is introduced by this ranking.
4. Hindsight is judged both self-hosted and as ideas reimplemented natively.

**Adoptability rule (unchanged).** A package counts as adoptable when it is maintained, supported, widely trusted and licence-compatible. Absence from the stack, a different Python range, a conflicting version pin or extra dependencies are integration cost, weighed against payoff.

**Trade-offs that remain, each for the Founder to settle.**

| Trade-off | `[DECIDED]` wording as it stands in the repository | Sources it touches | Treatment here |
|---|---|---|---|
| Audio summaries and podcasts | `EULEN_BACKEND_ARCHITECTURE.md` §16.4.1, §32.70, §31 row 81 — out of MVP scope (founder, 2026-08-21) | open-notebook, open-notebook.ai | Podcast generation is the excluded element; the source's other elements are judged |
| No training of any kind; fixed provider/model pairing | `AIMWARE_CONCEPT.md` §4.2.1, §4.3.3, §4.14 | colar; any source that needs a different model | colar is a training method, so the conflicting element is the whole source; sources that only call a model are judged with the call routed to the served model |
| Memory mechanism: bespoke on Postgres, no third-party memory framework | `AIMWARE_CONCEPT.md` §4.5.3; `EULEN_MEMORY_ARCHITECTURE.md` §2; `EULEN_BACKEND_ARCHITECTURE.md` §11.1 | Hindsight, ChatIndex, deepagents, NOOA (`nooa-memory`) | Weighed against measured benefit on Eulen's memory arm |
| LangChain/LangGraph/LangMem/LlamaIndex not adopted as dependencies | `EULEN_BACKEND_ARCHITECTURE.md` §11.1 (`[DECIDED]`); §27 "Deliberately excluded" (`[EVIDENCE]`, "not adopted for memory"); `tests/tools/test_evaluation.py` asserts no module under `eulen/` imports `ragas`, `langchain` or `langgraph` | langchain, langgraph, deepagents, quiz-me, ChatPilot, open-notebook, NeMo Guardrails (optional integration only) | Weighed against measured benefit |
| One Postgres instance for chunks, embeddings, memory and transactional tables | `EULEN_BACKEND_ARCHITECTURE.md` §31 row 3, §32.20 | ChatPilot (ChromaDB), open-notebook (SurrealDB), Hindsight (its own server and Postgres) | The idea is rebuilt natively on Postgres; no store is added |
| Not `[DECIDED]`, but recorded | §28 lists AGPL-3.0 packages as excluded; §27 rejects sending scanned textbooks to a third-party cloud parser (`llama-parse`); `AIMWARE_CONCEPT.md` §4.3.2 gates textbooks on prior legal clearance | thesys-core (AGPL-3.0), claude-code (proprietary), xiaomi-tabldm (non-commercial per README), pageindex.ai (hosted) | Licence-incompatible code is not copied; ideas are judged rebuilt natively |

**Evidence limits.** The GitHub API was not reachable from this session, so repository activity dates come from PyPI upload dates where a PyPI package exists and are otherwise unverified. `open-notebook.ai`, `monid.ai` and `pageindex.ai` returned egress-policy 403; they are judged from the linked repository README and third-party listings and marked unverified. `github.com/exa-labs/lance` returns 404.

## 2. Ranking

| Rank | Level | Source |
|---:|---|---|
| 1 | HIGH | NVIDIA-NeMo/Guardrails |
| 2 | HIGH | Future-House/paper-qa |
| 3 | HIGH | VectifyAI/PageIndex |
| 4 | HIGH | allenai/ai2-scholarqa-lib |
| 5 | HIGH | vectorize-io/hindsight |
| 6 | MEDIUM | K-Dense-AI/scientific-agent-skills |
| 7 | MEDIUM | AkariAsai/OpenScholar |
| 8 | MEDIUM | VectifyAI/ChatIndex |
| 9 | MEDIUM | lfnovo/open-notebook |
| 10 | MEDIUM | lfnovo/quiz-me |
| 11 | MEDIUM | Sreehari05055/ChatPilot |
| 12 | MEDIUM | Sreehari05055/thesys-core |
| 13 | MEDIUM | exa-labs/benchmarks |
| 14 | MEDIUM | VectifyAI/OpenKB |
| 15 | MEDIUM | allenai/s2orc-doc2json |
| 16 | MEDIUM | NVIDIA-NeMo/Anonymizer |
| 17 | MEDIUM | langchain-ai/langgraph |
| 18 | MEDIUM | langchain-ai/deepagents |
| 19 | MEDIUM | open-notebook.ai |
| 20 | MEDIUM | NVIDIA-NeMo/labs-OO-Agents |
| 21 | LOW | allenai/pdffigures2 |
| 22 | LOW | pageindex.ai |
| 23 | LOW | langchain-ai/langchain |
| 24 | LOW | monid-ai/monid |
| 25 | LOW | monid.ai |
| 26 | LOW | allenai/olmocr |
| 27 | LOW | exa-labs/crewAI |
| 28 | LOW | allenai/scispacy |
| 29 | LOW | allenai/papermage |
| 30 | LOW | monid-ai/activegraph-monid |
| 31 | LOW | allenai/science-parse |
| 32 | LOW | allenai/pawls |
| 33 | LOW | AkariAsai/KILT |
| 34 | LOW | Future-House/robin |
| 35 | LOW | exa-labs/research-paper-app |
| 36 | LOW | anthropics/claude-code |
| 37 | LOW | xiaomi-research/colar |
| 38 | LOW | xiaomi-research/xiaomi-tabldm |
| 39 | LOW | exa-labs/lance |
| 40 | LOW | allenai/allenact |

## 3. HIGH

### 1 — HIGH — https://github.com/NVIDIA-NeMo/Guardrails
- Apache-2.0. PyPI `nemoguardrails` 0.24.1 (2026-09-16), 35 releases, `requires_python >=3.10,<3.14` (3.13 included). Base `requires_dist` has no `langchain`; the README makes the LangChain integration optional (`NEMOGUARDRAILS_LLM_FRAMEWORK=langchain`). Base needs `numpy>=2.1.0` on 3.13 and `onnxruntime>=1.17.0`; `uv.lock` holds `numpy` 2.3.5 and `onnxruntime` 1.31.0.
- Advertises input, dialog, retrieval, execution and output rails, jailbreak and prompt-injection protection, and a vulnerability-scanning evaluation page.
- Eulen need: prompt-injection and jailbreak defence is MVP scope (`AIMWARE_CONCEPT.md` §4.15). §21.3 lists five layers: region-B trust separation, the §21.4 retrieval choke point (`eulen/knowledge/external/sanitize.py`, `boundary.py`), structurally capped skills, memory write-path controls and the citation enforcer (§10.12). The safety instruction lives in `eulen/inference/prompt.py`. No classifier or rail on the student's own message was found in `eulen/`.
- Integration cost: rail LLM calls need routing through `eulen/inference/metered.py` to reach the ledger (whether `LLMRails` accepts an injected client is unverified); Arabic coverage of the built-in rails is unverified (a `multilingual` extra lists `fast-langdetect`); the `sdd` extra (presidio) is marked `python_full_version < "3.13"`.

### 2 — HIGH — https://github.com/Future-House/paper-qa
- Apache-2.0. PyPI `paper-qa` 2026.8.12 (2026-08-12), 169 releases, `requires_python >=3.11`; depends on `fhlmi` (LiteLLM-based), `tantivy`, `pybtex`; `litellm` is not in `uv.lock`.
- Advertises LLM re-ranking with contextual summarization (RCS: a scored summary of each candidate chunk, then an LLM re-score), agentic query refinement, citations per context, metadata from Crossref, Semantic Scholar, OpenAlex and Unpaywall including a retraction check, Docling and nemotron-parse readers, and tables, figures and non-English text as of December 2025.
- Eulen need: `eulen/agent/deep_research.py` writes its report in one synthesis pass over the run's bibliography; `eulen/knowledge/rerank.py` is a hosted cross-encoder stage; `eulen/knowledge/citations.py` enforces literal-substring quotes (§10.12). Retracted sources are already excluded from grounding (`source_records.retracted`, §10.7). Measurement surfaces exist: Tier 1 and Tier 2 (`tools/evaluation/`, `eval/gold`).
- Integration cost: RCS makes one LLM call per candidate chunk (README algorithm), each charged by Eulen's ledger (§18.6); LLM calls run through LiteLLM unless routed through Eulen's client.

### 3 — HIGH — https://github.com/VectifyAI/PageIndex
- MIT. PyPI `pageindex` 0.4.4 (2026-10-19), 50 releases, `requires_python >=3.10`; depends on `litellm>=1.105.1`, `openai-agents>=0.18.1`, `mcp<3,>=1.19.0`, `PyPDF2`, `pypdfium2`.
- Advertises a hierarchical tree index extracted from document layout without an LLM, an LLM that reasons over the tree to retrieve, no vector database, local SDK and cloud modes, about $0.001 per page to index, and names academic textbooks as an ideal document type. The 98.7% FinanceBench figure is vendor-reported (an independent review cited by third-party listings advises verifying it).
- Eulen need: the book library (`eulen/knowledge/library.py`, `ingestion/structural.py`, `ingestion/chunking.py`) and `eulen/knowledge/retrieval.py` (silo fallback, hybrid fusion, rerank). The labelled gold set `eval/gold/v2` has 403 chunks over 215 documents with at most 2 per document (`docs/evaluations/trailhead/evaluation.md` R6), so within-document navigation is not measurable on it. The tree needs no vector store.
- Integration cost: tree-search retrieval adds LLM calls per question that the ledger would charge; those calls run through LiteLLM unless routed through Eulen's client; behaviour on scanned Arabic input is unverified; independent reviews cited by third-party listings say noisy PDFs, weak headings and OCR errors reduce retrieval quality.

### 4 — HIGH — https://github.com/allenai/ai2-scholarqa-lib
- Apache-2.0. PyPI `ai2-scholar-qa` 0.8.14 (2026-10-13), 59 releases, no `requires_python` declared.
- Advertises query pre-processing, retrieval through the Semantic Scholar snippet and keyword endpoints, `mxbai-rerank-large-v1` reranking, a three-step generator (quote extraction, outline and clustering, section-by-section summary conditioned on prior sections), literature-review comparison tables for list-format sections (ArxivDIGESTables), event traces with costs, and the `allenai/sqa_reranking_eval` dataset.
- Eulen need: the Deep Research report step (§12; one synthesis pass today), comparison output for the Mach spreadsheet sub-editor (§4.9.2), and the rerank gate in the §10.13 harness.
- Integration cost: exact pins `fastapi==0.115.8`, `openai==1.106.1`, `litellm==1.76.2`, `modal==1.0.2`, `pydantic==2.*` against `uv.lock` `fastapi` 0.143.0 and `openai` 2.54.0; needs `S2_API_KEY` plus Anthropic and OpenAI keys; Semantic Scholar is already an Eulen provider (`eulen/knowledge/external/providers/semanticscholar.py`) built as best-effort enrichment, off until named, because its gateway refused a measured 27–50% of keyed requests (§10.7.1, 2026-10-01); Semantic Scholar's commercial terms were not read; Arabic behaviour unverified.

### 5 — HIGH — https://github.com/vectorize-io/hindsight
- MIT. PyPI `hindsight-api` 1.0.0 (2026-10-13), 79 releases, `requires_python >=3.11`.
- Advertises retain, recall (including temporal queries) and reflect; background consolidation of facts into observations; mental models and knowledge pages; strictly isolated memory banks; storage on PostgreSQL (embedded `pg0` or external; Oracle also listed); 25+ LLM providers including `deepseek` and any OpenAI-compatible endpoint; Python, TypeScript and Go clients, REST API and an MCP endpoint per bank. States state-of-the-art LongMemEval results, reproduced by collaborators at Virginia Tech and The Washington Post per its README; other vendors' scores in its table are self-reported.
- Benefit: memory is the layer that realises "understanding and retaining the user's history" (`AIMWARE_CONCEPT.md` §4.5.3). Eulen has a measured baseline: `eulen/memory/service.py`, `eulen/memory/lifecycle.py`, parameters closed at §11.5/§32.79 on §10.13's memory arm (`eval/memory/PREREGISTRATION.md`, `tools/memory_eval.py`, `tools/evaluation/memory.py`), so a head-to-head on the same arm is possible. Candidate ideas for native reimplementation on Postgres: observation consolidation, temporal recall, mental models.
- Trade-off: weighs against the memory-mechanism wording (`AIMWARE_CONCEPT.md` §4.5.3; `EULEN_MEMORY_ARCHITECTURE.md` §2; `EULEN_BACKEND_ARCHITECTURE.md` §11.1). Eulen's layer meets requirements the README does not address: per-fact editable and deletable rows for the panel, safety → preference → default precedence enforced at apply time, and context-anchored retirement on a university or major change (`EULEN_MEMORY_ARCHITECTURE.md` §2.1, §2.4; §11.7). Whether Hindsight exposes per-fact edit and delete or a precedence field is unverified. Its LLM calls would need routing to the ledger (§18.6); its banks would sit beside authorization in application code (§32.21).

## 4. MEDIUM

### 6 — MEDIUM — https://github.com/K-Dense-AI/scientific-agent-skills
- MIT repository; each skill carries its own `license` field in `SKILL.md` and the README states these can differ. Version 2.72.0, 177 skills, Agent Skills standard. The scientific-communication group lists 23 skills including literature review, evidence-traceable scientific writing, peer review, citation management and paper lookup.
- Eulen need: `eulen/services/skills.py` holds Eulen's own skill library — written and owned by Eulen, every plan has all of it (§15, §32.112, founder decision 2026-11-12); in Deep Research a skill prefaces only the report-writing call, never what the run searches for (§12.3).
- Integration cost: most skills target hosts with shell and Python execution; no code-execution tool was found in `eulen/agent` or `eulen/inference`, and a skill cannot add one (§15.2); bodies need review against `EULEN_VOICE.md`; per-skill licences need reading before use.

### 7 — MEDIUM — https://github.com/AkariAsai/OpenScholar
- Apache-2.0. Retrieval-augmented LM for scientific literature: retriever, reranker, self-feedback generation loop, post-hoc citation attribution; the benchmark lives in the separate ScholarQABench repo. Python 3.10 conda environment, needs `S2_API_KEY`; training code for Llama 3.1 8B is included (not usable under §4.2.1); inference can use a proprietary LLM through an API flag. No PyPI package checked. English.
- Eulen need: Deep Research synthesis (§12) and citation enforcement (§10.12, which regenerates once on a violation).

### 8 — MEDIUM — https://github.com/VectifyAI/ChatIndex
- Apache-2.0. Conversation tree: leaf nodes hold raw messages, internal nodes hold topic summaries; an LLM walks the tree top-down with lossless fallback. No PyPI package named `chatindex` (404); installed by clone; the build step uses OpenAI and the query step Anthropic.
- Benefit: lossless, multi-resolution retrieval over threads retained indefinitely (`AIMWARE_CONCEPT.md` §4.17), against `eulen/chat/compaction.py` (derived, cached summaries; merge-never-copy-forward, §32.31) and `eulen/memory/`.
- Trade-off: overlaps the memory-mechanism wording (`AIMWARE_CONCEPT.md` §4.5.3; §11.1) and the compaction rule (§32.31, `[ARCHITECTURE]`); each LLM call it makes would be charged by the ledger.

### 9 — MEDIUM — https://github.com/lfnovo/open-notebook
- MIT. README: sources (PDF, video, audio, web), chat with citations to sources, notes and insights, content transformations, AI-assisted notes, full-text and vector search, REST API, 20+ providers through the Esperanto library, UI in 14 languages (Arabic not listed); stack Python, Next.js, SurrealDB, LangChain. Quizzes are not advertised in the README read (unverified).
- Benefit: chat-with-sources, transformation and provider-handling patterns and code quality, compared with `eulen/chat/`, `eulen/workspace/library.py` and the multi-provider layer in `eulen/inference/`.
- Excluded element: multi-speaker podcast generation (`EULEN_BACKEND_ARCHITECTURE.md` §16.4.1, §32.70). Trade-offs: SurrealDB is judged by rebuilding on Postgres (§32.20); LangChain per §11.1.

### 10 — MEDIUM — https://github.com/lfnovo/quiz-me
- MIT. PyPI `quiz-me` 0.1.1 (2026-01-15), `requires_python >=3.10`; depends on `langchain-core`, `langgraph>=1.0.0`, `ai-prompter`. Generates multiple-choice, open-ended (with rubric) and fill-in-the-blank questions from content or a topic, with an optional second-model supervisor, retries, feedback-driven improvement and a `language` setting.
- Benefit: `eulen/workspace/card_generation.py` is one structured call validated against `GeneratedSet`, with no second-model review; quiz-me's supervisor and improve loops address that. Arabic question quality is unverified.
- Trade-off: LangGraph dependency per §11.1, or the generator/supervisor loop rebuilt natively.

### 11 — MEDIUM — https://github.com/Sreehari05055/ChatPilot
- Apache-2.0. README: Docling parsing, multi-keyword and clause-level agentic retrieval with relevance re-evaluation and deep-context fetch, OpenAlex query-decomposition RAG, coordinate-based source highlighting in PDFs, parallel tool calls in one step, a data-analysis agent that sends the LLM only schema-level context and runs generated Python in an isolated Docker sandbox; stack LangChain, LangGraph, ChromaDB.
- Benefit, rebuilt on Postgres (ChromaDB is not added): clause-level retrieval and deep-context fetch against `eulen/knowledge/retrieval.py`; highlighting against `eulen/knowledge/geometry.py`. The data-analysis agent has no Eulen counterpart; no code-execution tool was found in `eulen/agent`, so it would be a new capability.
- Trade-offs: LangChain/LangGraph per §11.1; the sandbox adds an execution surface to §21.

### 12 — MEDIUM — https://github.com/Sreehari05055/thesys-core
- AGPL-3.0 (LICENSE); §28 lists AGPL-3.0 packages as excluded and Eulen's `LICENSE` is proprietary, so code is not copied. Ideas judged rebuilt natively: pairwise claim comparison across two papers (corroboratory, contradictory, neutral, with confidence; the source calls the third-party TypeSafe Jev API), reader mode that asks about a selected span, figure descriptions at ingest with figure-citation highlighting, a fixed paper-summary format. BibTeX/RIS export already exists (`eulen/workspace/reference_export.py`). ChromaDB is not added.

### 13 — MEDIUM — https://github.com/exa-labs/benchmarks
- MIT. Harness that swaps Exa, Perplexity, Parallel, Brave or Tavily into one research agent with bootstrap confidence intervals; datasets: WebCode 840 queries, People 1,400, Company 839, Publication retrieval 1,866 (paper and tip-of-the-tongue tracks). Python 3.11+, `uv`. README result tables are Exa-published, historical and carry no CIs.
- Eulen need: Exa against the free stack is settled (§33.1 #6, 2026-09-18) and Brave primary / Tavily secondary is closed (§33.1 #7); Eulen's own comparisons are `tools/paper_retrieval_comparison.py`, `tools/websearch_provider.py`, `eval/papers`, `eval/websearch`. The datasets are English; Arabic is not listed.

### 14 — MEDIUM — https://github.com/VectifyAI/OpenKB
- Apache-2.0. PyPI `openkb` 0.4.5 (2026-07-20), `requires_python >=3.10`, exact pins `openai==2.44.0`, `litellm==1.87.2`, `pageindex==0.3.0.dev3`, `openai-agents==0.17.3`. Compiles documents into an LLM-written wiki (summaries, concept and entity pages), uses PageIndex for PDFs of 20 pages or more, distils portable agent skills from the wiki, local-first CLI and web workbench.
- Eulen need: Library (`eulen/workspace/library.py`) and skills (§15, agent-created skills on Mach). LLM-written derived pages of book-library text fall under the clearance gate for textbooks (`AIMWARE_CONCEPT.md` §4.3.2).

### 15 — MEDIUM — https://github.com/allenai/s2orc-doc2json
- Apache-2.0. Converts Grobid TEI XML, arXiv LaTeX archives (via `latexpand` and `tralics`) and PMC JATS XML into S2ORC JSON; README environment is Python 3.8 and Grobid 0.7.3. A PyPI listing for this project was not identified (the PyPI `doc2json` package is a different project). Last activity unverified.
- Eulen need: Grobid already runs as a separate service for bibliography extraction only (`eulen/knowledge/ingestion/grobid.py`); no JATS or LaTeX parser was found in `eulen/`; the PubMed·PMC and arXiv rungs link out to the registry page (`eulen/knowledge/external/papers.py`).

### 16 — MEDIUM — https://github.com/NVIDIA-NeMo/Anonymizer
- Apache-2.0. PyPI `nemo-anonymizer` 0.4.0 (2026-09-18), 10 releases, `requires_python >=3.11`; depends on `data-designer<0.10`. Detects entities with GLiNER-PII plus LLM augmentation; replacement strategies substitute, redact, annotate, hash. README: tested mostly on English, multilingual quality not evaluated; default LLM provider is OpenRouter; telemetry on by default with opt-out.
- Eulen need: `eulen/observability/redaction.py` redacts credentials and content-shaped log fields, not personal entities inside text; conversations and attachments are retained indefinitely (`AIMWARE_CONCEPT.md` §4.17). A requirement to anonymize student text was not found in the architecture sections read (§21, §25.1) or in `eulen/analytics`.

### 17 — MEDIUM — https://github.com/langchain-ai/langgraph
- MIT. PyPI 1.2.16 (2026-10-16), 281 releases. Advertises durable execution, human-in-the-loop interrupts, short- and long-term memory and persistence.
- Eulen's durable runs are bespoke: lease-fenced executors, per-round checkpoints and resumable jobs (`eulen/agent/runs.py`, `eulen/agent/checkpoint.py`, §12.3). No recorded gap that LangGraph fills was found. `docs/evaluations/memory/MEMORY_EVAL_LANGCHAIN.md` found its `Store` usable outside the graph engine but inside the `langgraph` package family.
- Trade-off: §11.1 and §27 ("would pull Eulen's clean bespoke routing toward a graph-execution model it does not need"). Many candidate sources here build on it.

### 18 — MEDIUM — https://github.com/langchain-ai/deepagents
- MIT. PyPI `deepagents` 0.7.29 (2026-10-20), 141 releases; requires `langchain>=1.4.6`, `langchain-anthropic`, `langchain-google-genai`; built on LangGraph. Advertises sub-agents with isolated context, a pluggable filesystem for offloading tool output, context summarization, on-demand skills, persistent memory backends and human approval of tool calls.
- Benefit: patterns to compare with `eulen/agent/council.py`, `eulen/agent/deep_research.py`, `eulen/agent/toolloop.py` and `eulen/services/skills.py`. Trade-offs: §11.1 (dependencies, and persistent memory per §4.5.3).

### 19 — MEDIUM — https://www.open-notebook.ai/
- Site unreachable from this session (403); unverified. Third-party listings repeat the README (self-hosted NotebookLM alternative, podcasts, REST API, MIT). The elements and trade-offs are those of rank 9.

### 20 — MEDIUM — https://github.com/NVIDIA-NeMo/labs-OO-Agents
- Apache-2.0. PyPI `nooa` 0.0.10 (2026-09-04), 4 releases, `requires_python >=3.12,<3.14`; depends on `litellm>=1.97.0`. Agents as Python classes, code-as-action in a REPL; README labels it research software and says its deny-lists are "not a containment boundary"; optional `nooa-memory`; linked paper arXiv 2607.20709 and an NVIDIA blog on six harness capabilities (not read).
- Eulen need: bespoke tool loop (`eulen/agent/toolloop.py`, `eulen/agent/runtime.py`). No execution of model-written code was found in `eulen/agent`. `nooa-memory` falls under the memory-mechanism wording (§4.5.3).

## 5. LOW

### 21 — LOW — https://github.com/allenai/pdffigures2
- Apache-2.0. Scala/sbt on the JVM. Extracts captioned figures and tables with page, bounding box, in-figure text and caption, plus experimental section titles, from scholarly PDFs (computer-science focus). No PyPI package; last activity unverified.
- Eulen: figure and table structure comes from Docling's layout and table models (`eulen/knowledge/ingestion/`); a JVM component must clear the bar set for `opendataloader-pdf` (§27, §32.12); Grobid is already a JVM sidecar. Arabic captions are not addressed in the README.

### 22 — LOW — https://pageindex.ai/
- Site unreachable from this session (403); unverified. README links it as the hosted PageIndex: cloud API, app, MCP. Third-party listings describe a chat platform for uploaded documents plus MCP and API access; cloud pricing not found; developer Vectify AI.
- Benefit is that of rank 3 without the self-hosted option. Trade-off: sending textbooks to a hosted third-party service is the data-egress reason `llama-parse` is excluded (§27); `AIMWARE_CONCEPT.md` §4.3.2 limits textbooks to cleared material.

### 23 — LOW — https://github.com/langchain-ai/langchain
- MIT. PyPI 1.4.6 (2026-10-14), 523 releases. Model and tool abstractions and integrations.
- Eulen's inference layer is deliberately thin over `openai` and `instructor` (§32.9, `[ARCHITECTURE]`); no recorded gap that LangChain fills was found; it is already in `uv.lock` transitively. Trade-off: §11.1 and §27; `docs/evaluations/memory/MEMORY_EVAL_LANGCHAIN.md` is the prior evaluation.

### 24 — LOW — https://github.com/monid-ai/monid
- MIT (2026). TypeScript/Deno declarative connector framework behind a hosted gateway: "OpenRouter for agent tools", 2,000+ tools across 72+ providers, free `discover` and `inspect`, billed `run`, per-call usage metering.
- Eulen: external retrieval uses direct providers (Brave, Tavily, Firecrawl hosted-only, §32.42; academic free stack, §33.1 #6–#7). Connectors and MCP are flagged not-MVP (`AIMWARE_CONCEPT.md` §4.11, §5; untagged). A gateway adds a third party between Eulen and each provider.

### 25 — LOW — https://monid.ai/
- Site unreachable from this session (403); unverified. Third-party listings (stork.ai, chatgate.ai, kingy.ai) describe a pay-per-use gateway with a $1 free credit and per-call prices from $0.0013; they disagree on catalog size (1,700 to 2,000+ tools) and one dated 2026-09-01 calls the pricing documentation internally inconsistent.

### 26 — LOW — https://github.com/allenai/olmocr
- Apache-2.0. PyPI `olmocr` 0.4.27 (2026-03-12), `requires_python >=3.11`. 7B VLM converting PDFs and images to Markdown; GPU for local inference or a remote vLLM `--server` mode; ships olmOCR-Bench (7,000+ cases over 1,400 documents).
- Eulen: the ingestion OCR engine was selected by the Arabic acceptance gate as Azure AI Document Intelligence (§10.3.4, `eval/ocr/acceptance-v1`). `docs/evaluations/diligence/GROUP3_PIXELRAG_UNLIMITEDOCR.md` records olmOCR as fine-tuned on English with Arabic not supported; `eval/ocr/README.md` records DeepInfra deprecating its olmOCR checkpoints. `olmocr[gpu]` pulls CUDA wheels, which §28 excludes (2026-10-18).

### 27 — LOW — https://github.com/exa-labs/crewAI
- MIT (crewAI, Inc. copyright); a fork of crewAI. Upstream `crewai` on PyPI is 1.15.28 (2026-10-20), 476 releases. What the fork changes is unverified from its README, which is upstream's.
- Eulen: agent orchestration runs on the bespoke loop; Exa is not adopted on the academic rung (§33.1 #6).

### 28 — LOW — https://github.com/allenai/scispacy
- Apache-2.0. PyPI `scispacy` 0.6.2 (2025-10-01), 17 releases, `requires_python <3.13` and `numpy<2.0` against Eulen's 3.13 and `numpy` 2.3.5. spaCy pipelines and NER models for biomedical English text.
- Eulen: no module performing entity recognition on academic text was found in `eulen/`.

### 29 — LOW — https://github.com/allenai/papermage
- Apache-2.0. PyPI `papermage` 0.20.0 (2024-04-05), 8 releases; README calls it an EMNLP 2023 research prototype that is unlikely to be maintained; pins `pdfplumber==0.7.4` against `uv.lock` 0.11.10. Layered document model (pages, sections, figures, tables, bibliographies, equations) with bounding boxes.
- Eulen: Docling structure and `eulen/knowledge/geometry.py` already carry layout and boxes.

### 30 — LOW — https://github.com/monid-ai/activegraph-monid
- No LICENSE file found at the default branch (unverified). README requires Python `>=3.14` and an Anthropic key; demo research agent on the third-party `activegraph` event-sourced runtime (not inspected) and Monid, with fork-and-diff traces.

### 31 — LOW — https://github.com/allenai/science-parse
- Apache-2.0. Scala/Java on the JVM; its README points to SPv2 as the new version; extracts title, authors, abstract, sections, bibliography and mentions. Eulen's reference lane is Grobid (§32.13). Last activity unverified.

### 32 — LOW — https://github.com/allenai/pawls
- Apache-2.0. PDF annotation UI (four Docker services including a Grobid fork). No annotation-UI need was found; Eulen's labelled sets are `eval/gold` and `tools/gold_answers.py`. Last activity unverified.

### 33 — LOW — https://github.com/AkariAsai/KILT
- MIT. 2019-Wikipedia knowledge-intensive benchmark (FEVER, entity linking, slot filling, QA); Python 3.7 environment, MongoDB, 34.76 GiB knowledge source; English. Eulen's retrieval evaluation is its own harness (§10.13).

### 34 — LOW — https://github.com/Future-House/robin
- Apache-2.0. Drug-repurposing multi-agent system; the data-analysis half requires the Edison platform and purchased credits. No Eulen module or need.

### 35 — LOW — https://github.com/exa-labs/research-paper-app
- No LICENSE file found (unverified). Next.js and Vercel AI SDK demo over Exa search with Anthropic. Eulen's backend is Python and Exa is not adopted (§33.1 #6).

### 36 — LOW — https://github.com/anthropics/claude-code
- LICENSE: "© Anthropic PBC. All rights reserved", subject to Anthropic's Commercial Terms; not licence-compatible for adoption. The repository holds plugins and documentation for a terminal coding tool; no Eulen module or need.

### 37 — LOW — https://github.com/xiaomi-research/colar
- Apache-2.0. A model-training method (latent reasoning compression with a trained latent head; PyTorch, Llama-3.2-1B on math datasets); README abstract reports 53.3% shorter reasoning chains at 4.8% accuracy loss on four math datasets and points to a successor, CoLaR-2. Eulen serves DeepSeek-V4-Flash-0731 through a managed provider with no training infrastructure.
- Trade-off that remains: the conflicting element is the whole source. Using it reopens `AIMWARE_CONCEPT.md` §4.2.1, §4.3.3 and §4.14 ("No training of any kind", `[DECIDED]`) and the roughly 16× per-message cost basis §4.2.1 states. The Founder settles it.

### 38 — LOW — https://github.com/xiaomi-research/xiaomi-tabldm
- README states usage is subject to the Xiaomi-TabLDM Non-Commercial License while the LICENSE file at the default branch contains Apache-2.0 text; which governs is unverified. Tabular in-context classifier and regressor on PyTorch. Eulen has no tabular-prediction feature.

### 39 — LOW — https://github.com/exa-labs/lance
- Not found: `github.com/exa-labs/lance` returns 404, no raw README is served, and web search lists no such repository. Everything about it is unverified.

### 40 — LOW — https://github.com/allenai/allenact
- MIT. Reinforcement-learning framework for embodied AI (iTHOR, Habitat, PPO); PyPI 0.5.4, last upload 2024-01-23. No Eulen module or need.
