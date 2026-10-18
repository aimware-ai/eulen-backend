# nano-NotebookLM evaluation

- Source: https://github.com/ArthurYangX/nano-NotebookLM, commit `ed968a74bff81fd8dc24def0de4346bb90e1f92b` (committed 2026-08-29T11:23:44+08:00), 105 commits in the clone, 180 tracked files (174 text files with 63,818 lines, 6 PNG), version 0.2.0 (`pyproject.toml:3`), licence Apache-2.0 (`LICENSE`, `pyproject.toml:6`; `CHANGELOG.md:10-12` records the change from MIT; the `LICENSE` text differs from the canonical Apache-2.0 text, X15).
- What the source is: a single-user, self-hosted study assistant — FastAPI (`api/server.py`, one file) with a React-over-CDN front end and no build step; course-file ingestion (PyMuPDF by default, optional MinerU, LibreOffice PPTX-to-PDF sidecar); BM25 + FAISS retrieval fused by RRF; a two-stage LLM knowledge-graph extractor with graph retrieval; per-file LaTeX note generation with a review pass, KaTeX preview and optional tectonic PDF; an exam-prep question bank; an editable mind map; a 20-preset LLM provider matrix. No authentication, no database (`artifacts/` files), Chinese and English UI only.
- Evaluated against: `aimware-ai/eulen-backend` at `origin/main` `da18230f9366baa45b7ed1577c615df272bc4dd1` (fetched immediately before the worktree was created; re-fetched at commit time, unchanged).
- Declared runtime used for runs: Python `>=3.13,<3.14` (`pyproject.toml:5`, `.python-version` 3.13); uv 0.11.32; Python 3.13.16; Eulen environment from `uv sync --frozen --no-install-project` over `uv.lock` (markdown-it-py 4.2.0, python-docx 1.2.0, weasyprint 70.0, pypdfium2 5.13.0, playwright 1.62.0, python-pptx 1.0.2, pydantic 2.13.4, docling 2.140.0, docling-core 2.101.1, docling-slim 2.140.0, pytest 9.1.1). `uv sync --group ingest` could not complete in the sandbox (the torch CPU wheel host is refused by the proxy); the three docling packages above were installed individually at the `uv.lock` versions. The source has no lock file; its tests ran in a separate Python 3.13.16 environment built from its own `pyproject.toml` dependencies (anthropic 1.15.0, faiss-cpu 1.15.1, fastapi 0.146.0, httpx 0.28.1, networkx 3.7, numpy 2.5.4, openai 3.35.1, pydantic 2.14.1, pymupdf 1.28.2, pytest 9.1.1, pytest-asyncio 1.4.0, rank-bm25 0.2.2, tiktoken 0.14.0). The source declares Python `>=3.10` (`pyproject.toml:7`).
- Run date: 2026-10-18.
- [DECIDED]/[OPEN] registry consulted: `EULEN_BACKEND_ARCHITECTURE.md` (§33 read in full: no item in §33.1 or §33.2 is closed or governed by F1), `EULEN_UX_BLUEPRINT.md`, `AIMWARE_CONCEPT.md`, `EULEN_BLUEPRINT_AUDIT.md`, `EULEN_VOICE.md`, `EULEN_MEMORY_ARCHITECTURE.md` (as cited by the architecture document). F1 conflicts with no [DECIDED] item and closes no [OPEN] item: searches of those documents for `katex|mathjax|mathml|latex|equation|formula` found no governing text on mathematical notation in exports (the matches in the governing documents are `EULEN_VOICE.md:20,124` "wit formula"; the remaining matches are research notes under `doc/` that describe other products).
- Defects in the evaluated project found during the examination are reported to the requester outside this file.

---

## 1. Findings

### F1. Mathematics in exported documents: lift TeX spans out of Markdown parsing and render them with KaTeX

- What is useful, and where in the source:
  - Lifting math spans out of the text before any Markdown or HTML-escape pass and putting them back afterwards: `frontend/markdown.js:69-92` (`stashMath`; the four delimiter forms `$$…$$`, `\[…\]`, `\(…\)`, `$…$` at lines 77-80; restore at 81-90); the same call is stage 1 of the LaTeX preview shim (`frontend/latex-to-html.js:144-146`, restore at 330) and of the Markdown renderer (`frontend/app.jsx:2463-2481`).
  - Rendering the lifted spans with KaTeX, with `$`-delimited code and `pre` content excluded and a parse failure not aborting the page: `frontend/markdown.js:33-60` (`renderMath`; delimiters 46-51, `throwOnError:false` 52, `ignoredTags` 53); KaTeX 0.16.11 pinned at `frontend/index.html:15-17`.
  - URLs: https://github.com/ArthurYangX/nano-NotebookLM/blob/ed968a74bff81fd8dc24def0de4346bb90e1f92b/frontend/markdown.js#L69-L92 , https://github.com/ArthurYangX/nano-NotebookLM/blob/ed968a74bff81fd8dc24def0de4346bb90e1f92b/frontend/markdown.js#L33-L60 , https://github.com/ArthurYangX/nano-NotebookLM/blob/ed968a74bff81fd8dc24def0de4346bb90e1f92b/frontend/index.html#L15-L17
