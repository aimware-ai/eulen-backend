# Group 1 — `LLMQuant/quant-mind` & `deepseek-ai/deepseek-harness`

Deep technical due-diligence for Eulen's architecture. Research-only; no code was
written and nothing outside this file was modified.

**Method.** Both repositories were cloned locally and read as source, not
summarized from their landing pages. `quant-mind` was cloned in full
(`git clone --depth 1`); `deepseek-harness` was cloned blobless
(`--depth 1 --filter=blob:none`, 7,807 tracked files, two `.i18n.yaml` files
failed checkout on Windows for path length — neither is load-bearing). Every
file path, class name, config default, and prompt string quoted below was read
from the checkout. Package-landscape facts were pulled from the PyPI JSON API.

**Evidence labels.** `[VERIFIED]` = read in the checkout or fetched from an
authoritative API. `[INFERRED]` = extrapolated from what was read.
`[SPECULATIVE]` = judgment call not grounded in a specific artifact.

**Open-item discipline.** Where a finding touches one of Eulen's `[OPEN]`
questions (provider/model permanence, context-window ceiling, textbook copyright
exposure, attachment-type allowlist, Arabic academic source gap), it is flagged
as *touching* that question and deliberately left unresolved.

---

## 0. Existence check — both repositories are real

| | `LLMQuant/quant-mind` | `deepseek-ai/deepseek-harness` |
|---|---|---|
| Exists / public | Yes | Yes |
| Default branch | `master` | `master` |
| Created | 2025-03-14 | **2026-08-13** |
| Last push (at research time) | 2026-08-15 | 2026-08-19 |
| Stars / forks | 2,593 / 443 | **167,869 / 17,942** |
| Primary language | Python | TypeScript |
| License | MIT | MIT |
| Description | "an agent-native knowledge extraction and retrieval framework for quantitative finance" | "DeepSeek Harness: Everything is a Plugin." |
| Homepage | `llmquantdata.com` | `deepseek.com/harness` |
| Topics | agent, context-engineering, harness-engineering, knowledge, llm, pipeline, quantitative-finance, workflow | ai-agents, cordis, dsh, dsh-plugin |
| Repo size | 16 MB | 118 MB |

`[VERIFIED]` — `https://api.github.com/repos/{owner}/{repo}`.

Two facts worth flagging to the synthesizing agent:

1. **`deepseek-harness` is six days old** at the time of this research and is
   explicitly labelled a *developer preview* with "THERE WILL BE
   COMPATIBILITY-BREAKING CHANGES" in `README.md`. Its ~168k stars are a launch
   spike, not a maturity signal. Any recommendation to *depend* on it must carry
   that caveat; recommendations to *learn from* it do not.
2. **`quant-mind` is not primarily a quant-finance tool** in the reusable sense.
   The name is accurate about its target domain, but the finance-specific
   surface is thin (a PR Newswire scraper, and three knowledge shapes:
   `Earnings`, `Factor`, `Thesis`). The substance — page-aware PDF ingestion,
   deterministic outline/front-matter detection, citation-verified map-reduce
   summarization, structure-tree agentic retrieval — is domain-neutral academic
   document engineering. This makes it far more relevant to Eulen's book library
   than the name suggests. `[VERIFIED]` by reading `quantmind/` in full.

---

## 1. Repo 1: `LLMQuant/quant-mind`

### 1.1 What it actually is

An importable Python package (`quantmind`, version `0.2.0`, `requires-python
>=3.10`) plus a deliberately "agent-native" repository harness. Its own thesis,
stated in `README.md`:

> "Don't import it. Open it." … "The bet: **a weak model in a good harness beats
> a strong model running bare.**"

The package refines raw sources (papers, news, filings) into *typed, cited,
timestamped* knowledge artifacts, then serves retrieval over them. Accepted to
the NeurIPS 2025 GenAI in Finance workshop (`arXiv:2509.21507`). A hosted
product, LLMQuant Data, imports it one-way. `[VERIFIED]` — `README.md`.

### 1.2 Verified architecture

Layered, with import boundaries enforced in CI by `import-linter`
(`pyproject.toml` `[project.optional-dependencies] dev`, run via
`scripts/verify.sh`):

```
preprocess/   fetch (arxiv, doi, http, local, rss) → format (pdf, html) → clean
   ↓          deterministic, no model in the loop
flows/        PaperFlow, collect_news, batch_run, _paper_summary (map-reduce)
   ↓          config-driven; one immutable cfg bound per flow instance
knowledge/    Paper, News, Earnings, Factor, Thesis; _tree, _graph, _flatten
   ↓          self-contained artifacts: own text + as_of + source ref
rag/          chunking + BM25 (LlamaIndex)
library/      SQLite persistence + embedding index + LlamaIndex retriever
mind/         AgenticRetriever — reasoning-based, not similarity-based
utils/        structured_output, usage, logger
```

Runtime dependencies `[VERIFIED]` from `pyproject.toml`: `arxiv`, `pyyaml`,
`openai>=1.68.2`, `openai-agents>=0.14`, `pillow`, `pydantic>=2`,
`pymupdf>=1.23`, `httpx[socks]`, `litellm>=1.74`, `liteparse>=2.6,<3`,
`llama-index-core>=0.14,<0.15`, `llama-index-retrievers-bm25>=0.6,<0.7`,
`jinja2`, `trafilatura>=1.10`. Optional `full` extra adds `marker-pdf`,
`beautifulsoup4`, `sentence-transformers`. Note `[[tool.uv.index]]` defaults to
the Tsinghua PyPI mirror — a detail to override in any CI outside China.

Line counts of the load-bearing modules `[VERIFIED]`: `knowledge/paper.py`
(1,261), `library/_internal/sqlite_store.py` (2,099), `flows/paper/__init__.py`
(572), `library/local.py` (533), `mind/retrieval.py` (408),
`flows/_paper_summary.py` (339), `utils/usage.py` (318), `knowledge/_tree.py`
(215), `preprocess/outline.py` (192), `preprocess/format/pdf.py` (184),
`rag/document.py` (165), `utils/structured_output.py` (124),
`preprocess/clean.py` (89).

### 1.3 Standalone value extraction — the components worth taking

#### (a) Page-aware PDF parsing with per-block provenance
**File:** `quantmind/preprocess/format/pdf.py` `[VERIFIED]`

`parse_pdf(pdf_bytes, artifact_dir=...) -> ParsedDocument`. The frozen
dataclasses are the whole point:

- `TextBlock(text, page_number, bbox: BoundingBox, font_name, font_size, confidence)`
- `ParsedPage(page_number, width, height, text, blocks, screenshot_path, image_paths)`
- `ParsedDocument(source_hash, parser_name, parser_version, cleanup_version, pages)`

`source_hash` is `hashlib.sha256(pdf_bytes).hexdigest()`; `parser_version` comes
from `importlib.metadata.version("liteparse")`; `cleanup_version` is a hand-bumped
string (`"1"`). Parsing runs through `asyncio.to_thread`. It **raises
`PdfParseError` on a non-contiguous physical page sequence** rather than silently
accepting a gap.

Backend is `LiteParse(ocr_enabled=False, image_mode="embed", quiet=True)` —
OCR exists in the parser but is switched off here because arXiv PDFs carry a
text layer. `TextBlock.confidence` is the OCR-confidence field, plumbed through
but unused on this path.

#### (b) Deterministic outline / front-matter / running-header detection
**File:** `quantmind/preprocess/outline.py` `[VERIFIED]`

`extract_outline_signals(document) -> OutlineSignals(table_of_contents_pages,
headings, printed_page_offset)`. Zero model calls. The heuristics, exactly as
implemented:

- `_body_font_size` — median font size across blocks with `len(text.strip()) >= 20`.
- `_repeated_header_text` — text in the top 12 % of the page (`block.bbox.y0 >
  page.height * 0.12` is the *skip* condition) appearing on `>= 2` pages **and**
  on at least half the document (`len(pages) * 2 >= len(document.pages)`).
- `_heading_candidate` — accepts a block if it matches
  `^(\d+(?:\.\d+)*)[.)]?\s+\S`, **or** is "prominent" (`font_size >= body_size +
  1.5`), **or** is uppercase with `<= 12` words; rejects text `> 120` chars or
  matching a repeated header. `level_hint` = dot count + 1 for numbered
  headings, else 1 if `font_size >= body_size + 4` else 2.
- `_is_table_of_contents` — page title in `{"contents", "table of contents"}`
  **and** `>= 2` lines matching `^.{2,}?\.{2,}\s*\d+\s*$` (the dot-leader entry).
- `_printed_page_offset` — scans blocks in the bottom 20 % (`bbox.y0 >=
  page.height * 0.8`) for a standalone Arabic or Roman numeral
  (`^\s*(\d{1,4}|[ivxlcdm]{1,8})\s*$`), computes `physical - printed` per page,
  and returns the modal offset **only if it occurs `>= 2` times**. Roman numerals
  are parsed by a hand-rolled reverse-scan subtractive decoder.

#### (c) Conservative text cleaning
**File:** `quantmind/preprocess/clean.py` `[VERIFIED]`

Three pure `str -> str` functions, composable in any order:
`normalize_unicode` (NFKC → a 13-entry `_LIGATURE_MAP` covering `ﬀ ﬁ ﬂ ﬃ ﬄ`,
smart quotes, en/em dash, ellipsis, NBSP → control-char strip), then
`collapse_whitespace` (horizontal WS collapsed, `\n{3,}` → `\n\n`, per-line
rstrip), then `dedupe_lines` (drops *consecutive* duplicate lines, comparison
whitespace-insensitive — kills repeated page banners without touching prose).
The module comment is explicit that it "doesn't strip diacritics" — a
deliberate conservatism that matters directly for Arabic.

#### (d) Chunking that carries visual coordinates into the index
**File:** `quantmind/rag/document.py` `[VERIFIED]`

`chunk_parsed_document(document, config=SentenceSplitterConfig(chunk_size=512,
chunk_overlap=64))`. One LlamaIndex `Document` per **page**
(`id_=f"{source_hash}:page:{page_number}"`), split with `SentenceSplitter`. The
resulting `ParsedChunk` carries `chunk_id` (sha256 of
`source_hash:page:start_char:end_char:text`), `page_number`, `start_char`,
`end_char`, **`block_boxes: tuple[BoundingBox, ...]`**, `screenshot_path`,
`image_paths`.

Two details worth stealing verbatim: `excluded_embed_metadata_keys=["block_boxes",
"screenshot_path", "image_paths"]` and `excluded_llm_metadata_keys=["block_boxes"]`
— i.e. visual metadata rides with the chunk for the UI but is explicitly kept
out of the embedding input and out of the model's context. `retrieve_parsed_document`
uses `BM25Retriever.from_defaults(nodes, similarity_top_k=min(top_k, len(nodes)))`.

#### (e) Citation-verified map-reduce summarization
**File:** `quantmind/flows/_paper_summary.py` `[VERIFIED]`,
`_ORCHESTRATION_VERSION = "map-reduce-v1"`

Fan-out: one `Agent(name="paper_chunk_researcher", instructions=_RESEARCH_INSTRUCTIONS,
output_type=PaperResearchDraft)` per chunk group, gated by
`asyncio.Semaphore(cfg.summary_concurrency)`, gathered with `asyncio.gather`.
Reduce: one `Agent(name="paper_summary_reducer", output_type=PaperSummaryDraft)`
under `asyncio.wait_for(..., timeout=cfg.timeout_seconds)`.

