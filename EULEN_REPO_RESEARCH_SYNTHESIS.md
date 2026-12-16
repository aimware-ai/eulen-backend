# Eulen — External Repository & Package Research: Synthesis

Cross-repository technical due-diligence, commissioned to answer one question:
**how does Eulen extract the maximum practical value — direct code, adapted
ideas, or tested experiments — from eight external repositories and their
surrounding package ecosystems, and where does each finding actually attach to
Eulen's architecture?**

This document synthesizes four independent, source-level investigations. It
does not re-derive their evidence; it cross-references, deduplicates, and
ranks it. **The full evidence — file paths, line numbers, quoted source, API
responses — lives in the four sub-reports in `docs/evaluations/diligence/`.** Treat
this document as the entry point and those as the record.

> **Corrected 2026-10-17.** Three statements about `baidu/Unlimited-OCR` here and in
> `GROUP3_PIXELRAG_UNLIMITEDOCR.md` were wrong and are fixed in place. It was **never
> benchmarked** (the OCR bake-off did not score it, so nothing here was "corroborated" by the
> bake-off); issues #3 and #25 **did** receive maintainer answers ("mainly English and
> Chinese"), and #89 and #95 are the ones without one; and the ~7 GB VRAM figure is a memory
> number, not a hardware-compatibility claim — SGLang's documentation lists H100-class GPUs
> for the model's recommended serving path.

| Sub-report | Repositories covered |
|---|---|
| [`docs/evaluations/diligence/GROUP1_QUANTMIND_DEEPSEEK_HARNESS.md`](docs/evaluations/diligence/GROUP1_QUANTMIND_DEEPSEEK_HARNESS.md) | `LLMQuant/quant-mind`, `deepseek-ai/deepseek-harness` |
| [`docs/evaluations/diligence/GROUP2_SCRAPLING_AGENTREACH.md`](docs/evaluations/diligence/GROUP2_SCRAPLING_AGENTREACH.md) | `D4Vinci/Scrapling`, `Panniantong/Agent-Reach` |
| [`docs/evaluations/diligence/GROUP3_PIXELRAG_UNLIMITEDOCR.md`](docs/evaluations/diligence/GROUP3_PIXELRAG_UNLIMITEDOCR.md) | `StarTrail-org/PixelRAG`, `baidu/Unlimited-OCR` |
| [`docs/evaluations/diligence/GROUP4_PDFCN_OPENDATALOADER.md`](docs/evaluations/diligence/GROUP4_PDFCN_OPENDATALOADER.md) | `shadcn-labs/pdfcn`, `opendataloader-project/opendataloader-pdf` |

**Evidence discipline, carried forward from all four sub-reports:**
`[VERIFIED]` — read directly in source/API/paper by the researching agent.
`[INFERRED]` — a defensible conclusion from verified material, not stated as
such by the source. `[SPECULATIVE]` — plausible, untested, needs an
experiment. Where this synthesis compresses several verified facts into one
sentence, the tag reflects the weakest link in the chain.

**Scope discipline, per `CLAUDE.md` §6.2:** nothing below resolves an item
that was **[OPEN]** at the time this research was conducted —
provider/model pairing permanence, the real context-window ceiling, textbook
copyright exposure, the attachment-type allowlist, or the Arabic-academic-source
gap. Findings that *touch* one of these are flagged inline and stopped there,
and that inline framing is left as written below, as a record of this
research's own scope at the time. **Status update, 2026-08-20:** four of those
five have since been resolved by founder decision in `AIMWARE_CONCEPT.md` —
provider/model pairing (§4.2.1, now fixed to DeepInfra serving
DeepSeek-V4-Flash-0731), context-window ceiling (§4.2.3, now fixed at exactly
256K tokens), textbook copyright (§4.3.2, gated on prior legal clearance), and
the attachment-type allowlist (§4.7.6, ownership delegated to the
implementation team). Only the **Arabic-academic-source gap** remains
genuinely open. No legal opinion is offered anywhere in this document or its
sources.

---

## 1. Repo verdict matrix

| Repo | What it actually is (verified) | Verdict | Disposition |
|---|---|---|---|
| `LLMQuant/quant-mind` | Not primarily a quant-finance tool — a domain-neutral academic-document-engineering framework (page-aware PDF parsing, outline/TOC detection, citation-verified map-reduce summarization, structure-tree agentic retrieval) built on the OpenAI Agents SDK + LlamaIndex | **Retain as reference; lift specific files** | `preprocess/outline.py`, `preprocess/clean.py`, `utils/structured_output.py` are near drop-in (MIT) |
| `deepseek-ai/deepseek-harness` | A full agent-harness product (Cordis plugin framework, TypeScript), 6 days old at research time, explicit dev-preview with breaking changes promised; Python entry point is a subprocess bridge to a bundled Node binary | **Mine as specification; do not adopt as a dependency** | `packages/llm/llm-deepseek/` is DeepSeek's own integration spec — implement against it directly |
| `D4Vinci/Scrapling` | Real, serious, BSD-3, four-layer scraping framework (parser / fetchers / spider engine / MCP server); headline "adaptive element relocation" feature verified in full | **Adopt selectively** | Lift `_sanitize_for_ai`, `AutoThrottle`; the headline feature fits recurring agent-task monitoring only, not Deep Research |
| `Panniantong/Agent-Reach` | **Not an agentic framework** — an installer/health-doctor CLI + a markdown Skill routing table; MCP server exposes one tool (`get_status`); web reading is `curl https://r.jina.ai/URL` | **Do not integrate** | Retain three *patterns*: SSRF guard, credential scrubbing, four-state capability honesty |
| `StarTrail-org/PixelRAG` | A serious, peer-reviewed (Berkeley-authored) production pipeline proving page-image retrieval beats text-chunk retrieval on table/figure-heavy content, at token parity — but its cost lever (LoRA compression) requires training | **Retain as reference; document the alternative, don't switch** | Lift the provenance/address schema and lazy-reconstruction pattern as ideas; the pipeline itself doesn't fit Eulen's scanned-book, no-training constraints |
| `baidu/Unlimited-OCR` | A genuinely SOTA (English/Chinese) long-horizon document-parsing VLM (R-SWA constant-KV-cache decoding) — with **zero documented Arabic support**, a verified RTL failure report on a sibling script (Hebrew), and **no benchmark by Eulen** (it is not among the engines the OCR acceptance gate scored) | **Do not adopt on current evidence; test if curious** (its documented SGLang serving path targets H100-class GPUs, not a ~7 GB card) | A Baidu sibling (PaddleOCR-VL) has the Arabic evidence this repo lacks |
| `shadcn-labs/pdfcn` | **A PDF generator** (React → PDF via Takumi/Forme WASM), not a viewer/parser/annotator as the assignment's premise assumed; 9 days old, zero RTL/Arabic code, inline docs describe a renderer (`@react-pdf/renderer`) it doesn't actually use | **Do not adopt yet; three ideas are portable now** | `inspect-pdf.ts` triage function, the point↔pixel unit-boundary discipline, the renderer-agnostic dual-base pattern |
| `opendataloader-project/opendataloader-pdf` | A real, substantial (Hancom-backed, open-core) PDF→structured-data pipeline built on veraPDF's WCAG accessibility engine; bounding box + page number on every element; **zero bidi/RTL in its deterministic Java core**, Arabic support exists only as a transitive OCR-extra dependency | **Test the Arabic path before any adoption decision; several ideas are portable regardless** | The bounding-box output contract, the per-page extraction-confidence gate, and the triage-with-published-precision discipline are the durable value |

**The single most consequential meta-finding across all eight repos:** two of
the four group assignments' working premises were factually wrong on
inspection — `Agent-Reach` is not an agentic framework, and `pdfcn` is not a
PDF viewer/parser. Both corrections were caught only because the research
agents read source code rather than trusting names and READMEs. **This is
itself a transferable lesson**: treat repository names and descriptions as
hypotheses, not facts, before any integration decision — the discipline that
found this is worth keeping as a standing practice for future due-diligence.

---

## 2. The cross-cutting findings that matter most

Ranked by practical value × impact ÷ effort, deduplicated and merged across
all four groups. Each states what it is, exactly where it attaches to Eulen,
the benefit, and the disposition (integrate directly / adapt as idea / test
experimentally / retain as reference).