- Why:
  - The decided single model writes mathematics as `\(…\)` and `\[…\]` spans: 306 of 981 answers (31.2%) in Eulen's committed evaluation runs contain at least one delimited span — 165 of the 489 Arabic answers and 141 of the 492 English answers — with 7,923 spans (4,979 inline, 2,944 display) (X3). A scan of every `eval/**/*.jsonl` row text field of 200 or more characters for delimited math matched only these three run files (`eval/thinking/runs/holdout.jsonl`, `layout-ab.jsonl`, `primary.jsonl`).
  - The export path has no representation for a math span: report text is parsed by markdown-it in CommonMark mode (`eulen/workspace/export/message_content.py:56,73`); a `Run` holds text, bold, italic and a citation only (`eulen/workspace/writer_content.py:58-66`); DOCX writes `run.text` (`eulen/workspace/export/docx_export.py:122-134`) and PDF escapes it into HTML (`eulen/workspace/export/pdf_export.py:192-205`). The reports reach this path through `eulen/workspace/jobs.py:1057-1083` (a Deep Research report, a task's result, a Council synthesis; docstring at 1064). Searching `eulen/**/*.py` for `katex|mathjax|mathml|omml` returns 0 matches; the vendored `eulen/workspace/assets/mermaid.min.js` contains KaTeX source at 7 lines but exposes no standalone API.
  - The loss occurs in both languages, against `EULEN_BACKEND_ARCHITECTURE.md:2222-2232` (§22.1: equal Arabic and English, an export acceptance test per format).
- How:
  - Before `_PARSER.parse` (`message_content.py:73`), the delimited spans are replaced by placeholders and restored after parsing — the mechanism of `markdown.js:69-92`.
  - Each span is rendered with KaTeX plus `contrib/mhchem` in a browser, and the result captured as a picture with its own width and height — the browser path the diagram renderer already drives (`eulen/workspace/diagrams.py:770-880`; `EULEN_BACKEND_ARCHITECTURE.md:1650-1670`, §16.4.1.2).
  - The picture is embedded as the diagram picture already is: DOCX `document.add_picture` at `docx_export.py:86-90`, PDF `<img>` through `_image_html` at `pdf_export.py:176-189`.
  - KaTeX and `mhchem` are handed to the browser from vendored files, as Mermaid is (`EULEN_BACKEND_ARCHITECTURE.md:1664`: "so rendering needs no route to the internet"); the source's CDN loading (`index.html:15-17`) is not the mechanism (R27).
- Proof (executed 2026-10-18; run IDs in §3.2):
  - X4: the 306 math answers passed through `document_from` and `render_doc_docx`: 0 of 7,923 delimited spans survive intact in the DOCX paragraph text; 6,487 span bodies survive with their delimiters removed and 1,436 are altered; of the 329 spans that contain a `\\` row separator, 0 bodies survive intact; 297 of the 306 outputs contain a TeX command in their text.
  - X5: five answers (the first five of those with at least two spans, 156 spans) through `render_doc_pdf` and text extraction with pypdfium2: the text of 5 of 5 PDFs contains TeX command source; 0 of 156 delimited spans intact; `_doc_html` output contains no `<img` for any of them.
  - X6: KaTeX 0.16.11 (published 2024-07-02; the source's pin) and 0.19.0 (published 2026-10-01) parse 7,891 of 7,924 spans with `throwOnError:true, strict:'ignore'`; the 33 failures are all "Undefined control sequence \ce"; with `katex/contrib/mhchem` loaded both parse 7,923 of 7,924; the single failure is malformed TeX in the model output ("Got function '\max' with no arguments as subscript"). The two versions give identical counts.
  - X7: Chromium (Playwright chromium-1194), KaTeX 0.16.11 auto-render plus mhchem, 7 spans chosen from the corpus (three matrix displays, two inline fractions, one with Arabic text in `\text{}`, one `\ce` reaction): 7 `.katex` nodes, 0 `.katex-error` nodes; the Arabic characters inside `\text{}` raise "No character metrics" console warnings and are drawn with the fallback face in the screenshot.
- References: KaTeX https://katex.org/ (auto-render, `contrib/mhchem`); npm `katex` 0.19.0 (`dist.integrity` sha512-v6Tznz3zJ7u3niRCoDTsumM2+HA2XXcCu+WAacCeHD2z3p9A9Ks987o5FzfTGBN0e8A0vjEgIDvLbICrXpdw/Q==) and 0.16.11 (`dist.integrity` sha512-RQrI8rlHY92OLf3rho/Ts8i/XvjgguEjOkO1BEXcU3N8BqPpSzBNwV/G0Ukr+P/l3ivvJUE/Fa/CwbS6HesGNQ==); CommonMark backslash escapes https://spec.commonmark.org/0.31.2/#backslash-escapes ; the source locations above.
- Exact target point in our project:
  - `eulen/workspace/export/message_content.py`: `_PARSER` at line 56; `document_from` at 68-108 (parse call at 73); `_runs` at 142; `_pieces` at 207.
  - `eulen/workspace/writer_content.py`: `Run` at 58-66; `DocContent` at 119-124 (stored as `documents.content jsonb`, `EULEN_BACKEND_ARCHITECTURE.md:1567`).
  - `eulen/workspace/export/docx_export.py`: `_add_runs` at 122-134; diagram picture embedding at 86-90.
  - `eulen/workspace/export/pdf_export.py`: `_doc_html` at 132-173; `_image_html` at 176-189; `_runs_html` at 192-205; `render_doc_pdf` at 208.
  - `eulen/workspace/jobs.py`: `_render_report` at 1057-1088 (call at 1083).
  - `eulen/workspace/diagrams.py`: `MERMAID_VERSION` at 679; `mermaid_script` at 723; `MermaidRenderer` at 770; `_draw` at 848. `eulen/workspace/assets/` (vendored `mermaid.min.js`, `MERMAID_LICENSE`); `deploy/diagram-browser/`.
- Adoption type: package used as-is — `katex` (npm; `LICENSE` "The MIT License (MIT) Copyright (c) 2013-2020 Khan Academy and other contributors"; `package.json` `"license": "MIT"`) with `katex/contrib/mhchem` (`mhchem.js:19` "released under the MIT license"; `mhchem.js:30-35` carries an Apache-2.0 header for the MathJax-derived part), vendored beside `mermaid.min.js`. The placeholder lift and restore, the math representation in `Run`, the browser capture and the DOCX/PDF embedding are written natively; the source contributes the idea only. The `Run`/`DocContent` change touches the stored Writer content contract.

---

## 2. Rejected

Each entry: what was dropped, its source in nano-NotebookLM, proof of rejection (file:line or executed run), and any conflict with a [DECIDED] or [OPEN] item. No [OPEN] item is closed by any entry.

- R1. The multi-provider LLM matrix: per-provider create/update/delete/test, default selection, per-request `backend` override, backend chip, 20 provider presets. Source: `nano_notebooklm/ai/router.py`, `ai/openai_backend.py`, `ai/claude_backend.py`, `ai/local_backend.py`, `ai/base.py`, `config.py`, `api/server.py:4620-4700` (`/api/providers*`), `frontend/settings.jsx:107-548`, `frontend/app.jsx:491-508,1905-1911`, `.env.example:1-60`. Conflict: [DECIDED] "One model, no selector" (`EULEN_BACKEND_ARCHITECTURE.md:75`; `AIMWARE_CONCEPT.md:152`). Executed: `tests/test_providers_api.py` 24 passed, `tests/test_providers_walkthrough.py` 1 passed (X2).
- R2. A student-set assistant name and icon (`persona`, `persona_icon`). Source: `api/server.py:631-638`, `ai/prompt_templates.py` (`_safe_persona`, `PERSONA_MAX_LEN`), `skills/qa_skill.py:527-554`, `frontend/settings.jsx:900-950`, `frontend/app.jsx:525-573`; `tests/test_persona.py` 24 passed (X2). Conflict: the decided character — `EULEN_VOICE.md:28-77` (§1) and `:67-74` ("inside the product, Eulen speaks as itself").
- R3. Student-selectable embedding presets with per-preset FAISS namespaces and a background rebuild. Source: `kb/store.py`, `api/server.py:4494` (`/api/settings/embedding`), `frontend/settings.jsx:683-703,731-839`, `scripts/reembed_all.py`, `.env.example` (embedding block); `tests/test_embedding_preset.py` 18 passed (X2). Proof: the embedding model is the operator's decision in our project — `eulen/knowledge/reembed.py:1-30` ("A model change is Eulen's decision") — and re-embedding exists natively (`eulen/knowledge/reembed.py`); the source ships no retrieval-quality measurement for any preset (grep `ndcg|mrr@|recall@|precision@|benchmark` over its tracked files matches only comments at `api/server.py:3346,3414`).
- R4. PyMuPDF as the default PDF extractor. Source: `ingest/extractors.py:18` (`import fitz`), `:185` (`engine: str = "pymupdf"`). Conflict: [DECIDED] PyMuPDF/pymupdf4llm excluded, AGPL-3.0 (`EULEN_BACKEND_ARCHITECTURE.md` §28 table, "PyMuPDF / `pymupdf4llm`"; decision register row 77, line 2740).
- R5. MinerU as an extraction engine (server singleton, subprocess CLI, device selection, `[mineru]` extra). Source: `ingest/extractors_mineru.py` (1-1307), `scripts/ingest_with_mineru.py`, `pyproject.toml:65-66`, `.env.example` (MinerU block). Conflict: [DECIDED] MinerU excluded, AGPL-3.0 (`EULEN_BACKEND_ARCHITECTURE.md` §28 table, "MinerU"; line 2740); the ingestion engine is Azure Document Intelligence, adopted on a measured comparison against thirteen other candidates (`EULEN_BACKEND_ARCHITECTURE.md:878`; `eval/ocr/README.md:36-42`). Executed: `tests/test_extractors_mineru.py` 27 passed 1 skipped, `tests/test_extractors_mineru_server.py` 49 passed (X2); the MinerU runtime itself was not installed.
- R6. LibreOffice `.pptx` → PDF sidecar so that a slide has a page picture. Source: `ingest/pptx_pdf.py:1-213`, `api/server.py:3355-3364,3455`, `tests/test_pptx_pdf.py` 13 passed and `tests/test_pptx_via_mineru_sidecar.py` 9 passed (X2). Proof of the gap: a PPTX citation has no page picture — `eulen/chat/service.py:957-967` returns `not_found` when `corpus_page_images` has no row, and `page/` holds renders "from the book library and PDF uploads" (`EULEN_BACKEND_ARCHITECTURE.md:277`). Executed (X9): LibreOffice 24.2.7.2 converted a generated 20-slide deck to a 20-page PDF in 1.19 s (exit 0); its install tree is 313 MB (`du -sh /usr/lib/libreoffice`, 13 installed packages). Conflict: [DECIDED] §32.18 "Ruled out. A LibreOffice conversion service (a heavy additional runtime for one format)" (`EULEN_BACKEND_ARCHITECTURE.md:2897`); the decision's own scope line reads "Governs. §3, §16.4" (export rendering), and ingestion (§10) is not named.
- R7. LaTeX-to-prose surrogate text for formula-bearing chunks (`embed_text`). Source: `ingest/formula_surrogate.py:1-160`. Proof: the stated premises are MiniLM-L6 embeddings and a character-bigram BM25 over Chinese (`formula_surrogate.py:4-16`); our lexical arm is a Postgres `tsvector` with an Arabic-aware configuration (`eulen/knowledge/text.py:6,144-177`) and Docling formula enrichment is off (`eulen/knowledge/ingestion/structural.py:650`); the source ships no measurement of retrieval before and after; one LLM call per formula chunk (about 500 input and 300 output tokens, `formula_surrogate.py:19-21`) would be a new cost line; no retrieval run is possible here (no inference or embedding credentials).
- R8. Hybrid retrieval by reciprocal rank fusion over BM25 and FAISS. Source: `kb/hybrid_search.py:1-68`, `kb/bm25_index.py`, `kb/vector_index.py`, `kb/store.py`; `tests/test_search.py` 11 passed, `tests/test_kb_search_strict.py` 38 passed (X2). Proof: our retrieval has a lexical arm over `tsvector` with `ts_rank_cd` (`eulen/knowledge/text.py:144-177`), a vector arm, a merge (`eulen/knowledge/ranking.py:371`), a weighted normalised blend with silo boost and quality penalties (`ranking.py:406-437`), a relevance floor and a cross-encoder rerank (`ranking.py:461-494`), measured by the project's own harness (§10.13; `eval/gold/v2`). No measurement exists, in the source or here, that RRF outperforms that blend; running ours needs a database and embeddings not available in the sandbox.
- R9. History-aware query rewrite, translated-query retry, cross-course fallback, filter-empty path and intent routing. Source: `skills/qa_skill.py:1-1355`, `orchestrator/router_intent.py:1-376`, `frontend/assistant.jsx:200-224`; `tests/test_router_intent.py` 74 passed, `tests/test_router_intent_strict.py` 62 passed, `tests/test_router_dynamic.py` 16 passed, `tests/test_qa_supplementation_policy.py` 9 passed (X2). Proof: one classification per turn already sees the replayed history and returns a scope hint and English retrieval phrases (`eulen/chat/turn.py:886-921`; `eulen/knowledge/routing.py:86-100`); the hint widens the lexical query (`eulen/knowledge/library.py:457-480`); the vector arm is deliberately not widened (same docstring) because its embedding is taken of the turn (`eulen/chat/turn.py:755`). Whether widening the vector arm helps cannot be measured here: the thinking corpus holds 4 grounded scenarios with 8 grounded follow-up turns and carries no retrieval-relevance labels (`eval/thinking/corpus.json`), and no retrieval run is possible without embeddings.
- R10. Knowledge-graph construction (two LLM stages per file) and graph retrieval. Source: `kg/extractor.py:1-884`, `kg/graph.py`, `kg/merger.py`, `kb/graph_search.py:1-629`, `skills/qa_skill.py` (graph path), `.env.example` (GraphRAG block); `tests/test_graph_search.py` 15, `tests/test_kg_extractor.py` 14, `tests/test_kg_stage_b_sampling.py` 6 passed (X2). Proof: the source ships no retrieval-quality evaluation (R3 grep); construction is LLM-bound (`kg/extractor.py:86-101`; the source's own estimator constant `STAGE_A_SECS_PER_CALL = 45.0`, `api/server.py:3511`) and cannot be run without credentials; our ordinary-chat retrieval is a deterministic hierarchy walk with no LLM browsing (`eulen/agent/toolloop.py:22-25`, citing `eulen/knowledge/retrieval.py::descend` and §32.43); no document of ours specifies a knowledge graph.
- R11. The editable mind-map interface, edit overlay and node deep-dive. Source: `frontend/mindmap.jsx:1-1237`, `kg/visualizer.py`, `api/server.py:2467-2980`, `frontend/study-state.js` (mind-map helpers); `tests/test_mindmap_*.py` (24 + 9 + 6 + 18 + 7 passed, X2). Proof: a client interface over graph data that does not exist in our project; concept diagrams are authored as validated Mermaid text (`eulen/workspace/diagrams.py:81-87`, `EULEN_BACKEND_ARCHITECTURE.md` §16.4.1); no value was demonstrated for a graph editor.
- R12. Exam analysis from past papers ("patterns and high-frequency topics"). Source: `skills/exam_analyzer.py:1-96`, `api/server.py:1555`. Conflict: [DECIDED] "no exam-topic prediction — all explicitly considered and explicitly declined" (`EULEN_UX_BLUEPRINT.md:1368`; `EULEN_BLUEPRINT_AUDIT.md:178`).
- R13. The exam-prep bank: topic extraction with weights, seeded questions, sampling of non-mastered questions, per-question mastery (3 consecutive correct) and topic mastery (0.8 of at least 3), variant generation for wrong answers, and the mastery tracker. Source: `skills/exam_prep.py:1-1179` (constants 51-53), `skills/mastery_tracker.py`, `skills/quiz_generator.py`, `api/server.py:1590-1690`, `frontend/exam-prep.jsx:1-525`; `tests/test_exam_prep.py` 41 passed (X2). Conflict: [DECIDED] the review surface is score and attempts only, "No spaced-repetition scheduling is specified upstream and none is invented here" (`EULEN_BACKEND_ARCHITECTURE.md:1589`, `:1591-1595`); topic weights derived from course material are the "likely exam topics" inference the audit names as a poor fit (`EULEN_BLUEPRINT_AUDIT.md:178`).
- R14. Short-answer grading by case-insensitive substring overlap. Source: `skills/exam_prep.py:318-340`. Conflict: [DECIDED] a quiz card is "graded … leniently (casefolded, whitespace-collapsed, punctuation-trimmed) but exactly" (`EULEN_BACKEND_ARCHITECTURE.md:1594`; implemented at `eulen/workspace/cards.py:273-281`). Executed (X8): against the expected answer "The mitochondria produces ATP through oxidative phosphorylation", `check_answer` returns True for "the" and for "mito" and for "ATP".
- R15. The course-notes pipeline: per-file parallel generation, review pass, per-file hash cache, LaTeX output and sanitiser, LaTeX-to-HTML preview shim, tectonic PDF export, course report. Source: `skills/notes_full_course.py:1-994`, `skills/note_generator.py`, `skills/latex_sanitizer.py`, `skills/report_generator.py`, `frontend/latex-to-html.js:1-478`, `api/server.py:1738,2248`; `tests/test_notes_full_course.py` 31, `tests/test_notes_full_course_cache.py` 25, `tests/test_notes_pdf_export.py` 13, `tests/test_latex_sanitizer.py` 48, `tests/test_note_latex_output.py` 10 passed (X2). Proof: LaTeX is not among the decided outputs (`EULEN_BACKEND_ARCHITECTURE.md:1598-1618`, §16.4 table); PDF is produced by WeasyPrint through an HTML/CSS intermediate (§32.18, line 2894-2899), so tectonic would be a second PDF compiler; the Writer's decided model is drafting with the student (`EULEN_BACKEND_ARCHITECTURE.md:3104`); no measurement of the pipeline's output quality or latency exists in the source (R3 grep) and none can be run without credentials. The math-lifting idea inside it is F1.
- R16. Surfacing truncation per file and for the review pass (`files_truncated`, `review_truncated`). Source: `frontend/app.jsx:1316-1325,1372-1382,1937-1956`, `skills/notes_full_course.py`. Proof: already decided and implemented — [DECIDED] four outcomes for a generation that did not finish (`EULEN_BACKEND_ARCHITECTURE.md:3554-3561`, §32.94), `eulen/inference/client.py:688-741` (`TruncatedCompletionError`, `truncated`, `answer_of`).
- R17. The tool-calling agent loop, tool registry, checkpoint, parallel runner and sub-agents (web research, formatter). Source: `orchestrator/agent_loop.py:1-428`, `agent_tools.py`, `checkpoint.py`, `parallel.py`, `engine.py`, `session.py`, `tools/*`, `agents/*`; `tests/test_agent_loop.py` 13, `test_agent_loop_strict.py` 20, `test_agent_tools.py` 9, `test_agent_tools_strict.py` 41, `test_agent_tool_handlers.py` 19, `test_agent_api.py` 8, `test_agents.py` 4 passed (X2). Proof: ours carries a repeat-tool reminder, a round ceiling, per-call timeouts, concurrent `run_group` calls and a checkpointed seen-set (`eulen/agent/toolloop.py:1-60`); the source loop has a turn cap of 8 (`agent_loop.py:51`) and no repeat guard (no `repeat` or dedup match in the file); the source's read-only call batching (`agent_tools.run_tool_calls`, named in `agent_loop.py:5-9`) corresponds to our `run_group`. The web-research sub-agent screens results with six phrases (`agents/web_research.py:17-20`); our external content passes the single boundary in `eulen/knowledge/external/boundary.py` and `guard.py`.
- R18. A single JSON user-memory file and a session log. Source: `orchestrator/memory.py:1-143`, `orchestrator/session_log.py`, `api/server.py` (`/api/memory`, `/api/session-log`). Conflict: [DECIDED] memory is structured-fact-primary on Postgres with no third-party framework (`EULEN_BACKEND_ARCHITECTURE.md:1172-1174`; `EULEN_MEMORY_ARCHITECTURE.md` as cited there).
- R19. A pre-run duration estimate and stage-level progress on the upload status, with resume after a page reload. Source: `api/server.py:3303,3338,3353-3364,3406-3470,3511,4091`, `frontend/app.jsx:765-851,1597-1662,1688-1770`, `frontend/processing.jsx:1-231`; `tests/test_eta_estimator.py` 5 and `tests/test_upload_truthful_stages_v1.py` 5 passed (X2). Proof: the estimator is constants with a 1.4x margin, "Order-of-magnitude only" (`api/server.py:3412-3414`), and its test asserts ranges only (`tests/test_eta_estimator.py:1-12`); the source records an 8-page deck estimated at 21 s against about 130 s actual (`api/server.py:3459-3461`); our measured figures are different (hosted OCR 5-9 s per page, `eulen/knowledge/ingestion/jobs.py:57-58`; `eval/ocr/README.md:40`); no evidence was produced that a countdown or stage list changes any outcome. Adjacent decided item: "No ETA is computed and no queue position is exposed" for a queued turn (`eulen/inference/admission.py:38`; `EULEN_BACKEND_ARCHITECTURE.md:2123` "no estimate, ever"); ingestion status is the four-value enum at `eulen/workspace/models.py:121-136`.
- R20. Jittered exponential backoff on embedding batches. Source: `scripts/reembed_all.py:38-82` (batch 256, concurrency 8, ±20% jitter on 429/5xx; rationale in a code comment). Proof: no measurement of the benefit in the source; our provider concurrency is bounded by Redis-held leases with a measured capacity simulation (`eulen/inference/admission.py:1-30`; `eval/launch/capacity_sim/REPORT.md`); `Retry-After` is honoured in both forms (`eulen/knowledge/external/throttle.py:146-171`); the SDK client carries `max_retries` (`eulen/inference/client.py:994,1035`); job retries use fixed delays 2, 4, 8, 16 s (`eulen/worker.py:213-222`). No run was produced showing synchronised retries cause a failure in our system.
- R21. Client reading features: PDF citation modal with HEAD preflight, reader, notes table of contents, text-and-context highlights with notes, scroll-position cache, course manager. Source: `frontend/reader.jsx:1-421`, `frontend/app.jsx:27-109,2603-3581`, `frontend/study-state.js:918-1045`, `frontend/library.jsx`. Proof: client-side code with no server component; our repository contains no client; the server side of a citation page is `eulen/chat/service.py:929-970`; our code carries citation highlights (`eulen/chat/schemas.py:126-140`, `eulen/chat/router.py:144,257`) and a per-item student note (`eulen/workspace/models.py:218`) and holds no store of text-selection highlights over documents; no document of ours specifies one (`EULEN_BACKEND_ARCHITECTURE.md:277` names citation highlighting only).
- R22. Client transport and state helpers: defensive NDJSON stream parser, abortable requests, IME-composition Enter guard, localStorage persistence helpers, language modal. Source: `frontend/api.js:436-492`, `frontend/assistant.jsx:233-241,500-525`, `frontend/study-state.js`, `frontend/app.jsx:480-606`. Proof: client-side only; our streaming is server-sent events from the server (`eulen/chat/streaming.py`).
- R23. Demonstration shells and fixtures: static quiz and notes views bound to constants, sample data, design-host tweak panel. Source: `frontend/quiz.jsx`, `frontend/notes.jsx`, `frontend/data.jsx:1-120`, `frontend/tweaks-panel.jsx`. Proof: `quiz.jsx` and `notes.jsx` read `QUIZ_DATA`/`NOTES_DATA` from `data.jsx:81-97` and call no API.
- R24. Packaging, deployment, CI and documentation: `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `dev.sh`, `huggingface_space/*`, `.github/*`, `.gitignore`, `.env.example`, `CONTRIBUTING.md`, `CHANGELOG.md`, `CLAUDE.md`, `CLONE.md`, `NOTICE`, `README.md`, `README.zh-CN.md`, `docs/screenshots/*`. Proof: our deployment is Railway (`railway.json`, `nixpacks.toml`, `Procfile`); the source's README claims are not used as proof anywhere in this file. `dev.sh:100,146` call `scripts/ingest_all.py`, which is not among the source's tracked files.
- R25. The source test suite as a transferable asset. Source: `tests/*` (61 test files). Proof: X2 — 1,187 passed, 1 skipped, 0 failed; every file imports the source's own modules, so none exercises anything in our project.
- R26. The Chinese/English string table and stylesheet. Source: `frontend/i18n.js`, `frontend/styles.css`. Proof (X14): 427 keys, every key has `zh` and `en`, 0 contain Arabic; the stylesheet has 0 right-to-left or `dir` selectors. Neither can satisfy `EULEN_BACKEND_ARCHITECTURE.md` §22.1.
- R27. Loading KaTeX, React, d3 and CodeMirror from public CDNs. Source: `frontend/index.html:15-17`, `README.md:121-124`. Conflict: our diagram assets are vendored with an integrity check so that rendering needs no route to the internet (`EULEN_BACKEND_ARCHITECTURE.md:1664`; `eulen/workspace/diagrams.py:679,723`).
- R28. The source's regular-expression Markdown renderer and LaTeX-to-HTML conversion (only the math-lifting idea is F1). Source: `frontend/app.jsx:2426-2493`, `frontend/markdown.js:1-130`, `frontend/latex-to-html.js:126-330`. Proof: our report text is parsed by markdown-it (`eulen/workspace/export/message_content.py:56`); the source renderer escapes HTML and then rewrites with regular expressions for a browser, and nothing in it maps to DOCX or WeasyPrint.
- R29. Token-based chunking with block-formula atomicity, and file-hash change detection. Source: `ingest/chunker.py:1-301` (512 tokens, 64 overlap, `config.py:293-295`; `$$…$$` placeholders), `ingest/incremental.py:1-65`, `utils/file_hash.py`, `utils/token_counter.py`. Proof: our chunks are built from parsed blocks, never span a page and carry a rectangle (`eulen/knowledge/ingestion/chunking.py:1-40`), and uploads are verified against a declared digest (`EULEN_BACKEND_ARCHITECTURE.md:521`); the source's `$$` atomicity addresses a token splitter our pipeline does not use; the source's tokenizer is `tiktoken` for "gpt-4" (`utils/token_counter.py:13`), ours is `o200k_base` (`eulen/inference/tokens.py:38`).
- R30. Output-repair sub-agent for model Markdown (headings without a space, unbalanced fences, odd dollar count). Source: `agents/formatter.py:1-85`. Proof (executed over the 981 answers of X3): 0 answers contain a heading without a space after the `#` run and 0 contain an odd number of code fences.

---

## 3. Coverage ledger

### 3.1 Legend

- Status `read`: every line read in the reading pass recorded in the row; no part of the file was skipped.
- Status `executed (X2); …; test bodies not line-read`: the test file was run in full and its per-file result is recorded; the module under test was read in full where the row names one; the test's own lines were not read. 61 test files carry this status; the two exceptions list the lines read.
- Status `structure validated (X14)`: checked by an executed structural test, not read line by line.
- Classification codes: `F1` = the finding in §1; `R#` = a rejection in §2; "reviewed; no item beyond F1 and R1-R30" = read, nothing further extracted.
- Source totals: 180 tracked files; 174 text files, 63,818 text lines; 6 PNG files (structure only). Text files read in full: every non-test file except `frontend/i18n.js` and `frontend/styles.css` (structure validated) and `LICENSE` (compared); test files executed: 61 of 61.

### 3.2 Executed runs

- X1. `git clone https://github.com/ArthurYangX/nano-NotebookLM`; HEAD `ed968a74bff81fd8dc24def0de4346bb90e1f92b`; `git ls-files` → 180 files; `git log --oneline | wc -l` → 105; `wc -l` over the 174 text files → 63,818 lines.
- X2. Source test suite, one pytest process per file (`pytest -q -p tikfix -p no:cacheprovider tests/<file>`, 240 s limit per file), Python 3.13.16, with `NANO_NLM_DISABLE_EMBED_WARMUP=1 NANO_NLM_DISABLE_MINERU_WARMUP=1 MINERU_SERVER_DISABLED=1`: 61 of 61 files exit 0; 1,187 passed, 1 skipped (`tests/test_extractors_mineru.py`), 0 failed, counted from the progress lines (the captured output carries no pytest summary line). Deviations: the `cl100k_base` vocabulary download is refused by the sandbox (HTTP 403), so `tiktoken.encoding_for_model` was replaced by `o200k_base` from `eulen/inference/tokenizer_cache` through the `tikfix` pytest plugin; a first single-process run of the whole suite did not complete and was killed, and the per-file runs replace it; the source declares Python 3.10+, the run used 3.13.16; MinerU, tectonic and a browser were not installed.
- X3. Corpus extraction: rows of `eval/thinking/runs/holdout.jsonl` (252), `layout-ab.jsonl` (217), `primary.jsonl` (622) → 981 rows whose `answer` holds at least 50 characters (489 `ar`, 492 `en`); dot-all regular expression for `\(…\)`, `\[…\]`, `$$…$$` → 306 answers with at least one span (165 `ar`, 141 `en`) and 7,923 spans (4,979 `\(`, 2,944 `\[`, 0 `$$`); the KaTeX input set also holds 1 single-dollar span, 7,924 in all. Scan of every `eval/**/*.jsonl` row, text fields of 200 or more characters, for the same expression: matches only in these three files.
- X4. For each of the 306 answers: `document_from(answer, ())` then `render_doc_docx(content, title="t", language=Language.EN, sources={}, diagrams={})`, paragraphs read back with python-docx. Results in F1 (0 of 7,923 delimited spans intact; 6,487 bodies intact without delimiters, 1,436 altered; 329 row-separator spans, 0 intact; 297 of 306 outputs hold a TeX command).
- X5. Five answers through `document_from` and `render_doc_pdf` (WeasyPrint 70.0), text extracted with pypdfium2 5.13.0; `_doc_html` inspected for `<img`. Results in F1.
- X6. `npm install katex@0.16.11` and `katex@0.19.0` into separate scratch directories; `katex.renderToString(tex, {throwOnError:true, strict:'ignore', displayMode})` over the 7,924 spans, with and without `import 'katex/contrib/mhchem'`. Results in F1. `npm view` integrity strings recorded in F1; publication times from `npm view katex time`.
- X7. Playwright chromium-1194 (`/opt/pw-browsers/chromium-1194/chrome-linux/chrome`, `--allow-file-access-from-files --no-sandbox`), page loading `katex.min.css`, `katex.min.js`, `contrib/auto-render.min.js`, `contrib/mhchem.min.js` (0.16.11) from disk, 7 spans in the source's three delimiter forms, `renderMathInElement` with `throwOnError:false`; `.katex` and `.katex-error` node counts and a full-page screenshot.
- X8. `nano_notebooklm.skills.exam_prep.check_answer` on a short-answer question whose expected answer is "The mitochondria produces ATP through oxidative phosphorylation": "the" True, "and" False, "ATP" True, "chloroplast" False, "mito" True, the full sentence True, "the mitochondria" False.
- X9. A generated 20-slide `.pptx` (python-pptx, English and Arabic text per slide) converted with `soffice --headless --norestore --nologo --nofirststartwizard --convert-to pdf` (LibreOffice 24.2.7.2): exit 0, 1.19 s, 20 PDF pages, page 3 rendered by pypdfium2 at 720x540; `du -sh /usr/lib/libreoffice` → 313M; `dpkg -l | grep -c libreoffice` → 13.
- X10. Output-repair scan over the 981 answers of X3: headings without a space after the `#` run (`^#{1,6}[^\s#]`, multiline) → 0; answers with an odd number of ``` fences → 0.
- X11. `eval/thinking/corpus.json`: 18 scenarios, 54 turns, 4 scenarios marked `grounded` carrying 8 grounded follow-up turns; each turn authored in `en` and `ar`; no retrieval-relevance label per turn; `eval/gold/v2` holds `corpus.jsonl`, `answers.jsonl`, `pairs.jsonl`.
- X12. Source function and route anchors cited in §1 and §2 located by `grep -n` over the clone (`frontend/markdown.js`, `frontend/latex-to-html.js`, `frontend/app.jsx`, `frontend/index.html`, `api/server.py` route decorators and estimator constants, `skills/exam_prep.py`, `ingest/*`, `scripts/reembed_all.py`).
- X13. Project searches (greps over the worktree at `da18230`) quoted in §1 and §2: `katex|mathjax|mathml|omml` over `eulen/**/*.py` → 0; `latex` → `eulen/workspace/bibliography.py:24-27,114` (BibTeX escaping) only; `highlight|annotation` over `eulen/` → the citation and note matches listed in R21; `libreoffice|soffice` over `*.py *.md Dockerfile* *.toml *.json` outside the evaluation directories → `EULEN_BACKEND_ARCHITECTURE.md:2897` only.
- X14. `frontend/i18n.js` loaded in Node with stub globals: 427 keys, 427 with both `zh` and `en`, 0 empty, 0 containing an Arabic character; languages present: `zh`, `en`. `frontend/styles.css`: 108,883 bytes, 747 `{` and 747 `}`, 1 `@media`, 0 `@font-face`, 33 distinct custom properties, 0 matches for `:dir(`, `[dir=`, `direction: rtl`, `unicode-bidi`.
- X15. `LICENSE` compared, whitespace-normalised, with `/usr/share/common-licenses/Apache-2.0`: 10,178 against 10,221 characters; differences at section 6 (the phrase "reasonable and customary use in" absent), section 9 (heading and final sentence read "Support" where the canonical text reads "Additional Liability"), and the appendix copyright line (filled in as "Copyright 2026 ArthurYangX (nano-NOTEBOOKLM contributors)"). No source code of nano-NotebookLM is adopted by any finding.
- X16. The six PNG files opened with Pillow: format, size and mode as listed in §3.4; contents not viewed.
- X17. `npm view katex@0.19.0 dist.integrity dist.tarball license`; `katex/LICENSE` and `package.json` read from the installed 0.19.0 package; `contrib/mhchem/mhchem.js:1-40` read; `dist/fonts` holds 60 files and no licence text for them was found in the package.

### 3.3 Unverified items

- Whether exported reports, task results and Council syntheses carry mathematics at the rate of the committed chat-turn answers: no committed corpus of those outputs contains any (X3 scan); the proof in F1 uses chat-turn answers as input to the export code.
- Whether our client renders `\(…\)` in chat: the client is outside this repository.
- Mathematics in PPTX slide text and in Writer documents and slides: the PPTX export (`eulen/workspace/export/pptx_export.py`) and the Writer export paths were not executed with math.
- A native Word equation (OMML) route for DOCX: not examined; only the picture route (existing diagram embedding, `docx_export.py:86-90`) was read.
- KaTeX rendering inside the deployed `diagram-browser` service image (Playwright 1.62.0 image with `fonts-noto-core`): not run; X7 used the sandbox's Chromium. Arabic text inside `\text{}` raises "No character metrics" warnings in X7; glyph shaping in the deployed image is unexamined.
- Licence of the 60 KaTeX font files under `dist/fonts`: no licence text for them was found in the package.
- Behaviour of any source feature that calls a language model, an embedding service or an OCR engine (chat, notes, exam prep, knowledge-graph extraction, formula surrogate, MinerU): no credentials and no MinerU runtime in the sandbox; X2 exercises the offline unit behaviour only. One MinerU test is skipped.
- The source's front end in a browser: its React/Babel pages were read, not run.
- Our retrieval harness (§10.13, `eval/gold/v2`, `eval/thinking`) with a database and embeddings: not run; R8 and R9 rest on the absence of any measurement.
- `uv sync --group ingest` in full: incomplete (torch CPU wheel host refused); the PPTX parser was exercised with individually installed docling packages at the locked versions.
- The 1.19 s LibreOffice conversion in X9 is the figure of a rerun on the sandbox host; the time of the first run was not recorded.

### 3.4 nano-NotebookLM units (every tracked file)

| Unit | Lines | Status | Classification |
|---|---:|---|---|
| `.dockerignore` | 46 | read | R24 |
| `.env.example` | 119 | read | R1, R3, R5, R10, R24 |
| `.github/ISSUE_TEMPLATE/bug_report.md` | 51 | read | R24 |
| `.github/ISSUE_TEMPLATE/config.yml` | 5 | read | R24 |
| `.github/ISSUE_TEMPLATE/feature_request.md` | 35 | read | R24 |
| `.github/workflows/clone.yml` | 91 | read | R24 |
| `.github/workflows/test.yml` | 40 | read | R24 |
| `.gitignore` | 61 | read | R24 |
| `CHANGELOG.md` | 109 | read | R24 (licence history recorded in the header) |
| `CLAUDE.md` | 284 | read | R24 |
| `CLONE.md` | 13 | read | R24 |
| `CONTRIBUTING.md` | 99 | read | R24 |
| `Dockerfile` | 49 | read | R24 |
| `LICENSE` | 201 | compared with the canonical Apache-2.0 text (X15); differs | R24 (licence comparison, X15) |
| `NOTICE` | 12 | read | R24 |
| `README.md` | 391 | read (lines 1-85 were cut at 200 characters per line in the first pass; lines 86-391 read uncut) | R24; README claims not used as proof |
| `README.zh-CN.md` | 375 | read (lines 1-99 were cut at 160 characters per line in the first pass; lines 100-375 read uncut) | R24; README claims not used as proof |
| `api/server.py` | 5400 | read | R1, R2, R3, R6, R9, R10, R11, R12, R13, R15, R16, R19 |
| `dev.sh` | 159 | read | R24 |
| `docker-compose.yml` | 19 | read | R24 |
| `docs/screenshots/README.md` | 14 | read | R24 |
| `docs/screenshots/chat-citations.png` | binary | structure read (X16): PNG 1528x1162 RGBA | R24 |
| `docs/screenshots/exam-prep.png` | binary | structure read (X16): PNG 1321x1140 RGBA | R24 |
| `docs/screenshots/hero.png` | binary | structure read (X16): PNG 2940x1658 RGBA | R24 |
| `docs/screenshots/mindmap.png` | binary | structure read (X16): PNG 1357x1178 RGBA | R24 |
| `docs/screenshots/notes.png` | binary | structure read (X16): PNG 1360x1180 RGBA | R24 |
| `docs/screenshots/upload.png` | binary | structure read (X16): PNG 2940x1664 RGBA | R24 |
| `frontend/api.js` | 492 | read | R1, R22 |
| `frontend/app.jsx` | 3783 | read | F1 (math lifting at 2463-2481), R1, R2, R10, R11, R15, R16, R19, R21, R22, R28 |
| `frontend/assistant.jsx` | 662 | read (the file holds NUL bytes in its first 8 KB; read with them removed) | R2, R9, R22 |
| `frontend/data.jsx` | 120 | read | R23 |
| `frontend/exam-prep.jsx` | 525 | read (NUL bytes removed) | R13 |
| `frontend/i18n.js` | 757 | structure validated (X14); lines 1-30 read; the 427 string pairs not line-read | R26 |
| `frontend/index.html` | 91 | read | F1 (KaTeX pin), R27 |
| `frontend/latex-to-html.js` | 478 | read | F1 (math lifting at 144-146), R15, R28 |
| `frontend/library.jsx` | 189 | read | R21 |
| `frontend/markdown.js` | 130 | read | F1, R28 |
| `frontend/mindmap.jsx` | 1237 | read | R11 |
| `frontend/notes.jsx` | 92 | read | R23 |
| `frontend/processing.jsx` | 231 | read | R19 |
| `frontend/quiz.jsx` | 88 | read | R23 |
| `frontend/reader.jsx` | 421 | read | R21 |
| `frontend/settings.jsx` | 1040 | read | R1, R2, R3 |
| `frontend/study-state.js` | 1476 | read | R11, R13, R21, R22 |
| `frontend/styles.css` | 4066 | structure validated (X14); not line-read | R26 |
| `frontend/tweaks-panel.jsx` | 420 | read | R23 |
| `huggingface_space/DEPLOY.md` | 88 | read | R24 |
| `huggingface_space/README.md` | 44 | read | R24 |
| `huggingface_space/deploy.sh` | 78 | read | R24 |
| `nano_notebooklm/__init__.py` | 3 | read | reviewed; no item beyond F1 and R1-R30 |
| `nano_notebooklm/__main__.py` | 27 | read | reviewed; no item beyond F1 and R1-R30 |
| `nano_notebooklm/agents/__init__.py` | 23 | read | R17 |
| `nano_notebooklm/agents/formatter.py` | 85 | read | R30 |
| `nano_notebooklm/agents/web_research.py` | 74 | read | R17 |
| `nano_notebooklm/ai/__init__.py` | 0 | empty file (0 lines) | empty file; no item |
| `nano_notebooklm/ai/base.py` | 122 | read | R1 |
| `nano_notebooklm/ai/claude_backend.py` | 77 | read | R1 |
| `nano_notebooklm/ai/local_backend.py` | 25 | read | R1 |
| `nano_notebooklm/ai/openai_backend.py` | 386 | read | R1 |
| `nano_notebooklm/ai/prompt_templates.py` | 817 | read | F1 context (`FORMATTING_DISCIPLINE` instructs `$…$` delimiters, lines 82-100), R2, R9, R13, R15 |
| `nano_notebooklm/ai/router.py` | 364 | read | R1 |
| `nano_notebooklm/config.py` | 655 | read | R1, R3, R5, R10, R29 |
| `nano_notebooklm/ingest/__init__.py` | 0 | empty file (0 lines) | empty file; no item |
| `nano_notebooklm/ingest/chunker.py` | 301 | read | R29 |
| `nano_notebooklm/ingest/extractors.py` | 278 | read | R4 |
| `nano_notebooklm/ingest/extractors_mineru.py` | 1307 | read | R5 |
| `nano_notebooklm/ingest/formula_surrogate.py` | 160 | read | R7 |
| `nano_notebooklm/ingest/incremental.py` | 65 | read | R29 |
| `nano_notebooklm/ingest/pptx_pdf.py` | 213 | read | R6 |
| `nano_notebooklm/kb/__init__.py` | 0 | empty file (0 lines) | empty file; no item |
| `nano_notebooklm/kb/bm25_index.py` | 101 | read | R8 |
| `nano_notebooklm/kb/graph_search.py` | 629 | read | R10 |
| `nano_notebooklm/kb/hybrid_search.py` | 68 | read | R8 |
| `nano_notebooklm/kb/schema.py` | 3 | read | reviewed; no item beyond F1 and R1-R30 |
| `nano_notebooklm/kb/store.py` | 889 | read | R3, R8, R10, R29 |
| `nano_notebooklm/kb/vector_index.py` | 263 | read | R8 |
| `nano_notebooklm/kg/__init__.py` | 0 | empty file (0 lines) | empty file; no item |
| `nano_notebooklm/kg/extractor.py` | 884 | read | R10 |
| `nano_notebooklm/kg/graph.py` | 277 | read | R10 |
| `nano_notebooklm/kg/merger.py` | 103 | read | R10 |
| `nano_notebooklm/kg/visualizer.py` | 77 | read | R10, R11 |
| `nano_notebooklm/orchestrator/__init__.py` | 0 | empty file (0 lines) | empty file; no item |
| `nano_notebooklm/orchestrator/agent_loop.py` | 428 | read | R17 |
| `nano_notebooklm/orchestrator/agent_tools.py` | 200 | read | R17 |
| `nano_notebooklm/orchestrator/checkpoint.py` | 47 | read | R17 |
| `nano_notebooklm/orchestrator/engine.py` | 85 | read | R17 |
| `nano_notebooklm/orchestrator/memory.py` | 143 | read | R18 |
| `nano_notebooklm/orchestrator/parallel.py` | 60 | read | R17 |
| `nano_notebooklm/orchestrator/router_intent.py` | 376 | read | R9, R10 (qa_skill graph path), R2 (qa_skill persona) |
| `nano_notebooklm/orchestrator/session.py` | 27 | read | R17 |
| `nano_notebooklm/orchestrator/session_log.py` | 67 | read | R18 |
| `nano_notebooklm/orchestrator/tools/__init__.py` | 33 | read | R17 |
| `nano_notebooklm/orchestrator/tools/generate_note.py` | 83 | read | R17 |
| `nano_notebooklm/orchestrator/tools/list_courses.py` | 39 | read | R17 |
| `nano_notebooklm/orchestrator/tools/read_chunk.py` | 76 | read | R17 |
| `nano_notebooklm/orchestrator/tools/search_kb.py` | 92 | read | R17 |
| `nano_notebooklm/skills/__init__.py` | 0 | empty file (0 lines) | empty file; no item |
| `nano_notebooklm/skills/base.py` | 25 | read | R17 |
| `nano_notebooklm/skills/exam_analyzer.py` | 96 | read | R12 |
| `nano_notebooklm/skills/exam_prep.py` | 1179 | read | R13, R14 |
| `nano_notebooklm/skills/latex_sanitizer.py` | 120 | read | R15, R16 |
| `nano_notebooklm/skills/mastery_tracker.py` | 110 | read | R13 |
| `nano_notebooklm/skills/note_generator.py` | 149 | read | R15, R16 |
| `nano_notebooklm/skills/notes_full_course.py` | 994 | read | R15, R16 |
| `nano_notebooklm/skills/qa_skill.py` | 1355 | read | R9, R10 (qa_skill graph path), R2 (qa_skill persona) |
| `nano_notebooklm/skills/quiz_generator.py` | 115 | read | R13 |
| `nano_notebooklm/skills/report_generator.py` | 176 | read | R15, R16 |
| `nano_notebooklm/types.py` | 157 | read | reviewed; no item beyond F1 and R1-R30 |
| `nano_notebooklm/utils/__init__.py` | 0 | empty file (0 lines) | empty file; no item |
| `nano_notebooklm/utils/file_hash.py` | 13 | read | reviewed; no item beyond F1 and R1-R30 |
| `nano_notebooklm/utils/token_counter.py` | 26 | read | R29 |
| `pyproject.toml` | 85 | read | R4, R5, R24 |
| `scripts/build_indices.py` | 29 | read | reviewed; no item beyond F1 and R1-R30 |
| `scripts/clone_count.py` | 48 | read | reviewed; no item beyond F1 and R1-R30 |
| `scripts/ingest_course.py` | 48 | read | reviewed; no item beyond F1 and R1-R30 |
| `scripts/ingest_with_mineru.py` | 93 | read | R5 |
| `scripts/reembed_all.py` | 241 | read | R3, R20 |
| `tests/__init__.py` | 0 | empty file (0 lines) | R25 |
| `tests/conftest.py` | 124 | executed as the fixtures of every run (X2); not line-read | R25 |
| `tests/test_agent_api.py` | 211 | executed (X2); 8 passed; test bodies not line-read | R17 |
| `tests/test_agent_loop.py` | 391 | executed (X2); 13 passed; test bodies not line-read | R17 |
| `tests/test_agent_loop_strict.py` | 490 | executed (X2); 20 passed; test bodies not line-read | R17 |
| `tests/test_agent_tool_handlers.py` | 243 | executed (X2); 19 passed; test bodies not line-read | R17 |
| `tests/test_agent_tools.py` | 161 | executed (X2); 9 passed; test bodies not line-read | R17 |
| `tests/test_agent_tools_strict.py` | 470 | executed (X2); 41 passed; test bodies not line-read | R17 |
| `tests/test_agents.py` | 69 | executed (X2); 4 passed; test bodies not line-read | R17 |
| `tests/test_api_security.py` | 479 | executed (X2); 41 passed; test bodies not line-read | R25 |
| `tests/test_api_smoke.py` | 425 | executed (X2); 42 passed; test bodies not line-read | R25 |
| `tests/test_assistant_wiring.py` | 374 | executed (X2); 22 passed; test bodies not line-read | R22, R25 |
| `tests/test_chat_history.py` | 540 | executed (X2); 21 passed; test bodies not line-read | R9, R25 |
| `tests/test_chunker.py` | 237 | executed (X2); 15 passed; test bodies not line-read | R29 |
| `tests/test_chunker_strict.py` | 305 | executed (X2); 21 passed; test bodies not line-read | R29 |
| `tests/test_chunks_endpoint.py` | 187 | executed (X2); 8 passed; test bodies not line-read | R21, R25 |
| `tests/test_collect_files_dedup.py` | 71 | executed (X2); 5 passed; test bodies not line-read | R25 |
| `tests/test_embedding_preset.py` | 429 | executed (X2); 18 passed; test bodies not line-read | R3 |
| `tests/test_eta_estimator.py` | 124 | executed (X2); 5 passed; lines 1-60 read | R19 |
| `tests/test_exam_prep.py` | 979 | executed (X2); 41 passed; test bodies not line-read | R13, R14 |
| `tests/test_extractors_mineru.py` | 429 | executed (X2); 27 passed, 1 skipped; test bodies not line-read | R5 |
| `tests/test_extractors_mineru_server.py` | 921 | executed (X2); 49 passed; test bodies not line-read | R5 |
| `tests/test_fix_all_v4.py` | 631 | executed (X2); 39 passed; test bodies not line-read | R25 |
| `tests/test_frontend_helpers.py` | 1646 | executed (X2); 69 passed; lines 1-40 read | R21, R22, R28 |
| `tests/test_graph_search.py` | 678 | executed (X2); 15 passed; test bodies not line-read | R10 |
| `tests/test_kb_search_strict.py` | 372 | executed (X2); 38 passed; test bodies not line-read | R8 |
| `tests/test_kg_extractor.py` | 545 | executed (X2); 14 passed; test bodies not line-read | R10 |
| `tests/test_kg_stage_b_sampling.py` | 96 | executed (X2); 6 passed; test bodies not line-read | R10 |
| `tests/test_latex_sanitizer.py` | 254 | executed (X2); 48 passed; test bodies not line-read | R15 |
| `tests/test_mindmap_edit.py` | 567 | executed (X2); 24 passed; test bodies not line-read | R11 |
| `tests/test_mindmap_force_layout.py` | 199 | executed (X2); 9 passed; test bodies not line-read | R11 |
| `tests/test_mindmap_layout.py` | 252 | executed (X2); 6 passed; test bodies not line-read | R11 |
| `tests/test_mindmap_learning_order.py` | 536 | executed (X2); 18 passed; test bodies not line-read | R11 |
| `tests/test_mindmap_payload.py` | 177 | executed (X2); 7 passed; test bodies not line-read | R11 |
| `tests/test_note_latex_output.py` | 161 | executed (X2); 10 passed; test bodies not line-read | R15 |
| `tests/test_notes_full_course.py` | 924 | executed (X2); 31 passed; test bodies not line-read | R15, R16 |
| `tests/test_notes_full_course_cache.py` | 622 | executed (X2); 25 passed; test bodies not line-read | R15, R16 |
| `tests/test_notes_pdf_export.py` | 301 | executed (X2); 13 passed; test bodies not line-read | R15 |
| `tests/test_persona.py` | 305 | executed (X2); 24 passed; test bodies not line-read | R2 |
| `tests/test_pptx_pdf.py` | 193 | executed (X2); 13 passed; test bodies not line-read | R6 |
| `tests/test_pptx_via_mineru_sidecar.py` | 518 | executed (X2); 9 passed; test bodies not line-read | R6 |
| `tests/test_profanity_routing.py` | 63 | executed (X2); 7 passed; test bodies not line-read | R9 |
| `tests/test_providers_api.py` | 605 | executed (X2); 24 passed; test bodies not line-read | R1 |
| `tests/test_providers_walkthrough.py` | 427 | executed (X2); 1 passed; test bodies not line-read | R1 |
| `tests/test_qa_supplementation_policy.py` | 128 | executed (X2); 9 passed; test bodies not line-read | R9 |
| `tests/test_r4_2_fix_all_v1.py` | 328 | executed (X2); 13 passed; test bodies not line-read | R25 |
| `tests/test_r4_3_fix_all_v1.py` | 232 | executed (X2); 10 passed; test bodies not line-read | R25 |
| `tests/test_r4_4_fix_all_v1.py` | 357 | executed (X2); 12 passed; test bodies not line-read | R25 |
| `tests/test_r4_4_fix_all_v2.py` | 353 | executed (X2); 16 passed; test bodies not line-read | R25 |
| `tests/test_r4_4_fix_all_v3.py` | 890 | executed (X2); 19 passed; test bodies not line-read | R25 |
| `tests/test_r5_1_chapter_roots.py` | 445 | executed (X2); 11 passed; test bodies not line-read | R25 |
| `tests/test_r5_1_fix_all_v1.py` | 527 | executed (X2); 15 passed; test bodies not line-read | R25 |
| `tests/test_router_dynamic.py` | 416 | executed (X2); 16 passed; test bodies not line-read | R9 |
| `tests/test_router_intent.py` | 1171 | executed (X2); 74 passed; test bodies not line-read | R9 |
| `tests/test_router_intent_strict.py` | 400 | executed (X2); 62 passed; test bodies not line-read | R9 |
| `tests/test_search.py` | 153 | executed (X2); 11 passed; test bodies not line-read | R8 |
| `tests/test_session_log.py` | 38 | executed (X2); 2 passed; test bodies not line-read | R18 |
| `tests/test_streaming_api.py` | 159 | executed (X2); 5 passed; test bodies not line-read | R22, R25 |
| `tests/test_styles_cjk.py` | 43 | executed (X2); 2 passed; test bodies not line-read | R26 |
| `tests/test_styles_reader_body.py` | 98 | executed (X2); 2 passed; test bodies not line-read | R26 |
| `tests/test_upload_task.py` | 717 | executed (X2); 11 passed; test bodies not line-read | R19 |
| `tests/test_upload_truthful_stages_v1.py` | 185 | executed (X2); 5 passed; test bodies not line-read | R19 |
| `tests/test_user_lang.py` | 275 | executed (X2); 13 passed; test bodies not line-read | R22, R25 |

### 3.5 Eulen units examined

- Governing documents: `CLAUDE.md` (read in full); `EULEN_BACKEND_ARCHITECTURE.md` (lines 60-110 by grep context, 188, 277, 467-521, 871-925, 1172-1176, 1410-1440, 1542-1675, 1843-1850, 2123, 2222-2232, 2496-2572, 2740, 2894-2900, 3104, 3230-3234, 3394-3399, 3403-3470, 3548-3566); `EULEN_UX_BLUEPRINT.md` (60-100, 1295-1372); `AIMWARE_CONCEPT.md:152` (by grep); `EULEN_BLUEPRINT_AUDIT.md:155,160-200`; `EULEN_VOICE.md:60-80` (read) and the headings and greps of the rest; the report format and file-name convention of `numbat/NUMBAT_EVALUATION.md`, `prism/turbovec.md` and `quarry/qm.md` (headings and first lines only).
- Export: `eulen/workspace/export/message_content.py` (1-150), `docx_export.py` (full), `pdf_export.py` (100-230), `pptx_export.py` (grep only), `eulen/workspace/writer_content.py` (55-70, 115-135), `eulen/workspace/jobs.py` (1040-1100 and greps), `eulen/workspace/diagrams.py` (1-100, the declaration list of the whole file, `MERMAID_VERSION` and `mermaid_script` and `MermaidRenderer` by grep), `eulen/workspace/assets/` (listing, `MERMAID_LICENSE` header, `mermaid.min.js` grep for `katex`).
- Cards and quizzes: `eulen/workspace/cards.py` (1-439), `eulen/workspace/card_generation.py` (1-431).
- Retrieval and chat: `eulen/knowledge/ranking.py` (371-500 by excerpt, 625-650), `library.py` (440-480, 700-780), `routing.py` (80-135, 225-270, 380-470), `retrieval.py` (1-243), `sources.py` (330-365), `text.py` (greps with context at 6, 38, 129-177), `reembed.py` (1-40), `eulen/chat/turn.py` (745-760, 884-962 and greps), `eulen/chat/service.py` (929-970), `eulen/chat/router.py` (225-330), `eulen/chat/schemas.py` (greps).
- Ingestion: `eulen/knowledge/ingestion/structural.py` (286-336, grep context at 637-650), `pages.py` (1-120), `pipeline.py` (398-560 and greps), `jobs.py` (40-80), `chunking.py` (1-40, 200-339), `azure_ocr.py` (greps).
- Inference, jobs and agents: `eulen/inference/client.py` (684-745, 985-1040), `admission.py` (1-40), `eulen/worker.py` (200-234, 286-330), `eulen/knowledge/external/throttle.py` (146-175), `boundary.py` (1-30), `eulen/agent/toolloop.py` (1-60), `eulen/workspace/models.py` (121-139, 778-800).
- Evaluation data: `eval/thinking/corpus.json` (structure and scenario counts), `eval/thinking/runs/{holdout,layout-ab,primary}.jsonl` (every row, fields `answer`, `language`, `retrieved_contexts`), `eval/gold/` (listing, README head, `v2/corpus.jsonl` statistics), `eval/ocr/README.md` (36-42), `eval/launch/` (listing, `aux_*.json` structure, `load_test_256k/responses.jsonl` finish reasons), `eval/layout/run.json` (structure), `eval/stop/validation/evidence/*.jsonl` (structure).
- Dependency state: `pyproject.toml` (1-90 and the dependency-group tables by grep), `uv.lock` (version lookups for the packages named in the header).