The prompt discipline (quoted verbatim from `_RESEARCH_INSTRUCTIONS`):

> "Analyze only the supplied chunk range. … Classify every finding as context,
> contribution, method, result, or limitation and support it with a chunk index
> and physical page drawn from the supplied chunks. **When you quote, copy an
> exact contiguous substring from the chunk text; otherwise leave the quote
> null.**"

and from `_SUMMARY_INSTRUCTIONS`:

> "Set a citation quote to null unless it is copied verbatim from a research
> finding's quote for that same chunk. **Never invent chunk indices, pages, or
> quotations.**"

Critically, the prompt is *not* trusted. `_validate_research_draft`
(lines 193–210) enforces it in code and raises `ValueError` on violation:

```python
if citation.chunk_index not in allowed:      # cites outside its own group
if citation.page_number not in pages:        # page not in the chunk's source_spans
if finding.quote is not None and finding.quote not in chunk.text:   # quote not a literal substring
```

`_summary_model_settings` clamps output with
`max_tokens=min(configured, cfg.max_summary_output_tokens)`.

#### (f) Structure-tree agentic retrieval (progressive disclosure)
**File:** `quantmind/mind/retrieval.py` (408 lines) `[VERIFIED]`

`AgenticRetriever(cfg: RetrievalCfg).retrieve(tree, question, seed_node_ids=None)`.
The agent is given two tools — `get_document_structure()` and
`get_node_content(node_ids)` — over a `StructureTree`. `_serialize_structure`
sends only `{node_id, parent_id, position, title, summary, is_leaf,
children_ids, seeded}` per node, under a **character budget of
`token_budget * 4`**, degrading in two stages: first truncate `summary` to 80
chars, then drop the node and set `"truncated": true`. `RetrievalCfg` defaults
(`quantmind/configs/retrieval.py`): `max_turns=20`,
`structure_token_budget=8_000`, `max_evidence_nodes=8`,
`max_nodes_per_tool_call=8`.

The instruction block is short and does two things Eulen will need:

> "Return the UUIDs of the smallest sufficient evidence nodes, not an answer.
> **Never invent an ID.** … Seed nodes are hints only" … "You MUST call
> get_document_structure before selecting evidence. Call get_node_content for
> every node you select … Never return a request envelope, model metadata, or a
> natural-language answer as the final output."

`_node_text` guarantees non-empty evidence: a leaf returns its own `content`, an
internal node returns the reading-order concatenation of its descendant leaves.
The module docstring is explicit that this is *not* a merge with vector search —
"a future hybrid path composes the two (a semantic shortlist seeding this
reasoning pass) rather than merging them."

#### (g) The DeepSeek structured-output fallback
**File:** `quantmind/utils/structured_output.py` (124 lines) `[VERIFIED]` —
**the single most immediately actionable file in this repo for Eulen.**

Its docstring names Eulen's exact provider:

> "setting `output_type=` makes the Agents SDK send a strict
> `response_format={"type": "json_schema"}`, **which some LiteLLM-routed
> providers (DeepSeek, ...) reject outright at request time.** When that happens
> the helper re-runs the same call once in JSON-object mode — no `output_type`,
> the schema pinned into the instructions, `response_format={"type":
> "json_object"}` — and validates the raw output locally."

Implementation: `run_structured(output_type, build_agent, run)` tries strict
mode; on `openai.BadRequestError` it checks `_rejects_json_schema(exc)` against
the marker list `("response_format", "response format", "json_schema", "json
schema", "structured output")` and **re-raises unrelated 400s unchanged** rather
than masking them. The fallback path appends
`json_object_instructions(instructions, output_type)` — which inlines
`output_type.model_json_schema()` as a fenced JSON block with "return ONLY one
JSON object with no prose or Markdown fences" and a UUID-canonicalization note —
and forces `extra_body["response_format"] = {"type": "json_object"}` via
`json_object_model_settings`. `_validate` runs `model_validate_json` after
`_strip_json_fence` strips one optional markdown fence.

Caveat: this is `[VERIFIED]` as *quant-mind's asserted and handled behaviour*.
Whether the current DeepSeek-official endpoint or a DeepInfra-served
DeepSeek-V4-Flash still rejects `json_schema` is `[INFERRED]` at best — routes
differ and this must be probed empirically before Eulen relies on either branch.

#### (h) Zero-instrumentation usage accounting
**File:** `quantmind/utils/usage.py` (318 lines) `[VERIFIED]`

`with usage_scope("quantmind.paper") as run:` opens one Agents-SDK `trace`, adds
a local `TracingProcessor` via `add_trace_processor` (explicitly "never replaces
the SDK's processors"), and on exit aggregates that trace's spans into
`RunUsage(input_tokens, output_tokens, total_tokens, requests, wall_seconds,
busy_seconds, steps)`. Two implementation details are the value:

- Only `span_data.type in {"generation", "response"}` is summed —
  `_MODEL_SPAN_TYPES`. The comment states why: "`task` / `turn` spans also
  expose `usage` but aggregate their children, so summing them would
  double-count."
- `wall_seconds` (last end − first start) vs `busy_seconds` (sum of per-step
  durations). Their **gap is the measured fan-out overlap — "the signal for
  tuning concurrency."**

The module is disciplined about scope: "This is observation only: it reads usage
after the fact and never inspects it to cap, price, or steer a run."

### 1.4 Applicability to Eulen, by subsystem

Only subsystems where real relevance was found are listed.

#### Document processing / indexing / reading — **highest relevance in this repo**

Eulen's book-library pipeline (physical acquisition → in-house scanning → OCR →
cleaning → chunking/filtering that discards front matter, indices, boilerplate →
index ingestion) is, step for step, what `preprocess/format/pdf.py` +
`preprocess/outline.py` + `preprocess/clean.py` + `rag/document.py` implement —
minus the OCR stage, and for born-digital rather than scanned PDFs.

| Eulen pipeline stage | quant-mind artifact | Fit |
|---|---|---|
| Scanning → page-aware parse | `parse_pdf` / `ParsedDocument` / `ParsedPage` | Direct; swap `ocr_enabled=False` → `True`, or swap `liteparse` for a scan-grade OCR backend |
| OCR quality gating | `TextBlock.confidence` (plumbed, unused) | The hook exists; the *policy* does not |
| Text cleaning | `normalize_unicode` / `collapse_whitespace` / `dedupe_lines` | Direct for Latin; **must be re-derived for Arabic** (see §1.6) |
| Discard front matter / indices / boilerplate | `extract_outline_signals`: `table_of_contents_pages`, `_repeated_header_text`, `_STANDALONE_PAGE` | Direct — this is the exact filter Eulen's blueprint describes in prose but does not specify |
| Chunking | `chunk_parsed_document`, 512/64 | Direct starting point |
| Retrieval-index ingestion | `ParsedChunk` with `block_boxes` + `screenshot_path` | Direct, and strictly better than a text-only chunk (see Citation below) |

**Recommendation: integrate directly as code**, MIT-licensed, for
`outline.py` and `clean.py` (self-contained pure functions, ~280 lines
combined, zero heavy deps beyond `re`/`unicodedata`/`statistics`). Adapt
`pdf.py`/`document.py` as *shape* rather than lifting them, because Eulen's OCR
backend choice will differ.
**Effort:** low (1–3 days to port and re-test).
**Impact:** high — it removes an unspecified stage from Eulen's plan.
**Cost-efficiency:** excellent — pure deterministic code, zero inference cost,
and it *reduces* token spend by keeping TOC pages and running headers out of the
index entirely.

#### Retrieval

Two distinct, composable ideas:

1. **Structure-tree progressive disclosure** (`mind/retrieval.py`). For a
   500-page textbook, exposing the chapter/section skeleton (titles + summaries,
   budgeted to ~8K tokens) and letting the model open only the nodes it needs is
   dramatically cheaper than stuffing top-*k* chunks, and it produces better
   citations because the model has selected a *node*, not been handed a
   similarity ranking. This maps onto Eulen's three-silo design as a *second
   stage*: silo selection (university+major → major → global) narrows to a book
   set; structure-tree traversal picks the passages inside it.
2. **`excluded_embed_metadata_keys` / `excluded_llm_metadata_keys`.** A trivial
   but real discipline: decide per metadata key whether it reaches the
   embedder, the model, both, or neither. Eulen's chunks will carry university,
   major, edition, ISBN, page, bbox — most of which should reach neither.

**Recommendation: adapt as an idea, then test experimentally** (A/B
structure-tree traversal against flat top-*k* on a real scanned textbook, scored
on citation precision and tokens-per-answer).
**Effort:** medium. **Impact:** high. **Cost-efficiency:** high — this is
precisely the "better results at equal-or-fewer tokens" framing.

#### Citation & grounding UX — a materially stronger version of Eulen's spec

Eulen's blueprint §6.2 requires "the passage, not just a title." quant-mind's
`ParsedChunk` carries `page_number` + `block_boxes` + `screenshot_path`, which
enables a strictly stronger artifact for a scanned textbook: **the highlighted
region on the actual page image**. A student verifying a claim against a book
they own can match it visually in one glance. Nothing in Eulen's current
blueprint anticipates this.

Paired with `_printed_page_offset`, the citation reads *"Chapter 7, p. 214"* —
the number printed in the book — instead of *"PDF page 231."* For a student
cross-checking a physical copy, that difference is the entire feature.

**Recommendation: adapt as an idea, high priority.**
**Effort:** low on the backend (persist `page_number`, `block_boxes`,
`printed_page_offset`, screenshot object key alongside each chunk); medium on
the frontend renderer.
**Impact:** very high — it upgrades the product's most load-bearing UX pattern.
**Cost-efficiency:** excellent — zero additional inference cost; it is metadata
already produced by the parse stage.

#### Deep Research

`_paper_summary.py` is a complete, working, *cost-bounded* deep-research
primitive: bounded-scope workers with a semaphore, a reducer with a hard
timeout, an output-token clamp, and — most importantly — **deterministic
post-hoc verification that every quote is a literal substring of its cited
chunk and every page is within that chunk's source spans**. Eulen's Deep
Research is the same shape at a different granularity (sources instead of chunk
groups).

The `_ORCHESTRATION_VERSION = "map-reduce-v1"` constant is a small but good
habit: the orchestration policy is versioned alongside the artifact, so a
regression in answer quality can be attributed to an orchestration change.

**Recommendation: adapt the shape; integrate `_validate_research_draft`'s
substring/page check directly as a concept.**
**Effort:** low for the validator, medium for the orchestration.
**Impact:** very high — a quote that fails a substring check is a hallucinated
citation caught *before* the student sees it, which is the difference between
Eulen's grounding claim being a promise and being a guarantee.
**Cost-efficiency:** excellent — the check is `str.__contains__`, free.

#### Model performance (prompt/harness-level, no fine-tuning)

`utils/structured_output.py` is the direct hit. Eulen has at least four places
that need reliable structured output from DeepSeek with no fine-tuning: the
grounding-need router, the Deep Research escalation threshold, the memory
ADD/UPDATE/DELETE/NOOP lifecycle, and Council's cross-review pass. The
try-strict-then-fall-back-to-`json_object`-with-inlined-schema-and-local-Pydantic-validation
pattern is the production-grade answer, and it fails *loud* on unrelated 400s.