### 2.1 — Citation-grounding can be made *structurally guaranteed*, not just prompted — and an end-to-end implementation now exists on paper

**This is the highest-value convergent finding in the entire research effort,
because three unrelated groups independently arrived at the same architecture
from three different repos.**

`EULEN_UX_BLUEPRINT.md` §6.2 calls citation/grounding *"the single most
load-bearing pattern in the whole product"* and requires *"the passage, not
just a title … exactly where the claim came from."* Across the four reports:

- **quant-mind** (`quantmind/flows/_paper_summary.py`) enforces citation
  correctness **in code, not just in the prompt**: every quote is checked to
  be a literal substring of its cited chunk, and every page is checked to be
  within that chunk's source spans, raising on violation. A hallucinated
  citation is caught before the student ever sees it. `[VERIFIED — Group 1]`
- **PixelRAG** and **Unlimited-OCR** both independently converge on
  **rectangle-addressed provenance**: PixelRAG's `Hit` carries
  `(article_id, tile_index, y_offset, tile_height, article_pages)`;
  Unlimited-OCR emits coordinates normalized to 0–1000 with page delimiters.
  Neither Eulen document currently requires OCR to emit bounding boxes —
  §6.2's citation promise silently depends on it. `[VERIFIED — Group 3]`
- **opendataloader-pdf** emits a bounding box + page number **on every single
  parsed element** (`[left, bottom, right, top]` in PDF points), plus
  `caption.linked content id` and `previous/next table id` for split tables.
  `[VERIFIED — Group 4]`
- **`@anaralabs/lector`** (MIT, discovered during the complementary-package
  sweep for Group 4, not one of the eight assigned repos) is a headless React
  PDF viewer — open-sourced by **Anara, a competitor Eulen has already
  researched** (`docs/evaluations/competitors/ANARA_RESEARCH.md`) — whose public type
  `HighlightRect = {pageNumber, top, left, height, width}` and
  `scrollToHighlightRects()` API compose **directly** with opendataloader-pdf's
  bounding-box output via a documented coordinate transform (PDF-point,
  bottom-left origin → percent, top-left origin). `[VERIFIED — Group 4]` It is
  genuinely headless (built on `@radix-ui/react-slot`, the same composition
  contract shadcn/ui itself uses), so it satisfies Eulen's shadcn/ui
  exclusivity constraint. Its Arabic/RTL story is inherited for free: it
  renders through `pdf.js`, which implements the Unicode Bidirectional
  Algorithm itself (`mozilla/pdf.js/src/core/bidi.js`) — **the only project
  examined across all four groups with a credible Arabic story, earned by
  delegation rather than by its own code.** `[VERIFIED — Group 4]`

**End-to-end recipe, assembled from three independent sources:** store
`(doc_id, page, bounding_box)` on every retrieval chunk at ingestion (from
whichever OCR/parse engine wins the Arabic bake-off, §2.6 below); enforce the
verbatim-substring citation check in code at generation time (quant-mind's
pattern); render the chunk's citation as a clickable rectangle on the actual
page image via lector's `scrollToHighlightRects`. This is not merely "the
passage, not just a title" — it is **the passage, highlighted on the actual
page**, which no competitor in `EULEN_COMPETITIVE_LANDSCAPE.md` offers for
physical textbooks.

**Disposition:** adapt the schema now (cheap, expensive to retrofit); prototype
the coordinate transform early — it constrains the chunk schema for the whole
book library. **Effort:** ~1 week for a working prototype. **Impact:** very
high — it upgrades the product's single most load-bearing UX pattern from a
promise to a guarantee. **Cost-efficiency:** excellent — every piece is
permissively licensed (MIT/Apache-2.0) and already written; the runtime cost
is `str.__contains__` plus metadata already produced by the parse stage.

*Caveats to settle in the prototype, all cheap if handled up front:* page
rotation (`/Rotate`), `CropBox` vs. `MediaBox` origin, and reconciling bbox
coordinate spaces when OCR (not native parsing) produced the box.

### 2.2 — KV-prefix-cache discipline is the highest-leverage *economic* lever available, and it is a design-time decision, not an optimization pass

`[VERIFIED as mechanism — Group 1; INFERRED in application to Eulen;
SPECULATIVE in magnitude until measured on DeepInfra]`

`deepseek-harness`'s own compaction summarizer is built as a genuine prefix of
the last routed request — the summarization instruction is appended as a
**trailing user message**, not a distinct system prompt, specifically so the
provider's KV cache is reused instead of invalidated. The same document states
explicitly that a per-child persona (i.e., a role given via system prompt)
**invalidates the shared prefix before inherited history.**

Three concrete rules fall out, all cheap now and expensive to retrofit later:

1. **Auxiliary calls append, never prepend.** Compaction, memory extraction,
   title generation, Deep Research planning, and Council cross-review should
   each replay the unchanged system prompt + tools + history and add one
   trailing user message.
2. **Council panelists must not differ by system prompt.** Eulen's Council
   fans out N independent takes from the same base model with different
   roles/framings (`EULEN_UX_BLUEPRINT.md` §7.6). The obvious implementation —
   a different system prompt per panelist — makes every panelist pay full
   uncached input price on the shared question, because the divergence sits
   *before* the shared content. Giving each panelist its role as a **trailing
   message** instead lets N−1 of them hit a warm prefix cache. This is
   potentially a large fraction of Council's input-token cost, since Council
   is both Escape-exclusive and the most token-hungry surface in the product.
3. **Dynamic content lives after the stable prefix, not inside it.** Eulen's
   stated stack — "system prompt → user-specific prompt → context knowledge →
   contextual memory layer" — reads naturally as four system-prompt layers.
   `deepseek-harness`'s design says the last three belong on the far side of
   the cache boundary, materialized as a durable user-role snapshot appended
   after retained history, re-logged only when it changes.

**This directly operationalizes the founder's own economic framing** ("better
results at equal-or-fewer tokens, or accept more tokens only when the gain is
economically justified") **into an enforceable architectural rule** rather
than an aspiration.

**Disposition:** adapt as idea, then test experimentally — measure
cached-vs-uncached input tokens for a multi-panelist Council run under both
prompt layouts, on the actual DeepInfra route, before committing. **This
measurement also feeds the `[OPEN]` provider-permanence question** (prefix-cache
pricing and semantics are a real provider-selection criterion Eulen's current
economics model may not price) — flagged, not resolved. **Effort:** low if
adopted before implementation, expensive to retrofit. **Impact:** potentially a
large fraction of input-token cost across every fan-out surface in the product.

### 2.3 — DeepSeek's own team has published the exact wire-contract Eulen needs, and several items are session-bricking bugs waiting to be shipped

`[VERIFIED — Group 1, `packages/llm/llm-deepseek/`]`

There is no first-party DeepSeek Python chat SDK — the intended integration
path is the `openai` package (or `litellm`) pointed at the served endpoint,
which means **no library will implement these rules for you**:

- **Reasoning effort is `off | low | high | max`**, not symmetric with Eulen's
  Low/Medium/High dial — a genuine three-way mapping decision Eulen has not
  yet made, and `off` (never crossing the wire as an "effort") is a real, cheap
  state that internal classifier/memory-lifecycle calls almost certainly want
  and that Eulen's current vocabulary has no name for.
- **Assistant content must be `""`, never `null`.** A null in a durable
  session log **bricks every later turn of that session** — this is a
  production-killing bug that is trivial to ship by accident and only
  discovered downstream.
- `reasoning_content` must be passed back on every reasoning-carrying turn;
  tool results are `role: 'tool'` wire messages, not folded into user turns;
  streaming requires `stream_options.include_usage: true` always on, with
  `usage` preceding `finish`.
- **Per-request `purpose` tagging with a distinguishing transport header** so
  internal traffic (compaction, routing classification, memory-lifecycle
  judgments, title generation, Council cross-review) is separable from
  user-visible generation in the cost ledger — directly needed to validate
  Eulen's credit model (1 credit ≈ 1 Low-reasoning message) against actuals,
  which currently has no verification mechanism.
- Credential hygiene matching Eulen's own stated rule: keys resolved
  per-request from a reference (never a literal), format-checked, with errors
  naming the failing entry point and never the key itself.