**Recommendation: integrate directly as code (port the ~120 lines).**
**Effort:** trivial. **Impact:** high. **Cost-efficiency:** high — one wasted
request on first contact with a provider that rejects `json_schema`, then a
cached-mode decision.

#### Infrastructure

`usage_scope` shows how to get per-run token/latency/step accounting **for free**
from an existing tracing layer instead of hand-rolling a parallel meter, plus
the `wall_seconds` vs `busy_seconds` concurrency signal. Eulen's credit system
(1 credit ≈ 1 Low-reasoning message; 5h/5d rolling windows) needs exactly this
telemetry, and Council/Deep Research fan-out needs exactly that overlap signal
to size its semaphore.

**Recommendation: adapt as an idea** — Eulen is FastAPI + Postgres + Tinybird,
not the OpenAI Agents SDK, so the mechanism transfers, not the code. The
"only sum leaf spans, never aggregate spans" rule is the transferable part and
is a very easy double-counting bug to ship.
**Effort:** low. **Impact:** medium-high (billing correctness).
**Cost-efficiency:** high.

#### Council — partial relevance only

The fan-out/reduce skeleton is right, but quant-mind's fan-out is a *partition*
(each worker sees a disjoint chunk range), whereas Council is a *replication*
(N panelists see the same question with different framings) plus a cross-review
round quant-mind has no analogue for. Take the semaphore + `asyncio.gather` +
timeout + output-clamp scaffolding; the interesting Council-specific finding is
in Repo 2 (§2.5).

### 1.5 Non-obvious / transferable ideas

1. **Reproducibility as a first-class field on the artifact.** `ParsedDocument`
   carries `source_hash` + `parser_name` + `parser_version` + `cleanup_version`.
   For Eulen's book library this is not optional bookkeeping — it is the only
   way to answer "which of the 40,000 indexed chunks need re-ingesting after we
   upgrade the OCR engine?" without re-scanning everything. `[VERIFIED]`
2. **The `magic` layer** (`quantmind/magic.py`, `resolve_magic_input(text,
   target_flow=...)`) resolves free-form natural language into `(input, cfg)`
   for a chosen flow. That is exactly the shape of Eulen's routing/classification
   step: not "which tool", but "what typed config does this utterance imply."
   `[VERIFIED]` — README example + `quantmind/magic.py` exists.
3. **Fail loud on structural violations, not just semantic ones.**
   `PdfParseError("LiteParse returned a non-contiguous physical page sequence")`
   is a hard raise. A textbook scan with a missing page is a data-quality
   incident that must surface at ingest time, not as a bad citation six months
   later. `[VERIFIED]`
4. **Cleaning that explicitly refuses to over-normalize.** "we don't strip
   diacritics" is a one-line comment with large consequences for Arabic.
   `[VERIFIED]`
5. **Bind config once, immutably, per flow instance.** `AgenticRetriever.__init__`
   does `cfg.model_copy(deep=True)` "so a batch of queries runs under one fixed
   setting (reproducibility)." For Eulen this is the discipline that keeps a
   user's mid-session reasoning-temperature change from silently splitting a
   Council run across two settings. `[VERIFIED]`
6. **Harness engineering as a *development* methodology.**
   `contexts/dev/harness-engineering.md` lays out a three-layer enforcement
   model (CI required check = the only universal floor; local git hooks =
   DX; agent `PreToolUse` hooks = agent legibility, "never the floor") with a
   canonical-source table so one rule has exactly one file. Also relevant:
   `quantmind-bench` is *paired trials on the same model and task set*, bare
   checkout vs harnessed checkout, reporting cost-to-green / pass@1 / pass^k /
   wall-clock. **The README is explicit that no numbers are published and the
   protocol is in design** — do not cite it as evidence for anything.
   `[VERIFIED]`

### 1.6 Blind spots in Eulen's current design that this repo exposes

1. **No OCR-confidence gate is specified.** `TextBlock.confidence` exists in
   quant-mind precisely because a parser can report it. Eulen's blueprint
   describes "OCR → text cleaning" with no policy for what happens to a block
   the OCR engine is 40 % confident about. Options range from drop, to index but
   never quote verbatim, to index and flag in the citation UI. This is unspecified
   and it interacts directly with the grounding guarantee: a verbatim quote
   pulled from low-confidence OCR is a *fabricated* quote presented as
   authoritative. `[INFERRED]` — gap identified by comparing `pdf.py` against
   `EULEN_UX_BLUEPRINT.md` §6.2.
2. **Printed-page vs physical-page numbering is unaddressed.**
   `_printed_page_offset` solves a problem Eulen's blueprint has not named.
   `[INFERRED]`
3. **The text-cleaning stage is Latin-shaped by default and Arabic needs its own
   derivation.** `_LIGATURE_MAP` and NFKC are Latin/typographic. Arabic OCR
   output carries a different failure set: presentation-form code points
   (U+FB50–U+FDFF, U+FE70–U+FEFF) that must be normalized to their base letters,
   tatweel/kashida (U+0640) stretching, optional diacritics (harakat), alef
   variants (أ/إ/آ/ا), and teh-marbuta/heh confusion — plus bidi control
   characters that PDF extraction leaks. Note this **touches the Arabic-source
   `[OPEN]` item** from a different angle: even without an Arabic academic API,
   Arabic *textbook* ingestion needs a cleaning contract that does not exist
   yet. Flagged, not resolved. `[INFERRED]`
4. **No versioning contract on the ingest pipeline.** See §1.5 item 1.
   `[INFERRED]`
5. **Retrieval is specified as silo selection only.** Eulen's design specifies
   *which* index to prefer (university+major → major → global) but not *how*
   retrieval works within the chosen silo. quant-mind demonstrates three distinct
   in-silo strategies (BM25 in `rag/`, embedding similarity in `library/`,
   reasoning traversal in `mind/`) and is explicit that they are different
   altitudes to be composed, not merged. Eulen currently has a hole where that
   decision goes. `[INFERRED]`

### 1.7 Verdict on Repo 1

**Retain as reference + lift specific files.** `quant-mind` is not a framework
Eulen should adopt (it is built on the OpenAI Agents SDK and LlamaIndex, and its
knowledge shapes are finance-flavoured), but `preprocess/outline.py`,
`preprocess/clean.py`, and `utils/structured_output.py` are near-drop-in for
Eulen's book-library and routing layers, and `rag/document.py` +
`flows/_paper_summary.py` are the right *shape* for chunk-with-coordinates and
citation-verified fan-out. MIT license makes lifting clean; attribution
required.

---

## 2. Repo 2: `deepseek-ai/deepseek-harness`

### 2.1 What "harness" means here — answered definitively

**It is an *agent harness*: a full, production-grade, Claude-Code-class agentic
coding product and plugin framework.** `[VERIFIED]` It is **not** an eval
harness, **not** a serving/inference harness, and **not** a fine-tuning harness.
`BENCHMARK.md` in the repo root contains exactly two sentences and points at the
Python SDK for running benchmark tasks — there is no eval suite, no task set, no
scoring code.

Architecturally it is a TypeScript monorepo (pnpm workspaces, 7,807 tracked
files) built on **Cordis** (`github.com/cordiverse/cordis`), a plugin framework
whose design paper is *"A Programming Paradigm for Spatiotemporal
Composability."* Its organising claim, from `docs/architecture.md`:

> "Every part of the product is a plugin, including the model adapter, the tool
> registry, the session log, and the agent loop itself, so every part is
> replaceable from configuration. **There is no privileged core to patch.**"

Ships as `npx @deepseek-ai/dsh web` (Web UI on `127.0.0.1:3080`), with `web` and
`headless` profile templates.

Package families under `packages/` `[VERIFIED]` — `acp, api, attachment, boot,
bundle, client, code-runtime, compaction, context, core, credentials, e2b,
examples, experimental, extensions, feedback, fs, goal, guard, hooks, host,
identity, interaction, jobs, llm, lsp, mcp, plan, preset, runtime-diagnostics,
sandbox, schedule, sdk, session, session-query, settings, shell, skill, spill,
storage, subagent, subprocess, terminal, test-support, todo, typert, util, web,
workflow, workspace`.

### 2.2 The single most important structural fact for Eulen

**`dsh` cannot be imported into a FastAPI process.** `[VERIFIED]`

`python/sdk/src/deepseek_harness/client.py` (557 lines) is a
`subprocess.Popen`-based **JSON-RPC-over-stdio client** that launches a bundled
Node runtime binary:

```python
def _default_launch_args(self) -> tuple[str, ...]:
    if self.config.runtime_bin is not None: return (self.config.runtime_bin,)
    if self.config.bridge_bin  is not None: return (self.config.bridge_bin,)
    from deepseek_harness_runtime import resolve_bundled_launch_args
    return resolve_bundled_launch_args()
```

`python/sdk/pyproject.toml` depends on `pydantic>=2.12,<3` and
`deepseek-harness-runtime-bin` — a wheel that ships platform binaries (there is
even a `test_macos_deployment_target.py`). The API surface
(`python/sdk/src/deepseek_harness/api.py`, 242 lines) is
`DeepSeekHarness.start_session(session_id) -> Session`, `Session.run(...)`, plus
helpers `final_response(events)`, `finish_reason(events)`, and a private
`_is_inbox_receipt` keyed on the `agent/inbox/spliced` notification.

**Consequence for Eulen:** adopting `dsh` as a runtime means running a Node
sidecar per session, managed by FastAPI over stdio — a real operational cost
(process supervision, memory per session, queueing across a process pool,
crash recovery) against a *six-day-old developer preview that promises breaking
changes*. `[VERIFIED]` on the mechanism; `[SPECULATIVE]` on whether that trade
ever pays off for Eulen. My read: it does not, at Eulen's stage.

**The value of this repo to Eulen is as a specification, not a dependency.**
It is DeepSeek's own engineering team writing down, in public and in extreme
detail, how to squeeze quality out of a DeepSeek model with no fine-tuning —
which is exactly and only what Eulen is allowed to do.

### 2.3 The DeepSeek adapter — the highest-value single artifact in this group

**Files:** `packages/llm/llm-deepseek/README.md`, `src/serialize.ts`,
`src/adapter.ts`, `src/translate.ts`, `src/sse.ts` `[VERIFIED]`

#### Reasoning effort — the exact wire contract

Four ordered levels: **`off | low | high | max`**. `[VERIFIED]` from the README
config block and `serialize.ts:55–71`. The mapping is not symmetric:

- `low`, `high`, `max` → `thinking: {type: 'enabled'}` **and** top-level
  `reasoning_effort: <value>`.
- `off` is **adapter-owned and never crosses the wire as an effort**; it
  serializes `thinking: {type: 'disabled'}` and omits `reasoning_effort`
  entirely (`serialize.ts:67`, `:319–322`).
- An unsupported value fails with `UNSUPPORTED_REASONING_EFFORT` **before
  network I/O**.
- `thinking: disabled` at deployment level is a *lock*: it publishes only `off`,
  and configuring `low`/`high`/`max` fails plugin load.
- Deployment default when `reasoningEffort` is omitted is **`high`**.
- `GenerateOptions.purpose: 'session-title'` **forces thinking disabled** and
  omits the resolved effort, "reserving its bounded output for visible title
  text without changing conversation or compaction defaults."

**Eulen mapping.** Eulen's user-facing dial is Low/Medium/High. DeepSeek's
native ladder is off/low/high/max. Eulen therefore has a genuine three-way
choice: (a) Low→`low`, Medium→`high`, High→`max`; (b) Low→`off`, Medium→`low`,
High→`high`; (c) something route-specific. This is a real economic decision — the
gap between `off` and `max` is the largest single lever on cost-per-message in
the whole product — and it should be measured, not assumed. Also note `off`
exists as a *first-class supported state*, which is a lever Eulen's blueprint
currently has no name for (e.g. internal classifier calls almost certainly want
`off`).

**Decoupling check:** `dsh` resolves effort per request through `agent/request`
and logs it in `request/header`, entirely independently of the tool registry.
This is architectural confirmation from DeepSeek's own team that Eulen's
"reasoning temperature must never gate tool availability" requirement is the
natural design, not an unusual constraint. `[VERIFIED]`

#### Hard-won wire gotchas (each is a production bug Eulen would otherwise ship)

From `serialize.ts:174–192`, quoted:

- **Never send `null` assistant content.** "Text-less turns send `""` — NEVER
  null. … Reasoning-ONLY turns (the model can answer entirely in the reasoning
  channel, e.g. a v4-flash greeting): the live API rejects null-content /
  no-tool_calls assistant messages with a 400 ('content or tool_calls must be
  set'), and since the message sits durably in the session log, **a null here
  bricks every later turn of that session.**"
- **CoT passback.** Send `reasoning_content` back on every reasoning-carrying
  assistant turn. "The official rule (guides/thinking_mode.mdx) requires it on
  tool-call turns and ignores it elsewhere; a gateway re-encoding the
  conversation for another vendor recovers that turn's thinking signature by
  hashing this exact text."
- **Tool results are `role: 'tool'` messages on the wire**, split out of the
  harness's user-role messages (`serializeMessages`, lines 195–220).
- **Streaming only**, with `stream_options: {include_usage: true}` always on
  (`serialize.ts:319`). The translator defers `usage` to `[DONE]` so ordering is
  always `usage` → `finish`, with nothing after `finish`.
- **The first thinking-mode chunk carries `reasoning_content: ""`** and must be
  handled to avoid a spurious empty reasoning block.

`[VERIFIED]` — all read in `packages/llm/llm-deepseek/`.

#### Defaults that touch Eulen's `[OPEN]` context-window question

The README declares `defaultContextWindow: 1000000` and states that omitting
`models` advertises `deepseek-v4-flash` and `deepseek-v4-pro` "each with a
1,000,000-token context window," with `maxTokens` (output cap) defaulting to
**256,000**. `[VERIFIED]` as the adapter's shipped defaults.

**This touches Eulen's `[OPEN]` 128K–200K context-window ceiling** and is
deliberately not resolved here. Three cautions before anyone treats it as an
answer: (1) it is a *deployment-configurable default in a harness*, explicitly
described as "advisory," not a provider capability guarantee; (2) Eulen is
served by **DeepInfra**, not `api.deepseek.com`, and a third-party serving
deployment can and does impose its own limits; (3) usable context and advertised
context are different numbers. The correct action is to measure the real ceiling
on the actual DeepInfra route and bring the result to the founders.

The design *pattern* is separately worth taking regardless of the number:
`ctx.llm.resolveModelInfo(provider, model).context` resolves exact-model →
`defaultContextWindow` → pass-through, so "pressure-sensitive plugins get
deployment-owned capacity without treating the model selector as
authoritative." Eulen should likewise treat context capacity as one
configuration-owned value that the compaction/budgeting layer reads — never a
constant sprinkled through the code.

#### Credential hygiene — matches Eulen's stated MVP security scope

`[VERIFIED]` — configuration carries only `apiKeyEnv`, **never a literal key**;
the key resolves per-request through `ctx.credentials`; every resolved key is
format-checked before use so a malformed value raises
`LlmError('INVALID_CREDENTIAL')` **naming the failing entry point, never any part
of the key**; a missing key raises `MISSING_CREDENTIAL` naming every
configuration entry point while leaving the route registered and the catalog
browsable ("browse models, store the key, prompt again, with no restart").

#### Cost attribution at the transport layer

Every request carries `x-deepseek-harness-user-id` (a stable anonymous id) and,
when a session exists, `x-deepseek-harness-session-id`. A request with
`purpose: 'compaction'` additionally carries **`x-deepseek-harness-compact: 1`,
"so the host can separate compaction traffic from conversation requests."**
`[VERIFIED]`

For Eulen this is directly applicable: internal calls (routing classifier,
memory-lifecycle judgments, compaction, Council cross-review, title generation)
must be separable from user-visible generation in the cost ledger, or the
credit model cannot be validated against actuals. Tag at the request layer, not
by post-hoc inference.

#### Image / attachment handling worth copying

`maxRequestImageBytes` defaults to **20 MiB of accumulated base64 payload**,
deliberately "leaving headroom below the official 30 MiB request-body limit for
text, tools, and JSON framing." When history exceeds the bound, **the oldest
images are replaced by a fixed model-visible placeholder** — verbatim:

> `[image omitted to keep the request within its image limit; older images are
> omitted first. If this image is still needed, read its file again when a path
> is available; otherwise ask the user to attach it again.]`

Text-only and unlisted models **reject image input before credential,
attachment, or network I/O**. `[VERIFIED]`

Both patterns are directly relevant to Eulen's attachment design: graceful
oldest-first degradation with an explicit model-visible marker beats a hard
failure, and capability checks belong before any I/O.

**Recommendation for §2.3 as a whole: integrate directly as behavioural
specification** — Eulen's FastAPI DeepSeek client should be written against these
rules on day one.
**Effort:** low (it is a checklist, not a port). **Impact:** very high — several
of these are session-bricking or silently-cost-doubling bugs.
**Cost-efficiency:** extremely high.

### 2.4 Context budgeting — compaction, token metering, prompt assembly

This is where `dsh` most directly answers a subsystem Eulen has specified in
prose but not in numbers: "128K–200K budgeted as one shared pool … with
preservation guarantees so safety-critical system content can never be silently
evicted."

#### Real, shipped default values

`packages/compaction/compaction-basic/src/config.ts` `[VERIFIED]`:

| Constant | Value | Meaning |
|---|---|---|
| `DEFAULT_THRESHOLD_RATIO` | **0.8** | compaction triggers at 80 % of the model's context window |
| `DEFAULT_RETAIN_RATIO` | **0.16** | the most recent 16 % of the window is retained **verbatim** |
| `maxTokens` | **8192** | output cap on the summarization call |
| `compactionRetries` | 1 | |
| `maxOverflowRetries` | 1 | |
| `auto` | true | |

Load-time validation is aggressive and fails loud: `retainRatio` must be
strictly `< thresholdRatio`; `retainRatio` and `retainTokens` are mutually
exclusive; `summarizationProvider` and `summarizationModel` must be set
together as an empty-or-non-empty pair; unknown config keys throw
(`validateKeys` — "Reject stale or misspelled keys before defaults can hide
them"); `resolveCompactSpec` recomputes `thresholdTokens = floor(contextWindow *
thresholdRatio)` and `retainTokens = floor(contextWindow * retainRatio)` per
model and throws `TargetPressureConfigError` if `retainTokens >=
thresholdTokens`. Per-model overrides are keyed on exact `(provider, model)`
with duplicate detection.

`packages/compaction/compaction-tool-result-pruner/src/config.ts` `[VERIFIED]`:
`thresholdChars: 8192`, `headChars: 4096`, `tailChars: 1024`, with the marker
`"\n\n[... tool result middle pruned ...]\n\n"`, and a load-time assertion that
`headChars + marker + tailChars <= thresholdChars`. Sizes are measured in
**Unicode code points** (`Array.from(text).length`), not UTF-16 units — which
matters for Arabic and for any emoji-bearing content.

#### The idea worth the most money in this entire report

**The compaction summarization call is constructed as a genuine prefix of the
last routed request so the provider's KV cache is reused.**
`packages/compaction/compaction-basic/src/summarizer.ts`, quoted verbatim from
the source comment:

> "The summarization directive, delivered as the FINAL user message after the
> replayed conversation rather than as a distinct summarizer system prompt.
> **Keeping the conversation's own system prompt, tools, and message prefix in
> front of it makes the auxiliary call a genuine prefix of the last routed
> request, so the provider's KV cache is reused instead of invalidated.**"

`SummarizationInput` carries `{system?, tools?, messages}` — the conversation's
*own* system prompt and tool schemas replayed verbatim — and
`summarizeWithLlm` appends exactly one new `user` message containing
`COMPACTION_INSTRUCTION`. `[VERIFIED]`

The generalized rule: **when you need an auxiliary LLM call about a
conversation, append your instruction as a trailing user message on top of the
unchanged prefix; never prepend a special system prompt.** Prepending
invalidates the cached prefix and you pay full input price on every token of
history. This applies to Eulen's memory-extraction pass, its Deep Research
planning pass, its title generation, its Council cross-review, and its
compaction.

#### The compaction prompt itself

`COMPACTION_INSTRUCTION` (summarizer.ts) mandates an exact eight-section
Markdown checkpoint — **Primary Request and Intent / Key Technical Concepts /
Files and Code / Errors and Fixes / Pending Jobs / Current Work / Next Step /
Critical Context** — with these rules, quoted:

> "keep every section, in order. Use terse bullets, not prose paragraphs. Write
> '(none)' for an empty section — **never drop a section**." … "Preserve exact
> file paths, commands, error strings, identifiers, numeric values, function
> signatures, and syntax fragments." … "**Do NOT mention this summarization
> request or that the context was compacted.**" … "If the conversation already
> contains a `<compacted-summary>` block, it is a PRIOR checkpoint. Do not copy
> it forward verbatim: preserve still-true facts, drop stale ones, and merge
> newer information into a single consolidated summary under the same
> structure."

The result is wrapped by `frameSummary()` in `<compacted-summary>` …
`</compacted-summary>` and prefixed with `CHECKPOINT_PREAMBLE`: "an
automatically generated checkpoint … Treat the captured context as established
background and build on it without restating it. Continue the task directly from
the messages that follow, **without acknowledging this checkpoint.**"

The four transferable rules, independent of the coding-agent section names:
(1) a fixed schema with "(none)" beats free-form summarization, because a
missing section is then detectable; (2) enumerate what must survive verbatim;
(3) forbid meta-commentary so the user never sees the seam; (4) handle
prior-checkpoint recursion explicitly, or summaries compound into sludge over a
long session. Eulen's section list would differ (the student's actual question
and its evolution / concepts under study / sources already cited and their
verdicts / corrections the student made / what is still unanswered / the single
next step / stated preferences and constraints).

#### Preservation guarantees — Eulen's exact requirement, implemented

`selectCompactableRange(session, measurement, retainTokens)`
(`compaction-basic/src/region.ts:88–120`) walks the priced surface **backwards**
from the tail, accumulating tokens until `retainTokens` is reached, and compacts
only the head-anchored prefix before that point. It returns `null` when
`keepFromIdx === 0` (nothing safe to compact). `[VERIFIED]`

The mechanism that guarantees safety-critical content survives is structural
rather than a special case: **the system prompt and tool schemas are not part of
the compactable surface at all.** They are re-assembled every step from the
prompt registry (§2.6), while compaction only ever replaces a span of the
*message surface*. Eulen's stated requirement ("safety-critical system content
can never be silently evicted") is therefore best met the same way — by putting
guardrail content in a re-assembled prompt layer rather than in the evictable
history — not by adding a priority field to a single flat budget.

Additional real invariants worth copying:
- **Tool-call/tool-result pairing is never split.** `toolPairingBalancedBefore()`
  / `toolPairingBalancedAfter()` validate boundaries, "reject missing seqs and
  orphan results." Region boundaries preserve pairing **but not whole turns**,
  so an oversized single turn's early closed steps can still be compacted.
- **The lock brackets the whole operation.** `compaction/start` → summarize →
  `compaction/summary` → the `user/message` replacement → *then*
  `compaction/end`. Releasing last is deliberate: "a crash mid-operation
  [becomes] a detectable orphaned lock … rather than a `compaction/end` that
  falsely claims compaction finished."
- **Deterministic pruning runs before model-backed summarization.**
  `ctx.toolResultPruner` (head/tail keep, middle elided) runs first, then the
  surface is re-measured, "and can advance the surface without a summary" —
  i.e. the free fix is tried before the paid one.
- Two triggers are distinguished: `'pressure'` vs `'context-overflow'`, with
  overflow permitted to be more aggressive. Failed-request recovery hangs off
  `agent/request-error` and only returns a retry action when the surface
  generation actually advanced.

#### Token metering — accurate and nearly free

`packages/llm/token-meter/` `[VERIFIED]`. The design: take the **latest
successful provider-reported `usage` as an anchor**, then apply a **signed
heuristic delta** for surface content added or removed since. `baseline.kind` is
`'usage'` when "the latest successful provider call has the same canonical
request envelope and its total is no lower than that call's full heuristic
anchor"; otherwise `'estimated'` and the whole envelope is heuristically repriced.

The heuristic (`src/estimate.ts`) is deliberately crude and shared by every
surface so all numbers agree: `CHARS_PER_TOKEN = 4`, `BLOCK_OVERHEAD = 4`,
`ROLE_OVERHEAD = 4`; tool-calls price `name` + `arguments`; unknown block types
fall back to `JSON.stringify(block).length / 4`; system prompt and tool schemas
are priced separately (`estimateSystemTokens`, `estimateToolsTokens`).

For Eulen this replaces the two bad options — running a real tokenizer on every
turn (slow, and DeepSeek's tokenizer is not conveniently available in Python) or
guessing blind. Anchor on `usage` from the last response (which Eulen gets for
free, since `include_usage` is always on), estimate only the delta.

**Recommendation for §2.4: adapt as an idea, with the specific numbers as
starting points.**
**Effort:** medium (this is a real subsystem, not a snippet).
**Impact:** very high — it *is* Eulen's dynamic-budget requirement.
**Cost-efficiency:** exceptional. The prefix-cache trick alone changes the
marginal cost of every auxiliary call in the product; the "prune deterministically
before summarizing" ordering avoids paying for a model call at all in many cases.

### 2.5 Council — a verified, non-obvious cost finding

Eulen's Council fans out N panelists from the same base model, "given different
roles/framings, not different models," then cross-reviews and synthesizes. The
obvious implementation is to give each panelist a different **system prompt**
(its role). `dsh`'s own documentation says, in effect, that this is the expensive
way to do it.

`packages/preset/persona/README.md` — persona sits at **order 0**, "immediately
after the harness identity opener" at order −100, with tool guidance at 100–199
(`docs/subsystems/system-prompt.md`). Its "KV Cache effect" section states two
agents on different presets "establish different prefixes from this section
onward." `[VERIFIED]`

`packages/subagent/subagent-fork-in-process/README.md` makes the consequence
explicit for exactly the fan-out case. Quoted:

> "The child may reuse the inherited byte-identical prefix under the same
> provider and model. **Persona, tool-filter, generated-SDK, or route changes may
> invalidate reuse before inherited history**; later child history is
> append-only."

and, on why continuable fork children are disabled in every shipped composition:

> "a continuable child additionally carries the child-scoped `report` tool and
> its prompt section — **deltas that precede the inherited history and so
> invalidate all of it.**"

`[VERIFIED]`

**The Council design implication.** If each of N panelists gets its role as a
*system-prompt* section, all N pay full uncached input price on the shared
question and any shared context, because the divergence sits **before** the
shared content. If instead all N share a byte-identical prefix (identical system
prompt, identical tool schemas, identical conversation/question) and receive
their role/framing as a **trailing user message**, N−1 of them can hit a warm
prefix cache. This is the same trick as the compaction summarizer (§2.4),
applied to fan-out instead of to an auxiliary call. `[INFERRED]` for Eulen —
the mechanism is `[VERIFIED]` in `dsh`'s docs, but whether DeepInfra's serving
of DeepSeek-V4-Flash exposes prefix caching with the same characteristics is
**not verified and must be measured**; it also touches the `[OPEN]`
provider/model-permanence question, since prefix-cache behaviour is a real
provider-selection criterion that Eulen's economics model may not currently
price.

The same argument applies to the cross-review round (all reviewers should share
the prefix containing the panelists' answers, differing only in the trailing
"review these, not your own" instruction) and to Deep Research fan-out.

Other Council-relevant mechanics from `dsh`:
- The **fork seed boundary**: a child is seeded with "the contiguous prefix
  ending at the last `turn/end`," never the parent's in-flight turn, because
  "copying that raw log would give the child an invalid, unbalanced session."
  Eulen's Council panelists must be seeded from a *balanced* conversation
  prefix for the same reason.
- **The parent sees only the child's final output**, not its intermediate work
  ("Parent input grows by one data-dependent final result retained until
  compaction"). Council's synthesis pass should receive the panelists' answers
  and reviews, not their reasoning traces — which is also the right boundary for
  Eulen's no-internal-disclosure voice rule.
- **Capabilities are checked before the run and rejected loud**
  (`SubagentError('UNSUPPORTED_CAPABILITY')`), "never accepted-then-ignored."

**Recommendation: adapt as an idea, then test experimentally** (measure
cached-vs-uncached input tokens for a 5-panelist Council under both prompt
layouts on the actual DeepInfra route).
**Effort:** low to test, low to design correctly from the start.
**Impact:** high — Council is Escape-tier and the most token-hungry surface in
the product; this is potentially a large fraction of its input cost.
**Cost-efficiency:** the single best ratio in this report if prefix caching holds
on Eulen's route; zero cost if it does not.

### 2.6 Prompt assembly and tool-schema stability

`packages/core/system-prompt/` + `docs/subsystems/system-prompt.md` `[VERIFIED]`

Two registration types with a distinction Eulen should copy exactly:

- **`PromptSection { name, order, text: string | (ctx) => string, complete? }`** —
  system-prompt content, concatenated in ascending `order`. Convention: **−100 =
  harness identity, 0 = deployment persona, 100–199 = tool guidance**. A section
  marked `complete: true` becomes the *sole* system prompt after assembly (more
  than one effective `complete` section fails assembly).
- **`PromptContext { name, order, text }`** — described as "the **cache-safe
  counterpart** to `PromptSection`." Dynamic content is materialized as a durable
  **user-role snapshot after retained model history**, and is re-logged "only
  when it changed or compaction removed it."

That second type is the important one. Anything that changes turn to turn —
current time, workspace state, and for Eulen: the auto-generated user-specific
prompt, the memory-layer output, the retrieved passages, the current retrieval
scope — must **not** live in the system prompt, because every change to it
invalidates the cached prefix for the entire conversation. It belongs *after*
the stable prefix, as appended content. Eulen's stated stack is "system prompt →
user-specific prompt → context knowledge → contextual memory layer," which reads
naturally as four system-prompt layers; `dsh`'s design says the last three
belong on the far side of the cache boundary.

The complementary rule is **stable tool registration**
(`packages/web/tool-web/README.md`): "Tool registration follows product
**enablement**, not backend availability. A tool stays visible even when its
selected provider is missing, misconfigured, ambiguous, or temporarily
unavailable; the seam resolves the provider at execution time and execution
fails with a structured `WebError`." This "keeps the model schema stable without
making plugin load order, credential state, or HMR timing part of the
model-facing contract." `[VERIFIED]`

Two Eulen consequences: (1) tool schemas must not flicker with provider health,
or the prefix cache is destroyed on every Firecrawl/Elicit hiccup; (2) this is
the same principle as Eulen's reasoning-temperature/tool-availability
decoupling, generalized — nothing transient should reach the model-facing
schema.

**Recommendation: adapt as an idea (a hard architectural rule).**
**Effort:** low if adopted before implementation; expensive to retrofit.
**Impact:** high. **Cost-efficiency:** high.

### 2.7 Agent-performance guards

`packages/guard/repeat-tool-reminder/README.md` `[VERIFIED]`. An advisory
loop-breaker that "never appears in the tool list, never vetoes or rewrites a
call." Chain key is `(tool name, canonical arguments)` where canonicalization is
"a deep key-sort plus `JSON.stringify`." Defaults: `thresholds: [3, 5, 8]`
(first threshold = short generic nudge, later thresholds = detailed form naming
the tool, run length, and canonical arguments), `exclude: [todo_write]`,
`argumentsPreviewChars: 500`.

Four semantics that are the actual craft:
- **Untracked calls are transparent** — an excluded bookkeeping call neither
  increments nor resets the counter, so `grep X → todo_write → grep X` still
  counts as two consecutive `grep X`. "This is what makes exclusion useful:
  bookkeeping tools interleaved into a loop must not launder it."
- **Denied calls count** — detection sits on `tools/post-execute`, which runs
  even for calls a pre-execute listener denied.
- **Per-agent keying** via `WeakMap<Agent, Chain>`; a user prompt resets that
  agent's chain.
- **The preview cap bounds the reminder, never the detection** — the chain key
  always compares the full canonical string.
- Reminders ride `additionalContexts` with `source: {kind: 'plugin', plugin:
  'repeat-tool-reminder'}`, never a `content` replacement, "so the `tool/result`
  event stays the tool's own output for audit."

`packages/guard/timeout-policy/README.md` `[VERIFIED]`: per-tool cooperative
deadlines read from `ToolDefinition.timeoutMs` (zero-config; the *tool* declares
its budget), fused with the caller's abort signal, returning a structured
`TOOL_TIMEOUT` tool result the model can read. Explicitly "cooperative, not a
hard kill" — "Declaring `timeoutMs` therefore means 'cooperative with
`exec.signal`'." Multiple `tools/execute` wrappers compose by registration
order, which is how you choose "timeout covers the whole retry" vs "timeout
covers each attempt."

`packages/web/tool-web/README.md` `[VERIFIED]` — real search budgets:
`searchMaxResults: 8`, `searchMaxQueries: 4`, `fetchTimeoutMs: 30000`,
`searchTimeoutMs: 30000`, `fetchMaxOutputChars: 200000`. `web_search` takes a
`queries: string[]`, runs 1–4 concurrently, dedupes exact-string duplicates,
merges sources **round-robin** before applying the combined cap, and aborts
siblings on any failure. **Neither bound is model-facing.** Prompt guidance is
selected at registration time depending on whether `web_fetch` is also enabled —
with fetch on: "Follow up with web_fetch when you need the full content of a
specific result, **and cite the relevant URLs as markdown links**"; search-only
composition instead instructs the model to use snippets and cite their URLs.

**Eulen mapping.** Eulen's agentic web search, Firecrawl, and Elicit calls sit
inside a loop the model drives. A student's Escape-tier credit balance is the
thing a repeat-tool loop burns. `repeat-tool-reminder` is a ~200-line advisory
guard that costs one short injected message and can save an entire runaway
sequence; the round-robin merge across multiple queries is a better default than
concatenate-and-truncate; and hiding caps from the model (not exposing
`max_results` as a tool argument) keeps the schema stable and the budget
deployment-owned.

**Recommendation: adapt as an idea; build the repeat guard early.**
**Effort:** low. **Impact:** medium-high (direct credit protection).
**Cost-efficiency:** high.

### 2.8 Other subsystems with real Eulen relevance

- **Skills** (`docs/subsystems/skills.md`, `packages/skill/tool-skill/README.md`)
  `[VERIFIED]`. Two-stage progressive disclosure: a **catalog** of name +
  bounded description (`catalogDescriptionMaxLength`) is durably injected, and
  the **full body** loads only when the model calls the `skill` tool — "Loaded
  instructions are data-dependent tool-result tokens." A user-initiated gesture
  can inject a body directly, "paid deterministically at the user's request
  instead of at the model's discretion." The registry is host+per-scope layered
  with nearest-layer-wins name resolution, which maps cleanly onto Eulen's
  platform → agent-created → user-created skill tiers. **Recommendation: adapt
  as an idea.** Effort low, impact medium, cost-efficiency high (a 40-skill
  catalog at ~30 tokens each is 1.2K/turn; 40 full bodies would be unusable).
- **Goals** (`packages/goal/goal-round-driver/src/prompt.ts`) `[VERIFIED]`. A
  same-session objective with `GoalPhase = active | paused | blocked | complete`,
  a `GoalBlockReason {code, message}` (machine-routable kebab-case code +
  human text), a `maxGoalRounds` cap, and a per-round continuation prompt
  rendered as `<goal_round>Objective: … Round: n/max …</goal_round>` instructing
  the model to "Treat the current workspace, tool results, and durable session
  state as authoritative; inspect them instead of assuming earlier narration is
  still current. … Before claiming completion, gather evidence that the whole
  objective is achieved." That "narration is not state, evidence is" instruction
  is directly reusable for Eulen's Deep Research loop, as is the bounded-rounds
  cap (which is also the natural place to hang the tier gate: Idle none, Mach
  limited rounds, Escape full).
- **Ralph workflow** (`packages/workflow/tool-ralph/README.md`) `[VERIFIED]`. A
  fixed loop giving one **immutable objective** to a sequence of **fresh** child
  agents; each child receives only the objective, its round/cap, a
  "shared-workspace-as-authority" instruction, and the **previous structured
  handoff** — no parent conversation, no prior child session. Reports are
  `status: continue | complete | blocked` + summary + evidence + next steps +
  blocker, validated and size-capped (`maxHandoffChars`); "Invalid, missing, or
  oversized reports fail the workflow instead of being truncated or mistaken for
  cap exhaustion." Terminal results are `complete | blocked | budget-limited`,
  and the renderer is careful to say "a worker reported the outcome, not
  independent certification." This is a strong template for a **long-running,
  context-bounded** Deep Research run, and `budget-limited` as a first-class
  honest outcome is exactly right for Eulen's tier-gated Deep Research.
- **Schedule** (`packages/schedule/schedule/README.md`) `[VERIFIED]` — Eulen's
  agent tasks. Event-sourced durable reminders (`after_seconds` / absolute `at` /
  `every_seconds`), **minimum recurring interval five minutes**, RFC-3339 UTC
  storage only, explicit `time_zone` or offset **required** from the model
  ("Schedule never imports or infers from model context"), DST gaps rejected and
  overlaps resolved to the earlier instant, and a `persistence_uncertain` result
  that "never turns an unconfirmed live suffix into a list or not-found answer."
  A **fork does not inherit its parent's reminders**. All five of those are
  real bugs Eulen would otherwise discover in production.
- **Attachments** (`packages/attachment/attachment/README.md`) `[VERIFIED]`.
  Content-addressed immutable objects; "consumers never persist browser paths,
  object URLs, provider URLs, or base64 in session events"; `saveImages`
  validates *every* member before writing *any* member, then commits in order,
  returning references only after the complete batch succeeds ("A later storage
  failure returns no partial references"); `readImage` verifies the
  content-addressed object against its logged metadata. **Version one accepts
  PNG, JPEG, WebP, and GIF only** — a narrow, capability-justified allowlist.
  This last point **touches Eulen's `[OPEN]` attachment-type allowlist** and is
  noted, not resolved: it is one mature product's answer, not Eulen's.
  Separately, note "Retention and garbage collection are deferred because
  resumed and forked sessions may share immutable objects" — a real consequence
  of Eulen's fork-on-edit conversation model that its blueprint has not costed.
- **Tool execution pipeline** (`docs/tool-execution-pipeline.md`) `[VERIFIED]`.
  `tools/pre-execute` (hooks, permission, sandbox) → monotonic guards → approval
  → `tools/execute` (timeout, retry, metrics as *around*-dispatch wrappers) →
  tool body → `tools/post-execute` (accept/block/replace/add-context) →
  registry normalization (throws become `isError`) → `finalizeContent` →
  `tools/result`. The generalizable rule for Eulen: **a tool never throws to the
  model**; every failure normalizes into a structured, readable error result. A
  student should never see a stack trace because Firecrawl 502'd.

### 2.9 The documentation convention worth stealing outright

**222 of 276 package `README.md` files in `packages/` contain a `## Model
Experience` section with `#### What the model sees`, `#### Token effect`, and
`#### KV Cache effect` subsections.** `[VERIFIED]` — counted with
`grep -rl "## Model Experience" packages --include=README.md | wc -l` → 222, and
`grep -rl "KV Cache effect" … | wc -l` → 222, against 276 total READMEs.

This is a systematic engineering discipline, not documentation flourish: every
component in the system must state, in writing, exactly what text it puts in
front of the model, what that costs per request, and whether it invalidates
prefix-cache reuse. Representative entries:

- persona: "Fixed for a given preset: the persona's own tokens on every request
  that agent makes… **Prefix-stable for the life of an agent** — the row mounts
  once, before the agent is published and therefore before its first request."
- skill catalog: "Repeated input cost scales with skill count and
  `catalogDescriptionMaxLength`… **Dynamic changes are append-only history**, so
  earlier reusable tokens stay intact."
- attachment: "Adding an image changes the provider request and therefore
  **invalidates the affected request suffix**."

Given that Eulen's founder has explicitly framed the goal as "better results at
equal-or-fewer tokens, or deliberately accepting more tokens only when the gain
is economically justified," this convention is the *mechanism* by which that
framing becomes enforceable rather than aspirational. It surfaces the cost of a
feature at design time, in the PR, before anyone pays for it in production.

**Recommendation: adopt directly as a project convention** (a required section
in every Eulen backend module doc that contributes model-visible content).
**Effort:** near-zero. **Impact:** high and compounding.
**Cost-efficiency:** the highest ratio in this report.

### 2.10 Blind spots in Eulen's current design that this repo exposes

1. **"128K–200K budgeted as one shared pool" is under-specified in a way that
   matters.** `dsh` shows that the *right* decomposition is not one flat pool
   with priorities, but three structurally different regions: a re-assembled
   prompt layer (never evicted because it is rebuilt every step), a cache-safe
   dynamic-context layer appended after retained history, and an evictable
   message surface with a verbatim-retained tail. Eulen's four-layer stack
   (system → user-specific → context knowledge → memory) does not currently say
   which of those three regions each layer lives in — and that assignment
   determines both eviction safety and cache economics. `[INFERRED]`
2. **No auxiliary-call cost attribution is specified.** Compaction, routing
   classification, memory-lifecycle judgments, title generation, and Council
   cross-review are all model calls the *user did not make*. `dsh` tags them at
   the transport layer (`purpose`, `x-deepseek-harness-compact: 1`). Eulen's
   credit model (1 credit ≈ 1 Low-reasoning message) implicitly assumes these
   are small, and there is currently no mechanism to check that assumption.
   `[INFERRED]`
3. **Prefix-cache economics are absent from the design vocabulary.** Eulen's
   economics work compares providers on per-token price. `dsh` treats
   *cache-hit rate* as a first-class design constraint that individual features
   can destroy. This **touches the `[OPEN]` provider/model-permanence question**
   — prefix-cache semantics and pricing differ sharply between DeepSeek-official
   and third-party serving routes, and may be a provider-selection criterion the
   current comparison does not include. Flagged, not resolved. `[INFERRED]`
4. **Nothing specifies what happens when a tool provider is down.** Eulen has
   Elicit, Firecrawl, and web search as native infrastructure. `dsh`'s answer —
   keep the schema stable, fail at execution time with a structured error the
   model can read and route on — is a decision Eulen has not made. `[INFERRED]`
5. **Compaction recursion is unhandled.** A student's session is long-lived (and
   Eulen retains conversations indefinitely). Without an explicit "merge, don't
   copy forward" rule like `COMPACTION_INSTRUCTION`'s prior-checkpoint clause,
   summaries of summaries degrade. `[INFERRED]`