- **Image/attachment degradation pattern worth copying directly:** a byte
  budget on accumulated base64 payload, with the **oldest images replaced by an
  explicit model-visible placeholder** when history exceeds it, rather than a
  hard failure — and capability checks (text-only model rejects image input)
  happen *before* any credential, attachment, or network I/O.

**Disposition:** integrate directly as behavioral specification — Eulen's
FastAPI DeepSeek client should be written against this checklist on day one,
not discovered through production incidents. **Effort:** low (a checklist
against a client Eulen must write regardless). **Impact:** very high. Note
that the adapter's default context-window figure **touches the `[OPEN]`
context-window ceiling question** and is explicitly not offered as an answer —
Eulen is served by DeepInfra, not `api.deepseek.com`, and a third-party route
imposes its own limits that must be measured directly.

### 2.4 — Eulen has no retrieval-side content-safety layer, and the fix is ~250 lines from three permissively-licensed sources

`[VERIFIED — Group 2]` Every prompt-injection discussion found anywhere in
`eulen-backend/`'s root documents treats it as a **user-authored-content**
problem (Skills, memory). **Not one document addresses injection arriving
inside content Eulen itself fetches** — and Deep Research's entire value
proposition is putting scraped stranger text directly adjacent to the system
prompt. There is likewise no SSRF posture and no robots.txt posture specified
anywhere, in a system whose defining Deep Research mechanic is "the model
picks a URL and the server fetches it."

Three components, all permissively licensed, close this:

| Component | Source | License | What it does |
|---|---|---|---|
| `_sanitize_for_ai` | Scrapling `core/shell.py` | BSD-3 | Strips CSS-hidden elements, `aria-hidden`, `<template>`, zero-width Unicode, control chars — i.e. content deliberately hidden from a human reader but visible to a model |
| `normalize_public_http_url` | Agent-Reach `utils/url.py` | MIT | SSRF guard: rejects userinfo, malformed hosts, blocklisted internal suffixes, and legacy IPv4 spellings (`0x7f.1`, `2130706433`) that `ipaddress.ip_address()` alone would miss |
| 3-tier anti-bot/block detection | crawl4ai `antibot_detector.py` | Apache-2.0 | Structural + phrase + integrity detection across ~9 anti-bot vendors, so Eulen never spends inference tokens summarizing — or worse, **citing** — a Cloudflare interstitial as a grounded source |

A fourth, smaller pattern from Agent-Reach — routing every tool exception
through credential-scrubbing before it reaches the model — is worth adopting
wholesale given that Eulen's conversations are retained **indefinitely**.

**Known gap in the SSRF guard as found:** it validates the hostname but does
not re-check the resolved IP at connect time, so it does not stop DNS
rebinding (a public hostname whose A record resolves to a cloud metadata
endpoint) — a real threat for a service on Railway. Eulen's version needs
resolve-then-validate-then-pin, or an egress proxy enforcing the same policy
at the network layer.

**Disposition:** integrate directly as code, at the single choke point where
any externally-fetched content becomes model-consumable text.
**Effort:** low (hours to a day, including the DNS-rebinding hardening).
**Impact:** high — this closes a named-scope MVP security requirement
(`CLAUDE.md` §4.15 prompt-injection defense) that currently has no retrieval-side
implementation anywhere in Eulen's plan. **Cost-efficiency:** excellent — pure
regex/XPath/stdlib, zero tokens, and it *reduces* token count.

### 2.5 — Boilerplate-stripped extraction is the single cheapest token lever found in this entire research effort

`[VERIFIED benchmark — Group 2; INFERRED savings]` `trafilatura` 2.2.0
measures F-score 0.924 / precision 0.906 on a 990-document benchmark, against
Scrapling's own approach (tag-dropping with no boilerplate scoring at all).
The difference is navigation, cookie banners, related-article rails, and
footers — plausibly 40–70% of a typical fetched article's tokens. Because
Eulen budgets context as **one shared pool** across system prompt, user
prompt, RAG passages, memory output, and history, every one of those tokens is
not only billed but actively competing against retrieval and memory content
for the same 128K–200K window.