6. **Fork-on-edit has an unpriced storage consequence.** `dsh` defers attachment
   GC *because* forked sessions share immutable objects. Eulen forks on every
   message edit and soft-deletes rather than deleting; the same problem exists
   and is not costed. `[INFERRED]`
7. **`reasoning_effort: off` has no place in Eulen's vocabulary.** Eulen's dial
   is Low/Medium/High for the user, but DeepSeek's `off` is a real, cheap,
   supported state that internal classifier and memory-extraction calls almost
   certainly want. `[INFERRED]`

### 2.11 Verdict on Repo 2

**Retain as reference, mine as specification — do not adopt as a dependency.**
`[VERIFIED]` reasoning: it is TypeScript, it is six days old, it declares
breaking changes, and its Python entry point is a subprocess bridge to a Node
binary, which is a poor fit for Eulen's FastAPI + Railway posture and its
queueing-under-saturation requirement.

But `packages/llm/llm-deepseek/` is effectively DeepSeek's own published answer
to "how do you integrate this model correctly," and `packages/compaction/`,
`packages/llm/token-meter/`, `packages/core/system-prompt/`, and the
Model-Experience documentation convention are the closest thing available to a
reference implementation of Eulen's stated context-budgeting and
economic-discipline requirements. Everything in §2.3, §2.4, §2.6, and §2.9
should be treated as directly actionable.

---

## 3. Complementary Python package landscape

All version and metadata facts below are `[VERIFIED]` from the PyPI JSON API
unless labelled otherwise. Release *dates* returned by the fetch layer were
inconsistent for some packages and are therefore omitted; versions are reliable.

### 3.1 Structured output and constrained generation

| Package | Version | What it does | Fit for Eulen |
|---|---|---|---|
| **`instructor`** | 1.15.4 (`>=3.9`) | "Reliable JSON from any LLM" — patches a client so calls return validated Pydantic models, with `tenacity`-backed retries that feed validation errors back to the model. Deps: `pydantic>=2.8`, `openai>=2`, `tenacity`, `aiohttp`, `jinja2`, `rich`. | **Strong.** The most direct upgrade over quant-mind's hand-rolled `structured_output.py`: it already implements strict-mode/JSON-mode/tool-mode selection *and* validation-error retry. Plug into the routing classifier, the Deep-Research escalation threshold, and the memory ADD/UPDATE/DELETE/NOOP judge. Verify its DeepSeek/DeepInfra mode selection empirically — the fallback issue quant-mind documents is exactly the failure `instructor`'s mode abstraction is meant to absorb. |
| **`outlines`** | 1.3.3 (`>=3.10,<3.14`) | Constrained *decoding* — restricts the sampler to a grammar/JSON-Schema so invalid output is impossible. Deps: `pydantic>=2`, `jinja2`, `jsonschema`, `outlines_core==0.2.14`; backends incl. `vllm`, `xgrammar`, `llguidance`, plus API providers. | **Weak-to-none at the guarantee level.** Constrained decoding requires logit access, which a managed provider does not give you. Its API-provider path degrades to prompt-plus-validate, i.e. what `instructor` already does. Do not adopt for the guarantee; **retain as reference**. |
| **`guidance`** | — (not fetched) | Same constrained-generation family; same logit-access dependency. | Same verdict as `outlines`. **Reference only.** |
| **`json-repair`** | — (a `dspy` dependency, `>=0.54.2`) `[VERIFIED]` via dspy's dep list | Repairs malformed JSON before parsing. | **Useful, tiny.** A last-resort layer under `instructor` for the JSON-object fallback path. Low effort, real robustness gain. |