Recommended pipeline order (deduplicated from Group 2's analysis):
`fetch → antibot/block gate (§2.4) → _sanitize_for_ai (§2.4) → trafilatura.extract → chunk`.
A second, query-aware pass — crawl4ai's `BM25ContentFilter` — can cut further,
but should be tested against citation quality first: over-pruning would remove
the surrounding context a passage needs to remain checkable under §6.2.

**Disposition:** integrate `trafilatura` directly (very low effort, high
impact, excellent cost-efficiency — arguably the best token-per-dollar change
identified anywhere in this research); test `BM25ContentFilter` experimentally.

### 2.6 — Eulen needs a written Arabic OCR acceptance gate before any engine is chosen, and the evaluation assets already exist off the shelf

`[VERIFIED across Groups 3 and 4]` This is the most consequential *process*
finding in the whole research effort, because it is currently a silent gap:
`AIMWARE_CONCEPT.md` §4.2 names OCR as a pipeline step with **no engine
selection criteria and no Arabic acceptance bar**, and — separately — no
retrieval-quality evaluation harness of any kind is specified anywhere in
Eulen's documents.

**The evidence that this gap is dangerous, not hypothetical, consolidated
across both document-processing groups:**

- **Neither `Unlimited-OCR` nor `opendataloader-pdf`'s deterministic core has
  any demonstrated Arabic competence.** Unlimited-OCR publishes no language
  list at all, has four open GitHub issues asking about language support
  (the maintainer answered two of them, #3 and #25, with "mainly English and
  Chinese"; the other two, #89 and #95, have no response), and has a
  **verified RTL failure report on a sibling script** (issue #90: Hebrew text produces a
  hallucinated token while Latin text on the same image reads correctly — the
  signature of a script the decoder was never trained on).
  `opendataloader-pdf`'s Java core has **zero bidi handling**; every grep hit
  for "Arabic" in its source is Arabic *numerals* (list numbering), not
  Arabic script. Its only Arabic path exists as a transitive dependency
  (`python-bidi`, pulled in only because `easyocr` depends on it) under an
  optional `[hybrid]` extra — meaning Arabic support in that repo actually
  belongs to Docling/EasyOCR, not to OpenDataLoader itself.
- **`pdfcn` has zero RTL/bidi/Arabic code**, and its documented base-14 fonts
  (Helvetica, Times-Roman, Courier) have no Arabic glyph coverage at all.
- **A sibling model from the same vendor as one of the assigned repos has the
  evidence that repo lacks.** `PaddleOCR-VL` (Baidu, Apache-2.0, 0.9B) is the
  **only model examined across all four groups with a published, quantified
  Arabic document-parsing number**: Arabic edit distance **0.122**, versus
  Qwen2.5-VL-72B's 0.405 and MinerU2.5's catastrophic 0.978.
- **`pypdf` ships an explicit `rtl-text` extra** pulling in `arabic-reshaper`
  — a small, telling signal that Arabic handling is a recognized, distinct
  concern in the Python PDF ecosystem, not an edge case.
- **`pdf.js` (and by extension `@anaralabs/lector`, §2.1) implements the
  Unicode Bidirectional Algorithm itself** — meaning *reading* Arabic PDFs in
  a browser is a solved problem, while *parsing* them into high-quality
  retrieval chunks is not solved by any repo examined in this research.

**Two ready-made evaluation assets exist and cost almost nothing to stand up:**
**KITAB-Bench** (ACL 2025, 8,809 samples, 9 domains including handwriting and
21 chart types) and **Misraj-DocOCR** (400 expert-verified Arabic images).
Neither requires building anything from scratch. Paired with ~20–30 real
scanned Jordanian textbook pages (including phone-camera captures, per
`EULEN_UX_BLUEPRINT.md` §4.2) plus ~10 digital Arabic PDFs, this becomes a
complete acceptance gate scoring reading order, text fidelity, and table
structure — using `pdfplumber`'s char-level output as the measurement harness.

**Candidates worth including in the bake-off**, ranked by evidence strength:
`PaddleOCR-VL` (only quantified Arabic number found), `QARI-OCR` (Arabic
specialist, WER 0.160/CER 0.061 on diacritically-rich text, but trained
heavily on synthetic data), `Baseer` (Arabic document→Markdown, closest
published match to Eulen's actual task shape), `Docling` (called directly,
bypassing the Java layer — see §2.9 below), and `Surya`/`RapidOCR` as the
low-cost OCR-tier candidates (with `Surya`'s **OpenRAIL-M weight license and
$5M revenue cap flagged as a real licensing constraint**, not just a technical
one — see §2.8).

**Disposition:** run this experiment before any other document-processing
decision in this report. **Effort:** 3–4 days including harness construction.
**Impact:** foundational — it is the difference between a corpus that works
and a corpus that silently doesn't, and it decides Eulen's entire ingestion
stack. **Cost-efficiency:** the single highest-value item in this entire
research effort, because the alternative is discovering the failure after the
book library is built.

### 2.7 — Two ingestion-quality gates are missing from Eulen's pipeline spec, and both are near-free to add

`[VERIFIED mitigation patterns — Groups 3 and 4; INFERRED as gaps in Eulen's
current spec]`

1. **Per-page extraction-confidence, computed cheaply, driving a routing
   decision.** `opendataloader-pdf`'s `replacementCharRatio >= 0.3 → route to
   OCR fallback` (a measured, published, ~free-to-compute signal that a PDF's
   CID-keyed fonts lack `ToUnicode` mappings) is one axis of a pattern Eulen's
   book library needs on several axes: characters-per-page floor, glyph
   coverage against the page's declared script, image-area ratio,
   tagged-vs-untagged. Two supporting disciplines travel with it and are
   independently worth adopting: **flag rather than delete** (mark suspect
   content and decide at the retrieval boundary, where context exists, rather
   than dropping it silently at parse time), and **publish your own
   precision/recall for the routing decision** — `opendataloader-pdf`'s own
   triage runs at ~42% precision / 95% recall, meaning over half its expensive
   backend calls are provably wasted, and the project says so in its own
   repo. Eulen should instrument its own OCR/VLM routing the same way from day
   one, because that ratio *is* the ingestion cost model.
2. **Repetition/degeneracy detection on OCR output.** `Unlimited-OCR` ships
   `no_repeat_ngram_size=35` as an explicit mitigation for a real, verified
   failure mode of dense-page VLM-OCR: silent repetition collapse. Nothing in
   `AIMWARE_CONCEPT.md` §4.2's "text cleaning" step defends against this, and
   a silently duplicated paragraph poisons a retrieval index invisibly —
   it will not throw an error, it will just quietly degrade answer quality.

A third, related gap: **`AIMWARE_CONCEPT.md` §4.2 describes the OCR pipeline
linearly, with no branch for born-digital vs. scanned PDFs.** PyMuPDF-class
direct text extraction is free and exact for born-digital sources (a real
fraction of Jordanian university material); spending OCR/VLM compute on a
document that already has a text layer is pure waste. This branch should
happen before any GPU-second is spent.

**Disposition:** adapt as idea, adopt into the pipeline spec now — this is
schema and pipeline-order work, cheap while the pipeline exists only on paper
and expensive to retrofit after ingestion is running. **Effort:** low.
**Impact:** medium-high individually, high in aggregate — these are the
quality/cost dials for the entire book library.

### 2.8 — A consolidated licensing risk register: five landmines found across the four groups, none of them in the two assigned repos

Every one of these is a **real, verified fact about a package Eulen would
otherwise adopt on capability alone** — surfaced only because the research
went past the top-level pitch to the license file.

| Package/service | License reality | Where it would enter Eulen | Risk |
|---|---|---|---|
| **Firecrawl server** (already native infra) | SDK is MIT; the **server itself is AGPL-3.0** | Web Search / Deep Research | Calling the hosted API is unencumbered. **Self-hosting the server** to control cost or data flow would raise AGPL §13 network-use questions — a real decision point that should be recorded explicitly, not discovered later |
| **PyMuPDF / `pymupdf4llm`** | **AGPL-3.0 or a paid Artifex commercial license** — no free-and-permissive option | Any PDF backend using the fastest, most complete Python PDF library | Real exposure for a hosted service. Notably, `opendataloader-pdf`'s own benchmark scores `pymupdf4llm` weakest on structure (0.401 table score) — meaning the license risk isn't even offset by best-in-class quality |
| **Surya / Surya 2 / Marker / Marker 2** (same vendor, Datalab) | Code is Apache-2.0; **model weights are a modified OpenRAIL-M license, free only for research/personal use and companies under $5M funding or revenue** | The two strongest candidates for a fast, Latin-and-possibly-Arabic OCR tier | A real licensing decision for a commercial product past the revenue threshold, not just a technical evaluation. Must be flagged to founders before either is adopted at production scale |
| **MinerU** | **AGPL-3.0** | A strong general document-parsing candidate (leads OmniDocBench on several axes) | Same network-use exposure class as Firecrawl's server; a hosted product calling it in-process needs a founder decision |
| **`llama-parse`** | Proprietary hosted service, per-page pricing | A tempting drop-in parsing API | **Architectural rejection, not a quality one**: sending scanned, potentially copyrighted textbooks to a third-party cloud parser adds a new data-egress surface directly on top of the already-**[OPEN]** textbook copyright exposure, and per-page pricing scales linearly with a corpus Eulen intends to grow |

**Disposition:** record this table (or an equivalent) explicitly in whatever
document eventually governs Eulen's dependency choices, so each of these is a
founder decision made once, deliberately — not five separate surprises
discovered independently by different engineers months apart.

### 2.9 — Choose Docling directly over `opendataloader-pdf`'s Java orchestration layer, unless the bounding-box contract and filters prove decisive in the Arabic bake-off

`[INFERRED from verified facts — Group 4]` `opendataloader-pdf`'s *own*
published benchmark rates Docling (0.882 overall, 0.887 table, MIT) above its
own local mode (0.831 overall, **0.489 table** — the weakest table score in
its own comparison table), and its own top score (0.907, "hybrid" mode) is
achieved **by calling Docling** as a backend. Adopting `opendataloader-pdf`
means adding a JVM to a Python/FastAPI stack, with **no daemon mode** — every
`convert()` call spawns a fresh JVM process, a fact the project's own
speed-experiment log contradicts by proving (on the very same corpus) that a
resident-process worker is 3.3× faster than per-call startup.

What `opendataloader-pdf` still uniquely and verifiably offers, independent of
this recommendation: the bounding-box-on-every-element output contract (§2.1),
the visually-hidden-content security filters (§2.4), native Tagged-PDF
auto-tagging (a genuine differentiator neither Docling nor pdfcn offers for
*accessible* export), and the triage-with-published-precision discipline
(§2.7) as a reusable *idea*, independent of its Java implementation.

**Disposition:** treat Docling as the presumptive primary parsing engine and
`opendataloader-pdf` as a challenger that must earn the JVM — decide on
measured evidence from the Arabic bake-off (§2.6) plus a bounding-box-fidelity
comparison, not on the benchmark table alone (it is vendor-published; the
*ordering* is a hypothesis). **Effort:** folded into §2.6's experiment.
**Impact:** high — it is an infrastructure-shape decision (does the ingestion
image need a JVM at all) as much as a quality one.

### 2.10 — Deep Research needs a stop condition and a query-planning cost model; both exist off the shelf at zero inference cost

`[VERIFIED algorithm — Group 2; INFERRED fit and calibration needs]` The
hardest engineering question in Eulen's Deep Research feature
(`EULEN_UX_BLUEPRINT.md` §6.3) is *when to stop* — and the naive answer (ask
the model after every batch "do we have enough yet?") is exactly the
token-burning pattern the founder's stated economic discipline exists to
prevent, and it scales linearly with crawl depth.

`crawl4ai`'s `StatisticalStrategy.calculate_confidence` computes a stop signal
from **term statistics alone, with no LLM and no embeddings**:
`confidence = 0.4·coverage + 0.3·consistency + 0.3·saturation`, where
saturation (`1 − recent_new_term_rate / initial_new_term_rate`) is the
diminishing-returns signal that most directly answers "are we still learning
anything new." The weights and threshold (`0.7` default) are unvalidated
defaults, not laws, and must be calibrated against Eulen's own corpora — the
coverage term is purely lexical, a known weakness for **Arabic morphology**,
where surface term-frequency is a poor coverage proxy and either lemmatization
or a fallback to the embedding strategy is needed.

**Disposition:** test experimentally, then adapt as idea — port the small
(~120-line) `StatisticalStrategy` class rather than vendoring the full
1,922-line module, and calibrate in both languages before shipping.
**Effort:** medium (port is small, calibration is the real work). **Impact:**
high — it is the core algorithm of a flagship, tier-gated feature.
**Cost-efficiency:** excellent — its entire purpose is avoiding inference
calls that Eulen would otherwise pay for on every batch.

### 2.11 — Firecrawl's `read_paper` returns exactly the citation primitive §6.2 requires, from a capability already paid for and currently under-exploited

`[VERIFIED API — Group 2; INFERRED significance]` Per the original briefing,
Elicit's raw API (`POST /search/papers`, `/search/trials`) returns structured
metadata and abstracts only — no LLM-generated synthesis field, and critically,
**no passage-level grounding**. Firecrawl — already native infrastructure in
Eulen's design for web scraping — ships `read_paper(id, question, k)`, which
returns *the passages inside a paper that answer a specific question*, over an
index of ~43M abstracts (PubMed/bioRxiv/medRxiv/arXiv). That is precisely the
"the passage, not just a title" primitive §6.2 requires, from a vendor already
in the stack for an unrelated purpose.

**Necessary caveats that must travel with this finding:** coverage is ~90%
biomedical/life-sciences plus arXiv — wrong-shaped for most Jordanian
university majors (law, business, engineering, humanities, education), so it
supplements Elicit rather than replacing it; it has **no Arabic coverage**,
leaving the verified Arabic-academic-source gap untouched; research methods
return raw camelCase dicts rather than the SDK's typed models, a real
integration gotcha the vendor documents but does not fix; and **the Firecrawl
server is AGPL-3.0 while the SDK is MIT** (§2.8) — calling the hosted API
carries no obligation, but this newly-surfaces a decision point if self-hosting
is ever considered.

**Disposition:** test experimentally, urgently — run `search_papers` /
`read_paper` against a realistic sample of Jordanian-curriculum queries in
**both** English and Arabic, and measure recall against Elicit on the same
set, before deciding whether it is a complement, a fallback, or unused.
**Effort:** low (an afternoon; the SDK is already a dependency).
**Impact:** potentially very high — it bears on the routing layer's
Elicit-invocation decision and on Deep Research's source set.

### 2.12 — "Configuration is not availability": a four-state honesty vocabulary that protects §6.2 one layer down the stack

`[INFERRED generalization — Group 2]` Agent-Reach's most valuable contribution
is not code but a design discipline, stated in its own source comments: never
claim a source is available on the strength of configuration alone;
distinguish "unavailable," "present but broken," "deliberately not checked,"
and "verified working" as four different states deserving four different
honest messages (its `Channel.check()` returns `'ok' | 'warn' | 'off' |
'error'`, and `active_backend: null` explicitly means "deliberately not
probed," never "unavailable").

`EULEN_UX_BLUEPRINT.md` §6.2 forbids answering ungrounded while "looking
equally confident either way" — but that discipline currently applies only to
*content*. Eulen's retrieval layer has the identical problem one layer down, in
*capability*: when the university+major silo returns nothing, "no such silo
exists for your university," "the silo exists but the index is empty," "the
silo has content but nothing matched," and "the retrieval service errored" are
four different truths. Collapsing them into "I couldn't find anything" is
exactly the ungrounded-confidence failure §6.2 forbids, relocated to a layer
nobody is currently watching — and the same question applies when Elicit is
unreachable mid-Deep-Research.

**Disposition:** adapt as idea — give Eulen's retrieval silos and web/Elicit
tools an explicit health/availability state machine with this four-way
vocabulary, and surface the distinction in the grounding UX rather than
collapsing it. **Effort:** low-medium (a design decision plus plumbing).
**Impact:** high — it protects the blueprint's own self-declared most
load-bearing pattern. **Cost-efficiency:** excellent — zero token cost.

### 2.13 — Pixel-space retrieval is real, peer-reviewed evidence that OCR-then-chunk discards signal on exactly the content type a STEM textbook is made of — this should become a documented open question, not stay a silent default

`[VERIFIED evidence — Group 3; INFERRED implication]` PixelRAG's verified,
peer-reviewed numbers (Berkeley-authored, arXiv:2606.28344) show **+9.1 points
on table-evidence questions and +7.9 on paragraph-evidence questions** versus
text-chunk retrieval, at **token parity** (~875 visual tokens per tile vs. a
1024-token text chunk baseline, deliberately matched). This is a serious
argument that text extraction destroys retrievable signal on tables, figures,
and dense layout — most of a science or engineering textbook.

Three things correctly stop this from being a recommendation to switch, and
all three are stated plainly so this finding is not misread as closing an
open question:

1. **PixelRAG's win is measured end-to-end with a vision-capable reader
   consuming pixels.** Eulen's served model is text-only. Adopting pixel-space
   *reading* would require a vision-capable served model, which directly
   touches the **[OPEN]** provider/model pairing question — **not resolved
   here.**
2. **§6.2's citation contract wants verbatim, quotable text.** Pixels are not
   quotable on their own; a pure-pixel retrieval layer satisfies a
   screenshot-of-the-source citation contract, not a verbatim-quote one. These
   are different products.
3. **PixelRAG's own headline cost advantage depends on LoRA-based compression
   training**, which `AIMWARE_CONCEPT.md` §4.2.1's "no training of any kind"
   forecloses absolutely. The base (un-fine-tuned) checkpoint is the only row
   Eulen could actually access, and it is meaningfully weaker than the
   fine-tuned numbers above.

**What Eulen *can* take without touching the open provider question:**
pixel-space embeddings for *retrieval ranking only*, paired with OCR'd text
for *citation and reading* — a hybrid PixelRAG itself never evaluates. At
Eulen's likely corpus scale (~500K page images, versus PixelRAG's 30M tiles),
**late-interaction visual retrieval (ColPali/ColQwen2.5-class models) is
affordable where it was not for PixelRAG** — PixelRAG chose single-vector
retrieval specifically because late interaction was infeasible at their scale,
a constraint that does not bind Eulen.

**Disposition:** document, don't switch. Record in whatever document
eventually governs the book-library pipeline that OCR-then-chunk was chosen
**without a documented comparison** against visual retrieval, and that a
bounded hybrid experiment (visual embeddings for ranking, OCR text for
quoting) remains untested. Run it as a scoped experiment on ~50 books, in both
languages. **Effort:** medium (1–2 weeks). **Impact:** potentially large for
STEM-heavy majors; at minimum it closes a real, currently-unexamined reasoning
gap in the architecture.

### 2.14 — Structured output from DeepSeek needs a documented fallback, and `instructor` supersedes the hand-rolled version — but only if configured with the failure mode quant-mind found

`[VERIFIED — Group 1]` `quant-mind`'s `utils/structured_output.py` documents
and handles a real, named failure: **some LiteLLM-routed providers (DeepSeek
included) reject `response_format={"type":"json_schema"}` outright at request
time.** Its fallback — retry once in JSON-object mode with the schema inlined
into the instructions, then validate locally with Pydantic — is a working,
production pattern, but the general-purpose Python package `instructor`
(1.15.4) already implements strict-mode/JSON-mode/tool-mode selection with
validation-error retry, and is the better long-term dependency. **The value of
quant-mind's finding is not the code, but the specific failure mode it
documents**, which must be verified empirically against Eulen's actual
DeepInfra route before trusting `instructor`'s default mode-selection to
handle it silently and correctly.

This structured-output need is not hypothetical or singular — Eulen has **at
least four places** that need reliable structured output from DeepSeek with no
fine-tuning available: the grounding-need router, the Deep Research escalation
threshold, the memory ADD/UPDATE/DELETE/NOOP lifecycle judge, and Council's
cross-review pass.

**Disposition (current, 2026-12-15):** JSON-object mode with the schema
inlined, `json-repair`, then Pydantic validation. The failure mode was
reproduced on the served DeepSeek route, which refuses `json_schema` on every
call, so `instructor` was removed and no `json_schema` request is made
(`EULEN_BACKEND_ARCHITECTURE.md` §32.10). **Effort:** trivial. **Impact:** high — several of
Eulen's core routing/lifecycle decisions depend on this working reliably.

### 2.15 — `dspy` is the correctly-shaped "no fine-tuning" lever for Eulen's small, high-volume internal classifiers

`[INFERRED — Group 1]` Eulen cannot fine-tune the served model
(`AIMWARE_CONCEPT.md` §4.2.1). `dspy`'s entire premise — raising a *fixed*
model's task performance by optimizing prompts and few-shot demonstrations
against a measurable metric, compiled offline — is the only lever this
constraint leaves available for improving accuracy rather than just prompting
harder by hand. The natural targets are exactly the small, crisp, high-volume
classifiers named throughout this report: grounding-need routing, Deep
Research escalation, and the memory lifecycle judge. Each runs on every turn,
so a few points of accuracy compounds across the entire cost base.

**Caveats:** it needs labelled data Eulen does not yet have, and it must be
used as an **offline compiler producing a frozen prompt artifact**, never as a
runtime dependency on the request path.

**Disposition:** test experimentally once labelled data exists for at least
one of the three target classifiers. **Effort:** medium-high (data collection
is the real cost). **Impact:** high, and directly on-thesis for a
no-fine-tuning product. **Cost-efficiency:** high once the labelled-set cost is
amortized across the classifier's lifetime.

### 2.16 — The "Model Experience / Token effect / KV Cache effect" documentation convention is the cheapest, longest-lived finding in this entire research effort

`[VERIFIED — Group 1]` 222 of 276 package READMEs in `deepseek-harness`
contain a mandatory `## Model Experience` section stating, for that component:
exactly what text it puts in front of the model, what that costs per request,
and whether it invalidates prefix-cache reuse. This is not documentation
flourish — it is the mechanism by which the founder's stated economic
framing ("better results at equal-or-fewer tokens, or accept more tokens only
when the gain is economically justified") becomes **reviewable and
enforceable in code review**, rather than remaining an aspiration nobody
checks. The cost of a feature surfaces in the pull request, before production
pays for it.

**Disposition:** adopt directly as a required convention for any Eulen backend
module that contributes model-visible content. **Effort:** near-zero.
**Impact:** high and compounding — this is the only item in the whole research
effort with a genuinely open-ended payoff horizon.

### 2.17 — Recurring agent-task monitoring needs an honest failure state for "the page structure changed," and adaptive element relocation is a credible (narrow) answer

`[VERIFIED feature, INFERRED fit — Group 2]` Scrapling's headline "adaptive
element relocation" feature (O(n) structural similarity scan with a
thresholded, honestly-failing acceptance score) solves a problem Eulen's
schema-free Deep Research does not have — but Eulen's **recurring agent-task
monitoring** (`EULEN_UX_BLUEPRINT.md` §7.4) does: a standing task like "watch
this course page weekly" pins a specific region of a specific page. If that
page is restyled between runs, a naive selector silently returns empty and the
task reports "nothing new" forever — exactly the failure mode §7.4's own UX
contract forbids ("always gets a real result or an honest 'nothing worth
surfacing yet'"). Adaptive relocation converts that silent failure into either
a recovered element or a logged, thresholded, honest warning.

**Disposition:** adapt as idea, test experimentally, scoped narrowly to
recurring monitoring only — do not wire it into Deep Research, where it has no
target. **Effort:** low if used via Scrapling directly, medium if reimplemented
against Eulen's Postgres (Scrapling's own storage is a local SQLite file,
wrong shape for Railway's ephemeral containers). **Impact:** medium and narrow,
but it is the only credible answer found anywhere in this research to a named
UX contract Eulen has already committed to.

### 2.18 — Grobid closes a named, currently-unaddressed Eulen feature: turning an academic PDF's bibliography into BibTeX/RIS

`[VERIFIED — Group 4]` `EULEN_UX_BLUEPRINT.md` §13.1 commits to BibTeX/RIS
export and to Library's reference-manager (Zotero/Mendeley/EndNote) sync.
`Grobid` (Apache-2.0, a Java service) is purpose-built for exactly this:
reference extraction at ~0.87–0.90 F1 against independent PubMed
Central/bioRxiv reference sets, citation-context resolution at 0.76–0.91 F1,
and — notably — it also emits PDF coordinates for extracted information,
composing with the citation-grounding architecture in §2.1. It is
scholarly-article-shaped input only (not textbooks), which is the correct
scope for this specific feature.

**Disposition:** adopt for the academic-reference lane specifically, as a
dedicated service alongside whichever general document parser wins §2.6/§2.9's
evaluation — this is a narrow, well-matched tool, not a general-purpose
replacement for anything else in this report. **Effort:** medium (a second JVM
service, but a small, well-scoped one). **Impact:** directly closes a named
product commitment that nothing else in this research addresses.

### 2.19 — Eulen's Agent Tasks and Skills features have direct implementation specs in `deepseek-harness`, none requiring the dependency itself

`[VERIFIED — Group 1]` Several `deepseek-harness` subsystems map with unusual
precision onto named, already-committed Eulen features, and are worth mining
as specification even though the repository itself is not adoptable (§ verdict
matrix):

- **Schedule** (Eulen's Agent Tasks, §7.4): event-sourced durable reminders
  with a **minimum recurring interval of five minutes**, RFC-3339 UTC-only
  storage, an explicit or offset time zone **required from the model** (never
  inferred from context), DST gaps rejected and overlaps resolved to the
  earlier instant, and — critically — **a fork does not inherit its parent's
  reminders**. Every one of these is a real bug class Eulen would otherwise
  discover in production given its fork-on-edit conversation model.
- **Skills** (§7.5): two-stage progressive disclosure — a durably-injected
  catalog of name + bounded description, with the full skill body loading only
  when the model actually invokes it. This maps cleanly onto Eulen's
  platform-provided → agent-created → user-created skill tiers and is the
  correct token-budget shape (a 40-skill catalog at ~30 tokens each is
  manageable; 40 full bodies loaded eagerly would not be).
- **Repeat-tool-reminder / timeout-policy guards**: an advisory loop-breaker
  (chain-keyed on canonicalized tool-name + arguments, with untracked
  bookkeeping calls correctly *not* laundering a detected loop) and
  cooperative per-tool timeouts declared by the tool itself. Directly relevant
  to protecting a student's Escape-tier credit balance from a runaway
  tool-calling loop during Deep Research or Council.
- **Web search budgets as a real, verified reference**: hidden (non-model-facing)
  caps on result count, query count, and output characters, with
  round-robin merging across multiple queries rather than
  concatenate-and-truncate — a better default, and one that keeps the tool
  schema stable regardless of budget changes.

**Disposition:** adapt each as idea/specification at design time — these are
cheap to build correctly from the start and expensive to retrofit once agent
tasks and skills are shipped. **Effort:** low per item. **Impact:**
medium-high, directly protective of credit economics and of features already
named in the blueprint.

---

## 3. Subsystem impact map

Cross-reference table: which subsystems named in the research brief are
touched by which findings, and where the full evidence lives.

| Eulen subsystem | Findings that apply (§ references above) | Primary sub-report(s) |
|---|---|---|
| **Infrastructure** | §2.2 (prefix-cache economics), §2.3 (DeepSeek wire contract, cost attribution), §2.8 (licensing register), pgvector 2000/4000-dim ceiling vs. Qwen3-VL-Embedding's 2048 dims (a concrete gotcha for any visual-embedding experiment) | Group 1, Group 3 |
| **Model performance (no fine-tuning)** | §2.3, §2.14 (structured output), §2.15 (`dspy` for internal classifiers), §2.16 (documentation convention) | Group 1 |
| **Agent performance** | §2.17 (recurring-monitoring honesty), §2.19 (Schedule/Skills/guards specs), §2.10 (Deep Research stop condition) | Group 1, Group 2 |
| **Search / Web Search** | §2.4 (content-safety), §2.5 (trafilatura), §2.11 (Firecrawl `read_paper`), search-provider bilingual-evaluation warning (Exa/Tavily/ddgs all need Arabic-side testing, not just English) | Group 2 |
| **Deep Research** | §2.4, §2.5, §2.10, §2.11, §2.17 (recurring-monitoring escalation is a related but distinct feature) | Group 2 |
| **Council** | §2.2 (prefix-cache fan-out economics — the single largest identified lever for this specific surface) | Group 1 |
| **Regular chat / conversation harness** | §2.3 (wire-contract correctness), §2.2 (auxiliary-call prefix discipline for compaction/title generation) | Group 1 |
| **Retrieval** | §2.1 (grounding schema), §2.6 (Arabic acceptance gate), §2.13 (pixel-space retrieval as documented open question), quant-mind's structure-tree progressive-disclosure retrieval as a second-stage idea layered onto silo selection | Group 1, Group 3, Group 4 |
| **Document processing / indexing / reading** | §2.1, §2.6, §2.7, §2.9, §2.18 — the largest concentration of findings in this research, spanning Groups 3 and 4 entirely | Group 3, Group 4 |
| **Security** | §2.4 (retrieval-side injection/SSRF), §2.8 (license exposure), opendataloader-pdf's visually-hidden-content filters (real but partial — does not address injection in *visible* text) | Group 2, Group 4 |

---

## 4. Consolidated complementary package landscape

Deduplicated across all four groups. Grouped by role; license and one-line fit
noted for each. Full detail, version numbers, and verification method are in
the individual sub-reports.

### 4.1 Structured output / LLM programming
- **`json-repair`** with JSON-object mode — structured output from DeepSeek,
  which refuses `json_schema` (§2.14); `instructor` is not used.
- **`dspy`** — adopt experimentally for offline-compiled prompt optimization
  of Eulen's internal classifiers (§2.15); never on the request path.
- **`outlines` / `guidance`** — retain as reference only; both require logit
  access a managed provider does not give, so their core guarantee is
  unavailable to Eulen by architecture, not by choice.
- **`litellm`** — adopt for provider abstraction/fallback at the code level,
  but keep a thin DeepSeek-specific serialization layer underneath it so the
  wire-contract details in §2.3 are never silently lost inside the
  abstraction.
- **`pydantic-ai`** — the strongest agent-loop foundation fit for Eulen's
  declared FastAPI + Pydantic stack; does not provide the context-budgeting
  layer in §2.2, which Eulen must build regardless of orchestration choice.

### 4.2 Web retrieval / extraction
- **`trafilatura`** — adopt directly (§2.5).
- **`curl-cffi`** — adopt as the default, cheapest fetch tier (TLS
  impersonation, no browser).
- **`playwright`** — adopt as tier 2, for JS-rendered pages only.
- **`crawl4ai`** — mine for three components (anti-bot detector, adaptive
  stop-condition, BM25 content filter); do not adopt the framework wholesale.
- **`firecrawl-py`** — already native; test the under-exploited
  `read_paper`/`search_papers` surface (§2.11).
- **`browser-use`** — reject for MVP; its per-step LLM-driven browsing is the
  most expensive possible way to read a known URL and is squarely against the
  stated economic discipline. Revisit only if a future scope adds genuinely
  interactive multi-step site automation.
- **`crawlee` (Python)** — retain as reference; re-evaluate if Deep Research
  ever needs true multi-page crawling with resumability rather than targeted
  fetching.
- **`exa-py` / `tavily-python` / `ddgs`** — test experimentally, and
  explicitly **in Arabic as well as English** before any provider choice;
  Agent-Reach's own routing (all English/technical search to Exa, Chinese
  search elsewhere) is a direct, verified warning that semantic search quality
  is language-dependent.

### 4.3 Document ingestion / OCR (book library + attachments)

> **Status (2026-10-04).** The Arabic bake-off this subsection defers to has run: it selected
> **Azure AI Document Intelligence** (`prebuilt-layout`) as the OCR engine, leaving **Docling**
> the structural parser — so the "presumptive primary" framing below is settled, and the OCR
> candidates listed (PaddleOCR-VL, QARI-OCR, Baseer, Surya/RapidOCR) did not carry it
> (`EULEN_BACKEND_ARCHITECTURE.md` §10.3.4, §33.1 item 1; `eval/ocr/`). The licensing exclusions
> at the foot of the list are unaffected and stand as written.

- **`docling`** (MIT) — adopt as the presumptive primary structural parser
  (§2.9); the bake-off (§2.6) has since run and left it the structural parser (status note above).
- **`pdfplumber`** (MIT) — adopt as the diagnostic/ground-truth measurement
  harness for the Arabic bake-off itself.
- **`pypdf`** (BSD-3) — adopt for object-level manipulation and upload
  hardening (splitting, decrypting, stripping `/OpenAction` and embedded
  files from untrusted uploads); do not use its text extraction for retrieval.
- **`Grobid`** (Apache-2.0) — adopt for the academic-reference/bibliography
  lane specifically (§2.18).
- **`PaddleOCR-VL`, `QARI-OCR`, `Baseer`, `Surya`/`RapidOCR`** — candidates for
  the Arabic OCR bake-off (§2.6), with `Surya`'s licensing flagged (§2.8).
- **`PyMuPDF`/`pymupdf4llm`, `MinerU`, `marker-pdf`/`Surya` weights** —
  excluded pending a founder licensing decision (§2.8); do not adopt silently.
- **`unstructured`, `tabula-py`, `LayoutParser`** — retain as reference only;
  each is dominated on cost, dependency weight, or capability by the
  alternatives above.
- **`llama-parse`** — reject on architecture (§2.8), not quality.
- **`rerankers`** (zero hard dependencies) — adopt for the retrieval pipeline;
  a cheap CPU reranking pass before the academic-source credibility heuristic
  is a direct "better results at fewer tokens" move.
- **`ragas`** — adopt for a retrieval evaluation harness, which currently does
  not exist anywhere in Eulen's plan; budget its LLM-judge metrics as a CI
  expense, and note that judging Arabic answers with an English-tuned judge
  model is not obviously sound without its own verification.

### 4.4 Frontend PDF (TypeScript, shadcn/ui-exclusive constraint)
- **`@anaralabs/lector`** (MIT) — the standout finding of this entire
  sub-area (§2.1); genuinely headless, Radix-slot-composable, with Arabic/RTL
  inherited from `pdf.js`.
- **`@embedpdf/core`** (MIT) — the strongest alternative to lector, built on
  PDFium-WASM rather than pdf.js, with built-in Redaction/Export plugins
  lector lacks; test head-to-head with lector on real Arabic scans before
  choosing, since its text-layer bidi behavior is unverified.
- **`@react-pdf/renderer`** — the lower-risk choice over `pdfcn` for React-authored
  PDF export today (8 years mature vs. pdfcn's 9 days), if Writer's export
  path is needed before `pdfcn`'s ecosystem matures.
- **`pdf-lib`** — reference only; unmaintained since 2022.
- **`pdfcn`'s three portable ideas** (§ verdict matrix): `inspect-pdf.ts`
  triage function, the point↔pixel unit-boundary discipline, the
  renderer-agnostic dual-base abstraction pattern.

---

## 5. Blind spots exposed in Eulen's current documented architecture

Consolidated from all four reports; each is a gap identified by comparing an
external repo's *solved* version of a problem against Eulen's current
specification, not a criticism of work already done.

1. **No OCR-confidence gate, no repetition/degeneracy detector, and no
   born-digital/scanned branch in the book-library pipeline** (§2.6, §2.7).
2. **No Arabic OCR acceptance bar or evaluation harness of any kind**, for
   either the book library or retrieval quality generally (§2.6).
3. **No retrieval-side prompt-injection defense, SSRF posture, or robots.txt
   posture** — injection is currently specified only as a user-authored-content
   problem (§2.4).
4. **No specified handling for what happens when a retrieval/tool provider is
   down** (Elicit unreachable mid-Deep-Research, a silo empty vs. absent vs.
   errored) — collapses into the exact ungrounded-confidence failure §6.2
   exists to prevent (§2.12).
5. **No requirement that OCR/parsing emit bounding boxes**, despite §6.2's
   citation promise silently depending on exactly that (§2.1).
6. **No auxiliary-call cost attribution mechanism** — compaction, routing,
   memory-lifecycle judgments, title generation, and Council cross-review are
   all model calls the user did not make, and nothing currently separates them
   in the cost ledger to validate the credit model against actuals (§2.3).
7. **Prefix-cache economics are entirely absent from Eulen's design
   vocabulary**, despite being a real provider-selection criterion and a
   potentially large fraction of Council's cost specifically (§2.2).
8. **No documented decomposition of the 128K–200K context budget** into the
   three structurally different regions (re-assembled/never-evicted prompt
   layer, cache-safe dynamic-context layer, evictable message surface with a
   verbatim-retained tail) that determine both eviction safety and cache
   economics (§2.2).
9. **No compaction-recursion handling** specified for Eulen's indefinitely-retained,
   long-lived conversations — without an explicit merge-not-copy-forward rule,
   summaries of summaries degrade over time.
10. **Fork-on-edit has an unpriced storage consequence** — forked sessions
    sharing immutable attachment objects is a real cost Eulen's blueprint has
    not costed.
11. **No credential-scrubbing rule for tool-exception text reaching the
    model**, despite Eulen's conversations being retained indefinitely (§2.4).
12. **No stated escalation ladder across fetch tiers** (cheap TLS-impersonation
    → browser → stealth+solver), despite the cost difference between tiers
    being roughly two orders of magnitude per document.
13. **The interactive-attachment-OCR path and the batch-book-library-OCR path
    are treated as one capability** in current documents, despite having
    opposite latency, quality, and cost profiles that almost certainly want
    different engines and different infrastructure (always-on GPU vs.
    rent-and-release batch job) (§2.6, §2.9).
14. **No written criteria for choosing between the current OCR-then-chunk
    retrieval pipeline and a pixel-space alternative** — the choice currently
    exists by default, not by documented comparison (§2.13).

**Status, added 2026-09-30.** Items 1, 2 and 5 have since been addressed by the
backend architecture, and this note exists for the same reason §6's status column
does: the list above is a record of what this research found at the time, and a
later reader should not mistake it for the current state. §10.3.2 specifies the
born-digital/scanned branch, §10.3.3 the three quality gates (confidence with its
own precision/recall, the repetition detector, the script check), §10.3.4 the
engine-agnostic parser protocol and its Arabic acceptance gate, and §10.4 the
mandatory `(document_id, page, bbox)` on every paginated chunk. **That gate has
since run**: `eval/ocr/acceptance-v1` scores fourteen engines over 120
capture-labelled cases, Azure AI Document Intelligence is the engine it selected,
and `eulen/knowledge/ingestion/capture.py` is the measured capture-quality standard
that §33.1 item 1 calls the irreversible variable (`eval/ocr/README.md`,
`ARABIC_OCR_CORPUS_SOURCING.md`).

---

## 6. Open items this research touches but does not resolve

Per `CLAUDE.md` §6.2, restated here as a single consolidated list so no reader
mistakes any finding above for a resolution. **Status column added 2026-08-20,
completed 2026-10-04** — every item below was open when this research was written
and has since been resolved or narrowed by a founder decision; the "how this
research touches it" column is left as originally written, as a record of this
research's own scope at the time.

| Item | How this research touches it | Status as of 2026-08-20 |
|---|---|---|
| Provider/model pairing permanence | Prefix-cache economics (§2.2) and pixel-space retrieval's VLM-reader requirement (§2.13) both bear on this criterion; neither resolves it | **Resolved** — fixed to DeepInfra serving DeepSeek-V4-Flash-0731 (`AIMWARE_CONCEPT.md` §4.2.1) |
| Context-window ceiling (was 128K–200K) | The DeepSeek adapter's default context figure (§2.3) and extraction-quality-changes-token-consumption arguments (§2.5) touch allocation, not the ceiling itself | **Resolved** — fixed at exactly 256K tokens (`AIMWARE_CONCEPT.md` §4.2.3) |
| Textbook copyright exposure | Referenced only as the reason the Arabic-ingestion question has real business weight (§2.6); **no legal opinion offered anywhere in this research** | **Resolved** — gated on prior legal clearance, no legal review required (`AIMWARE_CONCEPT.md` §4.3.2) |
| Attachment-type allowlist | Capability-and-risk *signals* found (`inspectPdf`, `replacementCharRatio`, hidden-text flags, embedded-`/Filespec` detection) would inform the list; none enumerate or resolve it | **Resolved** — ownership delegated to the implementation team (`AIMWARE_CONCEPT.md` §4.7.6); the day-one list is set (`EULEN_BACKEND_ARCHITECTURE.md` §7.6, founder 2026-08-21) |
| Arabic-academic-source gap | Reinforced, not closed, by every document-processing finding in Groups 3 and 4 — the tooling side is verified weak for Arabic across every repo examined except by delegation (`pdf.js`'s bidi implementation) | **Narrowed 2026-08-21, amended 2026-09-30** — DOAJ and OpenAlex both expose free, key-less Arabic-language filtering; what remains unreachable is an Arabic-*specialist* index without a negotiated licence (`EULEN_BACKEND_ARCHITECTURE.md` §10.7.1, §10.7.3) |
| Firecrawl server licensing (newly surfaced, not previously an `[OPEN]` item) | AGPL-3.0 server vs. MIT SDK (§2.8) — a real decision point worth recording explicitly if self-hosting is ever considered | **Resolved 2026-08-21** — hosted API only, self-hosting architecturally excluded on AGPL §13 grounds (`EULEN_BACKEND_ARCHITECTURE.md` §32.42). Reopening is a founder decision, not a default |

---

## 7. Prioritized action list

Ordered by cost-efficiency (impact ÷ effort), collapsing the findings above
into what to actually do next. "Adopt" items are cheap and safe to do now,
before implementation begins; "test" items require a scoped experiment;
nothing here should be read as authorization to close an `[OPEN]` item.

**Adopt now (near-zero cost, high or compounding payoff):**
1. The "Model Experience / Token effect / KV Cache effect" documentation
   convention (§2.16).
2. `trafilatura` for HTML→text extraction (§2.5).
3. The three retrieval-side content-safety components (§2.4).
4. The DeepSeek wire-contract checklist, written into the client on day one
   (§2.3).
5. The auxiliary-call prefix-discipline rule (append, never prepend) as an
   architectural constraint (§2.2).
6. JSON-object mode with the schema inlined and `json-repair` as the
   structured-output stack, after DeepSeek's `json_schema` refusal was
   reproduced (§2.14).
7. The consolidated licensing risk register (§2.8), recorded as a founder
   decision point.
8. The bounding-box-schema requirement (`doc_id`, `page`, `bbox` on every
   retrieval chunk) as a hard ingestion-pipeline requirement (§2.1).

**Test experimentally (scoped, bounded effort, gates a larger decision):**
1. **The Arabic OCR/parsing acceptance-gate bake-off** (§2.6) — the single
   highest-priority experiment in this entire research effort; several other
   decisions (§2.9, document-processing engine choice generally) are gated on
   it.
2. Council fan-out prefix-cache behavior on the actual DeepInfra route (§2.2).
3. Firecrawl's `read_paper`/`search_papers` against Elicit, bilingually
   (§2.11).
4. The citation-grounding end-to-end prototype: `opendataloader-pdf`
   bounding boxes → `@anaralabs/lector` `scrollToHighlightRects` (§2.1).
5. `lector` vs. `@embedpdf/core` head-to-head on real Arabic scans (§4.4).
6. A bounded pixel-space-retrieval-as-ranking-signal experiment on ~50 books
   (§2.13).
7. Search-provider bilingual evaluation (Exa/Tavily/ddgs) before any choice
   (§4.2).
8. Deep Research's statistical stop condition, calibrated per-language (§2.10).

**Adapt as idea / design-time only (no code to lift, but shapes an
architecture decision before it hardens):**
1. The four-state capability/grounding honesty vocabulary (§2.12).
2. The per-page extraction-confidence gate, generalized beyond
   `replacementCharRatio` (§2.7).
3. Repetition/degeneracy detection in the text-cleaning stage (§2.7).
4. The born-digital-vs-scanned branch before any OCR/GPU spend (§2.7).
5. `dspy` as a later experiment once labelled classifier data exists (§2.15).
6. Adaptive relocation, scoped narrowly to recurring agent-task monitoring
   (§2.17).
7. The renderer-agnostic document-model abstraction for any future PDF export
   layer (§4.4).

---

*Research conducted 2026-08-20 by four independent agent investigations, each
reading source code, papers, issue trackers, and package metadata directly
rather than relying on repository descriptions. Two of the four groups'
initial working assumptions about their assigned repositories were corrected
on inspection (§1) — a reminder that this discipline, not just its findings,
is worth keeping for future due-diligence of this kind.*