**Net recommendation:** `instructor` + `json-repair` as the structured-output
stack; treat `outlines`/`guidance` as unavailable-by-architecture given the
no-self-hosting decision. This is not a proposal to reverse that decision —
it is the reason those two libraries do not apply.

### 3.2 Prompt/program optimization — the "no fine-tuning" lever

| Package | Version | What it does | Fit for Eulen |
|---|---|---|---|
| **`dspy`** | 3.3.0 (`>=3.10,<3.15`) | "Programming — rather than prompting — language models." Declarative `Signature`s and modules, compiled by optimizers against a metric on a labelled dev set. Deps: `openai>=1.66.2`, `litellm>=1.65.8`, `pydantic>=2`, `tenacity`, `diskcache`, `json-repair`, `cloudpickle`, **`gepa[dspy]==0.1.1`** (a reflective prompt-evolution optimizer, now a hard dependency). | **The most on-thesis package in this section.** Eulen cannot fine-tune; DSPy's entire premise is raising a fixed model's task performance by optimizing prompts and few-shot demonstrations against a measurable metric. The natural targets are Eulen's small, high-volume, *measurable* classifiers: grounding-need routing, Deep-Research escalation, and memory ADD/UPDATE/DELETE/NOOP. Each has a crisp metric and each runs on every turn, so a few points of accuracy compounds across the whole cost base. **Caveats:** it needs labelled data Eulen does not have yet, and it should be used as an *offline compiler* producing a frozen prompt artifact — never as a runtime dependency on the request path. **Recommendation: test experimentally**, effort medium-high, impact high, cost-efficiency high if the labelled-set cost is amortized. |
| **`gepa`** | 0.1.1 (via dspy) | Reflective prompt evolution. | Comes along with DSPy; not a separate decision. |

### 3.3 Agent orchestration frameworks

| Package | Version | Notes | Fit |
|---|---|---|---|
| **`pydantic-ai`** | 2.32.0 (`>=3.10`) | "AI Agent Framework, the Pydantic way." Typed agent loop, dependency injection, structured outputs, MCP, evals, Logfire observability; extras for durability (Temporal/DBOS), web fetch/search. | **Strongest orchestration fit for Eulen's stack.** FastAPI + Pydantic is Eulen's declared idiom, and this is the same team's agent framework. It gives the typed agent loop that quant-mind gets from the OpenAI Agents SDK, but native to the ecosystem Eulen already uses. It does **not** give the context-budgeting/compaction/token-metering layer — that remains Eulen's to build (see §2.4). **Recommendation: evaluate as the agent-loop foundation**, effort medium, impact high. |
| **`openai-agents`** | `>=0.14` (quant-mind's choice) | Agent/Runner/`function_tool`, tracing spans that carry token usage. | **Reference.** Its tracing model is what makes `usage_scope` possible in 30 lines. Worth reading even if not adopted; a second-choice orchestration option. |
| **`litellm`** | 1.97.0 (`>=3.10,<3.15`) | Unified OpenAI-compatible interface to 100+ providers; proxy server with FastAPI/Redis/Postgres; observability extras (Langfuse, OTel, DataDog); semantic routing. | **Highly relevant, with one caution.** It is the pragmatic answer to Eulen's `[OPEN]` provider/model-permanence question at the *code* level: keeping the call site provider-agnostic makes a future provider change a config change. The caution is that an abstraction layer hides exactly the provider-specific details §2.3 shows are load-bearing (`reasoning_effort` vs `thinking`, `reasoning_content` passback, never-null content, prefix-cache behaviour). **Recommendation: adopt for routing/fallback, but keep a thin DeepSeek-specific serialization layer under it**, and do not let it be the reason those details go unhandled. Note that quant-mind's DeepSeek `json_schema` rejection was observed *through* LiteLLM. |
| **`langchain` / `llama-index`** | — | quant-mind depends on `llama-index-core>=0.14,<0.15` and `llama-index-retrievers-bm25` only — the node/splitter/BM25 primitives, not the orchestration layer. | **Adopt narrowly, exactly as quant-mind does.** `SentenceSplitter` and `BM25Retriever` are genuinely useful; the framework around them is not needed. Eulen's `docs/evaluations/memory/MEMORY_EVAL_LANGCHAIN.md` and `docs/evaluations/memory/MEMORY_EVAL_LLAMAINDEX.md` already cover the memory-layer angle separately. |

### 3.4 Document ingestion — the book-library stack

| Package | Version | Notes | Fit |
|---|---|---|---|
| **`docling`** | 2.120.3 (`>=3.10`, MIT, LF AI & Data / IBM Research Zurich) | "SDK and CLI for parsing PDF, DOCX, HTML, and more, to a unified document representation." Modular via `docling-slim` extras: **EasyOCR, RapidOCR-ONNX, Tesseract, macOS native OCR**, ONNX runtime, VLM inline support, plus LangChain/LlamaIndex/Haystack integrations. | **The strongest candidate for Eulen's scanned-textbook pipeline**, and a materially better fit than quant-mind's `liteparse` (whose OCR is off by default and which quant-mind uses on born-digital arXiv PDFs). Docling gives a layout-aware unified document model *with* a choice of OCR engines behind one interface — which is what a scanned-textbook corpus needs. **Recommendation: evaluate as the primary ingestion backend**, with quant-mind's `outline.py`/`clean.py` layered on top of whatever page/block model it produces. Effort medium, impact very high, cost-efficiency high (better extraction = fewer wasted retrieval tokens). |
| **`marker-pdf`** | — (quant-mind `full` extra) | PDF → markdown with ML layout models. | **Evaluate as an alternative/second opinion** to Docling. Note it carries heavier model weights. |
| **`liteparse`** | `>=2.6,<3` (quant-mind's default) | Page-aware parse with per-block bbox, font, and `confidence`; screenshot and image extraction. | **Reference / possible fallback.** Its per-block `confidence` field is the OCR-gating hook Eulen needs (§1.6 item 1) — confirm whichever backend is chosen exposes an equivalent. |
| **`pymupdf`** | `>=1.23` | Low-level PDF primitives. | Transitively required by most of the above; fine. |
| **`trafilatura`** | `>=1.10` | Main-content extraction from HTML (boilerplate removal). | **Directly relevant to Firecrawl caching.** Eulen caches scraped content shared across users; running boilerplate removal *once at cache-write time* means every subsequent read is smaller. Low effort, direct token savings. |

**Arabic caveat `[SPECULATIVE]`:** none of these were evaluated for Arabic OCR
quality, RTL layout handling, or diacritic preservation in this research. That
evaluation is a prerequisite, not an afterthought, and it is adjacent to (but
distinct from) the `[OPEN]` Arabic-academic-source gap.

### 3.5 Retrieval and re-ranking

| Package | Version | Notes | Fit |
|---|---|---|---|
| **`rerankers`** | 0.10.0 (`>=3.8`) | Unified API over cross-encoders, ColBERT, T5, FlashRank ONNX, RankGPT/rank-llm, API rerankers (Cohere, Jina), and multi-modal MonoVLM. **Zero hard dependencies**; everything behind extras. | **Strong fit.** Eulen's academic-source heuristic (DOAJ membership + Crossref Retraction Watch + citation-count/recency re-ranking) is a *scoring* problem sitting on top of a *relevance* problem. A cheap CPU cross-encoder or FlashRank pass over a wide candidate set, then the credibility heuristic on the survivors, is far cheaper than sending a wide set to the model. The zero-dependency design makes it safe to add. **Recommendation: adopt for the retrieval pipeline**, effort low, impact high, cost-efficiency excellent — reranking is the classic "better results at *fewer* tokens" move. |
| **`llama-index-retrievers-bm25`** | `>=0.6,<0.7` | BM25 over LlamaIndex nodes. | **Adopt narrowly** (as quant-mind does). Lexical retrieval matters disproportionately for textbook content, where students search exact technical terms that embeddings blur. |
| **`sentence-transformers`** | — (quant-mind `full` extra) | Local embeddings / cross-encoders. | Relevant if Eulen self-hosts embeddings — note this is *embeddings*, not the served chat model, so it does not touch the no-self-hosting decision. |

### 3.6 Evaluation and observability

| Package | Version | Notes | Fit |
|---|---|---|---|
| **`ragas`** | 0.4.3 (`>=3.9`) | "Evaluation framework for RAG and LLM applications." Deps include `datasets>=4`, `pydantic>=2`, `openai>=1`, langchain-core, `tiktoken`, `sentence-transformers`, `scikit-network`, `networkx`, **`instructor`**; extras for Langfuse/MLflow tracing, DSPy, Haystack, LlamaIndex. | **The most relevant evaluation package for Eulen.** Faithfulness / answer-relevancy / context-precision / context-recall are exactly the metrics for a product whose core promise is grounded citation. Also the natural metric source for a DSPy optimization loop (§3.2). **Recommendation: adopt for the retrieval eval harness**, effort medium, impact high. Caution: its LLM-judge metrics cost inference — budget them as a CI expense, and be aware that judging Arabic answers with a judge model tuned on English is not obviously sound `[SPECULATIVE]`. |
| **`lm-eval`** (EleutherAI harness) | 0.4.12 (`>=3.10`) | 60+ academic benchmarks, hundreds of subtasks; backends `hf`, `vllm`, **`api`** (OpenAI/Anthropic-compatible); recent additions include YAML task config and CoT-trace stripping. | **Low direct fit — and worth stating plainly to correct a likely assumption.** This measures a *model*; Eulen cannot change its model's weights. Its one genuinely useful role is as a **fixed yardstick when the `[OPEN]` provider/model pairing is revisited**: run the same task subset against candidate provider/model routes via the `api` backend to compare them on equal footing. That is a real use, but it is provider-selection tooling, not product-quality tooling. **Recommendation: retain as reference**, deploy only when the provider question is actually reopened. |
| **`langfuse`** | — (a `litellm` and `ragas` extra) | LLM tracing/observability with cost accounting. | **Evaluate.** Eulen's declared data layer is Postgres + Tinybird, and Tinybird is genuinely good at this, so Langfuse may be redundant. Its value would be per-trace prompt/response inspection during development. |
| **`promptfoo`** | — (Node/TS, not Python) `[VERIFIED]` by absence from the Python ecosystem | Prompt/eval regression testing, red-teaming. | The Python-native equivalents are `ragas` (RAG metrics) and `deepeval` (pytest-style LLM assertions, **not verified in this research**). Prefer `ragas` given the confirmed metadata. |

### 3.7 DeepSeek-specific tooling

`[VERIFIED]` — there is **no first-party DeepSeek Python chat SDK**. What exists:

- **`deepseek-harness-sdk`** — the subprocess JSON-RPC bridge from Repo 2 (§2.2).
  Not a chat client.
- **`deepseek-sdk`** (0.1.1) — a **third-party** community client. Version 0.1.1
  and unaffiliated; not a candidate for production.
- **The intended path is the `openai` package with
  `base_url="https://api.deepseek.com"`** — DeepSeek's API is OpenAI-compatible
  for Chat Completions.

**Consequence:** Eulen's DeepSeek client should be `openai` (or `litellm`)
pointed at the DeepInfra endpoint, wrapped in a thin Eulen-owned serialization
layer that implements the §2.3 rules. There is no library that will implement
`reasoning_effort` mapping, `reasoning_content` passback, or the never-null-content
rule for you. `packages/llm/llm-deepseek/src/serialize.ts` is the specification
to port.

### 3.8 What each package would replace or complement in this group

| Need | quant-mind gives | deepseek-harness gives | Better Python option |
|---|---|---|---|
| Structured output from DeepSeek | `utils/structured_output.py` (hand-rolled, ~120 lines) | — (TypeScript) | **`instructor`** — supersedes it |
| Prompt-level quality gains without fine-tuning | prompt discipline + code-side validation | prompt discipline, cache-aware layout | **`dspy`** — supersedes both *if* labelled data exists |
| Agent loop | OpenAI Agents SDK usage | Cordis plugin harness (TS, not importable) | **`pydantic-ai`** — the right stack fit |
| Provider abstraction | `litellm` | Cordis `ctx.llm` adapter seam | **`litellm`** + thin DeepSeek layer |
| Scanned-document ingestion | `liteparse` (OCR off), outline heuristics | — | **`docling`** for extraction; **keep quant-mind's `outline.py`/`clean.py`** on top |
| Chunking + lexical retrieval | `llama-index` `SentenceSplitter` + `BM25Retriever` | — | Same; add **`rerankers`** |
| Context budgeting / compaction | — | **`compaction-basic` + `token-meter` (the reference design)** | No Python equivalent found — Eulen must build it, from §2.4 |
| Retrieval evaluation | `quantmind-bench` (in design, no results) | — | **`ragas`** |
| Token/latency accounting | `utils/usage.py` (via SDK traces) | `ctx.tokenMeter` + Model-Experience docs | Tinybird + the `usage`-anchor pattern from §2.4 |

---

## 4. Cross-cutting synthesis for this group

Ranked by practical value × impact ÷ effort. Each is scoped to what *this
group's* two repositories actually establish.

### 1. The KV-prefix-cache discipline is the highest-leverage economic lever available to Eulen, and it is a design-time decision

`[VERIFIED]` as a mechanism in `dsh`; `[INFERRED]` in its application to Eulen;
`[SPECULATIVE]` in magnitude until measured on DeepInfra.

Three concrete rules fall out, all cheap now and expensive later:

- **Auxiliary calls append, never prepend.** Compaction, memory extraction,
  title generation, Deep-Research planning, Council cross-review — each should
  replay the unchanged system prompt + tools + history and add one trailing user
  message (`summarizer.ts`, quoted in §2.4).
- **Council panelists must not differ by system prompt.** Role/framing goes in a
  trailing message so all N share a byte-identical prefix
  (`subagent-fork-in-process/README.md`, §2.5).
- **Dynamic content lives after the stable prefix, not inside it.** Eulen's
  user-specific prompt, memory output, retrieved passages, and retrieval-scope
  state belong in a `PromptContext`-equivalent appended layer, not in the system
  prompt (`docs/subsystems/system-prompt.md`, §2.6).

Effort: low, if adopted before implementation. Impact: potentially a large
fraction of input-token cost across every fan-out surface. **Required first
step: measure prefix-cache behaviour on the actual DeepInfra route.** That
measurement also feeds the `[OPEN]` provider-permanence question — flagged, not
resolved.

### 2. `packages/llm/llm-deepseek/` is a DeepSeek integration specification Eulen should implement against directly

`[VERIFIED]` — read in `serialize.ts`, `adapter.ts`, and the package README.

The non-negotiables: `reasoning_effort` is `off|low|high|max` with `off`
serializing as `thinking:{type:'disabled'}` and never as an effort value;
assistant content is `""` and **never `null`** (a null in a durable log *bricks
every later turn of that session*); `reasoning_content` is passed back on every
reasoning-carrying turn; tool results are `role:'tool'` wire messages;
`stream_options.include_usage` is always on and `usage` precedes `finish`; the
first thinking chunk carries `reasoning_content: ""`. Plus the operational
patterns: per-request `purpose` tagging with a distinguishing header so internal
traffic is separable in the cost ledger; credentials resolved per-request from a
reference, format-checked, with errors that name the entry point and never the
key; capability rejection before any I/O.

Effort: low (a checklist against a client Eulen must write anyway). Impact: very
high — several items are session-destroying or silently cost-doubling. Note that
the adapter's `defaultContextWindow: 1000000` **touches Eulen's `[OPEN]`
context-window ceiling** and is explicitly *not* being offered as the answer.

### 3. Adopt the "Model Experience / Token effect / KV Cache effect" documentation convention

`[VERIFIED]` — present in 222 of 276 package READMEs in `deepseek-harness`.

Every module that contributes model-visible content states what the model sees,
what it costs per request, and whether it invalidates cache reuse. This converts
the founder's economic framing from an aspiration into a reviewable artifact:
the cost of a feature surfaces in the pull request, before production pays for
it. It is the cheapest item in this report and the one with the longest
half-life.

Effort: near-zero. Impact: high and compounding.

### 4. Citation grounding can be made verifiable in code, not just prompted — and visually checkable for scanned textbooks

`[VERIFIED]` — `quantmind/flows/_paper_summary.py:193–210` and
`quantmind/rag/document.py`.

Two independent findings that combine into one product advantage:

- **Enforce quotes deterministically.** quant-mind prompts for verbatim-or-null
  quotes and then *checks in code* that every quote is a literal substring of
  its cited chunk and every page is within that chunk's spans, raising on
  violation. A hallucinated citation is caught before the student sees it. This
  is the difference between Eulen's grounding promise being a claim and being a
  guarantee, and it costs a `str.__contains__`.
- **Carry visual coordinates through the index.** `ParsedChunk` holds
  `page_number` + `block_boxes` + `screenshot_path`, and
  `_printed_page_offset` maps physical to printed page numbers. For a scanned
  textbook, that means a citation can render as *"Chapter 7, p. 214"* with the
  exact region highlighted on the page image — the strongest possible form of
  "the passage, not just a title" (`EULEN_UX_BLUEPRINT.md` §6.2), and something
  no competitor in `EULEN_COMPETITIVE_LANDSCAPE.md` offers for physical textbooks.

Effort: low on the backend, medium on the frontend renderer. Impact: very high —
it strengthens the product's most load-bearing pattern. Cost-efficiency:
excellent (zero additional inference).

### 5. `deepseek-harness` should be mined, not adopted; `quant-mind` should be partially lifted, not adopted

`[VERIFIED]` on the mechanics; `[SPECULATIVE]` on the strategic call.

`dsh` is TypeScript, six days old, promises breaking changes, and its Python
entry point spawns a Node subprocess per session — a poor fit for FastAPI on
Railway with queueing-under-saturation. Take §2.3, §2.4, §2.6, §2.9 as
specification; take nothing as a dependency.

`quant-mind` is the right *ideas* on the wrong *stack* for Eulen's agent layer
(OpenAI Agents SDK), but three files are near-drop-in under MIT:
`preprocess/outline.py` (front-matter/TOC/running-header/printed-page-offset
detection — a stage Eulen's book-library plan describes in prose and does not
specify), `preprocess/clean.py` (with an Arabic-specific counterpart still to be
written), and `utils/structured_output.py` (superseded in practice by
`instructor`, but its DeepSeek-rejects-`json_schema` finding is the reason to
configure `instructor` carefully rather than trust its defaults).

The complementary Python stack that best serves Eulen from this group's
research: **`docling`** (scanned ingestion) + **quant-mind's outline/clean
heuristics** + **`llama-index` splitter/BM25** + **`rerankers`** (retrieval) +
**`instructor`** (+`json-repair`) (structured output) + **`pydantic-ai`** or
**`litellm`** (orchestration/provider abstraction) + **`ragas`** (retrieval
evaluation), with **`dspy`** as a deliberate later experiment once labelled
classifier data exists — and with the context-budgeting layer built in-house
from `dsh`'s reference design, because no Python equivalent was found.

---

## Appendix: Files read in each checkout

**`quant-mind`** (`master`): `README.md`, `pyproject.toml`,
`quantmind/preprocess/format/pdf.py`, `quantmind/preprocess/clean.py`,
`quantmind/preprocess/outline.py`, `quantmind/rag/document.py`,
`quantmind/mind/retrieval.py`, `quantmind/configs/retrieval.py`,
`quantmind/utils/structured_output.py`, `quantmind/utils/usage.py`,
`quantmind/flows/_paper_summary.py`,
`quantmind/library/_internal/retrieval_targets.py`,
`contexts/dev/harness-engineering.md`, plus the full tree listing.

**`deepseek-harness`** (`master`): `README.md`, `BENCHMARK.md`,
`docs/architecture.md`, `docs/tool-execution-pipeline.md`,
`docs/subsystems/{compaction,system-prompt,token-meter,subagent,skills,goal,agent-team}.md`,
`packages/compaction/compaction-basic/src/{config.ts,summarizer.ts,region.ts}`,
`packages/compaction/compaction-tool-result-pruner/src/config.ts`,
`packages/llm/token-meter/src/estimate.ts`,
`packages/llm/llm-deepseek/README.md`,
`packages/llm/llm-deepseek/src/serialize.ts`,
`packages/preset/persona/{README.md,src/index.ts}`,
`packages/subagent/subagent-fork-in-process/README.md`,
`packages/guard/repeat-tool-reminder/README.md`,
`packages/guard/timeout-policy/README.md`,
`packages/web/tool-web/README.md`,
`packages/skill/tool-skill/README.md`,
`packages/schedule/schedule/README.md`,
`packages/attachment/attachment/README.md`,
`packages/workflow/tool-ralph/README.md`,
`packages/goal/goal-round-driver/src/prompt.ts`,
`python/sdk/pyproject.toml`, `python/sdk/src/deepseek_harness/client.py`,
`python/sdk/src/deepseek_harness/api.py`, plus package-family listings.
