# Group 3 Repo Research — PixelRAG & Unlimited-OCR

> **Status, 2026-10-04 — historical research, superseded on its central recommendation.** This
> report recommended *deferring* pixel-space retrieval and testing it only as a bounded experiment
> (§4.3). Two pre-registered evaluation runs then settled it the other way: the confirmatory run of
> 2026-09-17 **adopted `visual+text`** — page images embedded for ranking, OCR text for quoting —
> and it shipped as `library.VisualPageSource` over `corpus_page_embeddings`
> (`EULEN_BACKEND_ARCHITECTURE.md` §33.1 item 5, §28; `eval/pixel/confirmatory-v1/`). Its
> Unlimited-OCR conclusion stands — not adopted — but the OCR bake-off did **not** corroborate
> it: Unlimited-OCR was **never benchmarked** there (it is not among the engines
> `eval/ocr/README.md` scores), and no Arabic measurement of it exists in this repository. The
> conclusion rests on §2.4's evidence, not on a measurement of the model. The technical
> findings below remain the evidence base, except where the 2026-10-17 corrections in §2.3
> (hardware), §2.4 (issues #3 and #25), §2.8 and §4.1 say otherwise.

**Scope.** Deep technical due-diligence on two repositories assigned as Group 3, plus the
complementary OCR / document-layout / visual-retrieval package landscape, evaluated
specifically against Eulen's retrieval and document-processing subsystems
(`EULEN_UX_BLUEPRINT.md` §4.2 Library, §6.2 Citation & grounding UX, §6.4 Attachments;
`AIMWARE_CONCEPT.md` §4.2 book library, §4.7.6 attachments).

**Evidence legend, used inline throughout:**

- **[VERIFIED]** — I opened and read the specific file, model card, paper section, or issue
  thread cited, and the claim is stated there.
- **[INFERRED]** — a conclusion I derived from verified material (including arithmetic on
  verified numbers), not stated as such by the source.
- **[SPECULATIVE]** — plausible but unverified; would need a test to confirm.

**Open items this report deliberately does not resolve** (per `CLAUDE.md` §6.2): the
permanence of the DeepInfra/DeepSeek-V4-Flash pairing, the real context-window ceiling, the
textbook copyright exposure (no legal opinion is offered anywhere below), the attachment-type
allowlist, and the Arabic-academic-source gap. Where a finding *bears on* one of these, it is
flagged as bearing on it and stopped there.

---

## 1. Repo 1 — PixelRAG (`StarTrail-org/PixelRAG`)

### 1.1 What it actually is

**[VERIFIED]** The repository exists, is very active, Apache-2.0 licensed, ~9.6k stars / 822
forks at time of reading, 79 commits on `main`. It is **not** a benchmark and **not** a single
model — it is a **full four-stage production pipeline plus a hosted service plus a training
subproject**, published alongside a paper:

> `@misc{wang2026pixelragwebscreenshotsbeat, title={PIXELRAG: Web Screenshots Beat Text for
> Retrieval-Augmented Generation}, author={Yichuan Wang and Zhifei Li and Zirui Wang and Paul
> Teiletche and Lesheng Jin and Matei Zaharia and Joseph E. Gonzalez and Sewon Min},
> year={2026}, eprint={2606.28344}}` — quoted from `README.md`. **[VERIFIED]**

The Zaharia / Gonzalez / Sewon Min authorship (Berkeley Sky/BAIR lineage, and Teiletche is a
ColPali author) is worth registering: this is a serious research artifact with an engineered
release, not a demo repo.

**Core claim, verbatim from `README.md`:** "Search any document by how it *looks*, not just the
text it contains." **[VERIFIED]**

### 1.2 Verified architecture, file by file

The repo is a **multi-package monorepo** — `pyproject.toml` declares five package roots and
Python **≥3.12** **[VERIFIED]**:

| Package root | Console entry point |
|---|---|
| `src/pixelrag` (umbrella CLI) | `pixelrag` → `pixelrag.cli:main` |
| `render/src/pixelrag_render` | `pixelshot` → `pixelrag_render.render:main` |
| `embed/src/pixelrag_embed` | — |
| `index/src/pixelrag_index` | — |
| `serve/src/pixelrag_serve` | — |

**`src/pixelrag/cli.py`** **[VERIFIED]** is a thin dispatcher (imports only `importlib`, `sys`;
functions `_usage()`, `main()`) routing six stages: `chunk` → `pixelrag_embed.chunk`, `embed` →
`pixelrag_embed.embed`, `build-index` → `pixelrag_embed.index`, `index` →
`pixelrag_index.pipelines`, `monitor` → `pixelrag_index.monitor`, `serve` →
`pixelrag_serve.api`. Stage 0 (capture) is deliberately kept as the separate `pixelshot`
command with **no PyTorch dependency** — the core `pyproject` deps are Pillow, websockets,
PyMuPDF ≥1.27.2.3, pyturbojpeg, `cef-capi-py`, numpy, PyYAML, tqdm; torch/transformers/faiss
live only in the `[embed]`, `[serve]`, `[index]`, `[gpu]` extras. **[VERIFIED]**

#### Stage 0 — Render (`render/src/pixelrag_render/render.py`, 12.5 KB) **[VERIFIED]**

- Backends: **CDP (Chrome DevTools Protocol) is the default**, Playwright is the alternative.
  There is also a patched Chromium (`chromium-screenshot-patches.diff`, 11.5 KB at repo root,
  and a `chromium/` and `render/src/chrome-build/` directory).
- Constants: `viewport_width: int = 875`, `tile_height: int = 8192`, JPEG `quality: int = 85`,
  default `workers = 4`.
- Functions: `render_url()`, `render_urls()`, `render_pdf()`, `render_file()`, `main()`.
- **PDF path exists**: `render_pdf(..., dpi: int = 200)`. Existing raster images (`.png`,
  `.jpg`, `.jpeg`, `.webp`) are passed through, not re-rendered.
- **No font, RTL, locale, or bidi handling appears in this module.** **[VERIFIED — by absence]**

#### Stage 1 — Chunk (`embed/src/pixelrag_embed/chunk.py`, 16.5 KB) **[VERIFIED]**

"Chunking" here does **not** mean text segmentation. It slices the 875×8192 tile strips into a
2-D grid of model-sized image chunks:

| Constant | Value | Meaning |
|---|---|---|
| `CHUNK_HEIGHT` | 1024 px | max chunk height |
| `MIN_CHUNK_HEIGHT` | 28 px | one Qwen3-VL patch |
| `viewport_width` | 875 px (from `tiles.json`) | max chunk width |
| `tile_height` | 8192 px (from `tiles.json`) | source strip height |

PIL's 178M-pixel decompression-bomb cap is explicitly overridden. Functions:
`_compute_tile_hashes()` (MD5, for incremental re-chunk), `chunk_article()`,
`_delete_tiles_in_shard()`, `process_shard()`, `main()`.

The `chunks.json` manifest schema is the interesting part for Eulen, because it is the
**provenance record**:

```json
{"page_height": int, "viewport_width": int, "tile_height": int, "chunk_height": 1024,
 "num_tiles": int, "num_chunks": int, "tile_hashes": {"<tile>": "<md5>"},
 "article_id": "…",
 "chunks": [{"tile": "…", "tile_index": int, "chunk_index": int, "file": "…",
             "x_offset": int, "y_offset": int, "height": int, "width": int}]}
```

Every retrievable unit therefore carries `(article_id, tile_index, chunk_index, x_offset,
y_offset, height, width)` — i.e. **a pixel-rectangle address inside a specific source
document**. **[VERIFIED]**

#### Stage 2 — Embed (`embed/src/pixelrag_embed/embed.py`, 100.6 KB) **[VERIFIED]**

- Model: **`Qwen/Qwen3-VL-Embedding-2B`** (default `--model`).
- **Single-vector dense retrieval** — last-token pooling + L2 normalisation. **No
  late-interaction / multi-vector path exists** (explicitly not ColPali/ColBERT style). The
  paper's Appendix E states multivector retrieval "was infeasible at 30M-tile scale". This is
  a deliberate scale decision, not an oversight.
- Stored dtype: **float16** (`dtype=np.float16`); comment in code notes "vLLM pooler does not
  normalize internally", so normalisation is done in fp32 before the fp16 downcast.
- Preprocessing: resize to multiples of **28 px** (Qwen3-VL patch alignment); optional
  `--max-pixels`; `_clamp_width_pil()` enforces the 875 px web-viewport width.
- Default `batch_size = 128` tiles; dynamic work-chunk of **500 tiles** per work item; default
  backend **sglang** (alternatives include `direct_gpu`).
- LoRA: adapters load **only** under `backend == "direct_gpu"`, via PEFT, with state-dict key
  remapping from the `BiQwen3` training format (`train/models/biqwen3.py`) to
  `ConditionalGeneration`, then **merged into base weights** before inference.
- **No separate text query encoder.** The query is embedded by the *same* VL model with the
  fixed instruction `"Represent the user's input."`. This is a shared-embedding-space design.

`embed_cpu.py` (9.7 KB) exists as a CPU fallback path. **[VERIFIED — by listing]**

#### Stage 3 — Index (`embed/src/pixelrag_embed/index.py`, 17.5 KB) **[VERIFIED]**

- FAISS: `build_ivf()` produces an **`IndexIVFFlat`**, default `nlist = 4096` (i.e.
  `"IVF4096,Flat"`), metric `ip` or `l2`, default search `nprobe = 128`, training sample
  **500,000** vectors, GPU used for k-means training only (`faiss.StandardGpuResources()`,
  `--gpu-id`, default `-1` = CPU) with vector addition on CPU in batches of **100,000**.
- Qdrant: `build_qdrant()`, COSINE/EUCLID, optional int8/binary/product quantization,
  disk-backed vectors, upload batch **1,000**.
- Sidecar metadata arrays: `article_ids` (int64), `tile_indices` (int32), `chunk_indices`
  (int32), `y_offsets` (int32), `tile_heights` (int32). Under Qdrant these become payloads,
  with a dedicated payload index on `tile_height`.
- `_merge_all_shards()` deduplicates via vectorised numpy `unique`.

#### Stage 4 — Serve (`serve/src/pixelrag_serve/api.py`, 31.6 KB) **[VERIFIED]**

**FastAPI**, which matches Eulen's declared backend framework exactly (`AIMWARE_CONCEPT.md`
§4.13). Endpoints:

| Path | Method | Models |
|---|---|---|
| `/search` | POST | `SearchRequest` → `SearchResponse` |
| `/status` | GET | `StatusResponse` |
| `/health` | GET | `{"status": "ok"}` |
| `/departments` | GET | `{"departments": [...]}` |
| `/reconstruct` | POST | `ReconstructRequest` → `{"embeddings": [...]}` |
| `/tile` | GET (`?path=`) | `FileResponse` |
| `/tile/{article_id}/{tile_index}/{chunk_index}` | GET | `FileResponse` |

The `Hit` pydantic model returns: `score`, `vector_id`, `article_id`, `tile_index`,
`chunk_index`, `y_offset`, `tile_height`, `path`, `url`, `article_pages` (a coordinate map in
the form `"0:0-8,1:0-4"`), and optional `image_base64` when `include_images=true`. `Query`
accepts **text, a base64 image, or a pre-computed embedding**. `SearchRequest` carries
`n_docs`, an `nprobe` override, filters, `articles_only`, and a **`department`** filter.

**No reranking and no deduplication exist in the serving path.** **[VERIFIED — by absence]**
**No auth and no rate limiting; CORS is wide open** (`allow_origins=["*"]`). **[VERIFIED]** If
any of this were ever deployed, that is a hard blocker under `AIMWARE_CONCEPT.md` §4.15.

`render_ondemand.py` (7.3 KB) supports rendering pages from a Kiwix ZIM at retrieval time
(`OnDemandTiles`, `_ondemand_chunk_b64()` crops to the recorded height and returns base64 PNG)
— i.e. **you can store only vectors + addresses and reconstruct the pixel evidence lazily.**
**[VERIFIED]** That is a directly transferable storage-economics idea (§1.6 below).

#### Sources adapter layer (`index/src/pixelrag_index/sources/`) **[VERIFIED]**

`base.py` (415 B), `kiwix.py` (20.6 KB — the Wikipedia/ZIM workhorse), `local.py` (1.4 KB),
`web.py` (2.6 KB), `pdf.py` (**501 B**). The entire PDF source is:

```python
class PDFSource(Source):
    def __init__(self, path: str, **kwargs):
        self.path = Path(path); self._files = sorted(self.path.glob("**/*.pdf"))
    def __iter__(self) -> Iterator[Document]:
        for pdf in self._files:
            yield Document(id=pdf.stem, path=str(pdf), metadata={"type": "pdf"})
```

**This is the single most important verified fact about PixelRAG's fit to Eulen's book
library:** PDF/scan support is a 12-line directory-walker. All the engineering — the patched
Chromium, the throughput work, the LoRA, the 30M-tile index — is aimed at **web screenshots**,
not scanned books. **[VERIFIED]**

#### Training subproject (`train/`, ~45 files + `train/sft/`) **[VERIFIED]**

`train/models/biqwen3.py` (bi-encoder head), `train/train.py`, `train_swift.py`,
`train_contrastors.py`, an extensive hard-negative mining chain
(`mine_hard_negatives.py`, `filter_hard_negatives_vqa.py`,
`filter_text_hard_negatives_llm.py`, `filter_strict.py`, `filter_self_contained.py`), plus a
reader-SFT track under `train/sft/`. Published artifacts: LoRA adapters
`Chrisyichuan/wiki-screenshot-embedding-lora`, dataset
`Chrisyichuan/screenshot-training-natural-filtered-v2` (500k+ examples). **[VERIFIED]**

`train/sft/RESULTS.md` **[VERIFIED]** — SFT of **Qwen3-VL-4B** as the *reader*, at four
screenshot-compression levels, judged by `gpt-4.1-2025-04-14` on 500 examples:

| Compression | Baseline | Specialized SFT | Universal adapter |
|---|---|---|---|
| 2× | 0.904 | 0.948 | 0.940 |
| 3× | 0.826 | 0.894 | 0.892 |
| 5× | 0.554 | 0.730 | 0.692 |
| 9× | 0.180 | 0.378 | 0.302 |

Uncompressed ceiling 0.958. Key finding quoted: "the harder the compression, the more the ViT
needs adaptation" — unfreezing the vision tower at 9× gained +8.2 pts (0.272 → 0.378). Full
fine-tuning at 5×/9× collapsed ("grad_norm 10+, output collapses"); CoT traces *hurt* (0.286 vs
0.378 at 9×) because "traces generated blindly by GPT … produce plausible-but-wrong reasoning."

**Constraint for Eulen:** this entire compression-economics lever requires **training**, which
`AIMWARE_CONCEPT.md` §4.2.1 rules out absolutely ("no training of any kind"). PixelRAG's
headline cost advantage is therefore only partly available to Eulen — the base (un-fine-tuned)
row is what Eulen could actually have. **[INFERRED, from a verified constraint + verified table]**

### 1.3 Verified benchmark results (paper `arXiv:2606.28344`) **[VERIFIED]**

End-to-end QA accuracy; reader is **Qwen3.5-4B** by default, experiments span LLaVA-1.5-7B →
Qwen3.6-35B-A3B:

| Method | NQ | NQ-Tables | SimpleQA | MMSearch | EVQA | LiveVQA |
|---|---|---|---|---|---|---|
| No retrieval | 24.5 | 12.7 | 63.6 | – | – | – |
| Trafilatura (text) | 55.9 | 42.5 | 71.6 | 24.7 | 6.4 | 59.0 |
| mwparserfromhell (text) | 54.2 | 35.9 | 60.7 | 25.3 | 6.5 | – |
| PixelRAG (base) | 57.9 | 47.0 | 73.8 | 28.3 | 40.7 | 70.3 |
| PixelRAG (fine-tuned) | **58.7** | **48.8** | **78.8** | 28.3 | **45.1** | **70.0** |

SimpleQA broken out by evidence type — **this is the row that matters for textbooks**:

| Evidence type | PixelRAG | Trafilatura | Δ |
|---|---|---|---|
| Table | 75.8% | 66.7% | **+9.1** |
| List | 77.4% | 76.9% | +0.5 |
| Infobox | 83.3% | 78.7% | +4.6 |
| Paragraph | 79.4% | 71.5% | +7.9 |

Scale and cost: 30M screenshot tiles from 7M Wikipedia articles; 3.6M tiles from 668K news
articles; **FAISS index ≈ 120 GB fp16**; ~**875 visual tokens per 875×1024 tile** vs a
1024-token text chunk baseline (deliberately token-matched); offline pipeline ≈ **2 days on one
machine with 128 CPU cores, 2 TB RAM, 8×H100**. On MoNaCo (agentic QA) PixelRAG reported the
highest F1 at 22–4× lower cost than text-chunk retrieval, Google, and DS-Serve.

`docs/screenshot-throughput-optimization.md` **[VERIFIED]** — capture engineering, all measured
on an AMD EPYC 7763 (128 cores, 995 GB RAM), 48 Chrome workers, 875×8192 tiles, JPEG q50,
~305 KB/tile:

- Playwright baseline **20 tiles/s** → patched-CDP **109 tiles/s** end-to-end (**5.5×**);
  capture-only 98 t/s, theoretical steady state ~150 t/s.
- 30M tiles = **8.5 TB** of JPEG; 77 h on one machine, <24 h on four.
- Bottleneck breakdown at 321 ms/op: ForceRedraw IPC 181 ms (56%), DrawRenderPass 62 ms (19%),
  CopyDrawnRenderPass 46 ms (14%), JPEG encode ~10 ms (3%).
- Four Chromium patches, 285 lines / 5 files: `rawFilePath` (+18%), `.jpg` auto-detect,
  `directClip` (per-tile `CopyFromSurface(src_rect)`), `skipRedraw` (−5 ms).
- Documented dead ends: in-process GPU (120 t/s but 90% correct — captures `about:blank`),
  single-process Chrome (168 t/s, 74% correct), per-user-data-dir Chrome (8 t/s, cold-cache
  thundering herd), external `ProcessPoolExecutor` JPEG encode (40 t/s).

### 1.4 Language coverage — the decisive gap for Eulen

- **[VERIFIED]** The PixelRAG paper contains **no statement about language or multilingual
  coverage at all**. Every corpus is English: English Wikipedia, CNN/AP/BBC news. Every
  benchmark (NQ, SimpleQA, MMSearch, EVQA, LiveVQA, MoNaCo) is English.
- **[VERIFIED]** The paper's own limitations state that fine-tuning on Wikipedia **did not
  transfer to the news domain**. A domain shift *within English web pages* broke the adapter.
- **[VERIFIED]** The underlying base model `Qwen/Qwen3-VL-Embedding-2B` (Apache-2.0) *is*
  multilingual: its model card claims **30+ languages including Arabic**, up to **2048-dim**
  embeddings with **Matryoshka (MRL) truncation down to 64 dims**, 32K context, and evaluation
  on MMEB-V2 / MMTEB / ViDoRe / VisRAG.
- **[INFERRED]** Therefore the *architecture* could plausibly index Arabic textbook page images,
  but the *published LoRA is English-web-tuned and demonstrably domain-brittle*, so using
  `wiki-screenshot-embedding-lora` on Arabic scanned textbooks is very likely worse than using
  the base checkpoint. **[SPECULATIVE]** how the *base* Qwen3-VL-Embedding-2B performs on
  Arabic scanned textbook pages — I found no benchmark for that, and it would need a real test.

### 1.5 Applicability to Eulen, by subsystem

Only subsystems where I found genuine relevance are discussed.

**Retrieval — high relevance, one hard architectural collision.**
PixelRAG's `department` filter in `SearchRequest` is structurally identical to Eulen's
university→major→global silo cascade (`AIMWARE_CONCEPT.md` §4.4): a single index with a
metadata filter rather than N separate indexes. **[VERIFIED]** that the field exists;
**[INFERRED]** that it is the same pattern. That is a cheap confirmation that Eulen's
"three simultaneous index layers with graceful fallback" can be one physical index plus payload
filters (exactly how PixelRAG does it in Qdrant), not three deployments.

The collision: **PixelRAG's win is measured end-to-end with a VLM reader consuming pixels.**
Retrieval-only gains are not separately reported. Eulen's generation layer is a **text** model
served by a managed provider. Adopting pixel-space *reading* would require a vision-capable
served model — which touches the **[OPEN]** provider/model pairing question
(`AIMWARE_CONCEPT.md` §4.2.1) and I am not resolving it here. What Eulen *can* take without
touching that open item is pixel-space **retrieval** with OCR'd text handed to the text model —
a hybrid PixelRAG does not itself evaluate. **[INFERRED]**

**Document processing / indexing / reading — relevance is mostly negative-informative.**
The verified 501-byte `pdf.py` means PixelRAG contributes essentially nothing to the scanned-book
ingestion problem beyond `render_pdf(dpi=200)`. Its OCR contribution is **zero — it deliberately
never OCRs anything.** **[VERIFIED]**

**Citation & grounding UX (§6.2) — direct, and this is the sharpest finding in the repo.**
Eulen's spec is "the passage, not just a title … closest in spirit to Elicit's verbatim-quote
anchoring." PixelRAG's `Hit` returns `y_offset`, `tile_height`, `article_pages` and an optional
base64 crop — i.e. **the evidence is a rectangle of pixels, not a quotable string**.
**[VERIFIED]** A pure-pixel retrieval layer cannot, on its own, satisfy a verbatim-quote citation
contract; it satisfies a *screenshot-of-the-source* citation contract. Those are different
products. **[INFERRED]** The reconciliation — retrieve on pixels, cite with the OCR'd text of
the same rectangle, and show the crop alongside — is a genuinely attractive design that neither
PixelRAG nor a plain OCR pipeline gives you for free.

**Infrastructure — two concrete, checkable frictions.**
1. Eulen's data layer is Postgres + Tinybird (`AIMWARE_CONCEPT.md` §4.4; the host moved from
   Supabase to Railway Postgres, founder 2026-10-06). PixelRAG ships FAISS
   `IndexIVFFlat` and Qdrant — a **third** stateful component. **[VERIFIED]** repo side;
   **[INFERRED]** the cost/ops implication.
2. **Dimension trap:** Qwen3-VL-Embedding-2B is natively **2048-dim** **[VERIFIED]**, and
   pgvector's HNSW/IVFFlat indexes cap at **2,000 dims for `vector`** (4,000 for `halfvec`)
   **[VERIFIED]**. A 2048-dim vector therefore *cannot* be HNSW-indexed as `vector` in
   Postgres. MRL truncation to 1024 or 1536, or `halfvec`, is required. This is a
   five-line decision that is very easy to discover the hard way in month three.
   **[INFERRED — from two verified facts]**
3. **Storage arithmetic for a book-library-sized corpus.** From PixelRAG's verified figures
   (30M tiles → 120 GB fp16 index ⇒ 4,096 B/vector ⇒ 2048 dims × fp16 ✓; ~305 KB/tile JPEG):
   a 1,000-textbook corpus at ~500 pages each ≈ 500K page-images ⇒ **≈ 2 GB of vectors** and
   **≈ 150 GB of JPEGs**. At MRL-1024/fp16 the vector side halves to ~1 GB. **[INFERRED —
   arithmetic on verified numbers]** Conclusion: the vector side is trivially small at Eulen's
   scale; the image side is the only real cost, and `render_ondemand.py`'s lazy-reconstruction
   pattern is the mitigation.

**Regular chat harness — low relevance**, except that `serve/api.py` is a clean, readable
reference for what a retrieval service's request/response contract looks like in FastAPI, and it
is the framework Eulen has already chosen.

**Deep Research — one genuine connection.** The MoNaCo result (highest F1 at 22–4× lower cost
than text-chunk retrieval and than Google) is an agentic multi-hop QA setting, which is the
closest published analogue to Eulen's Deep Research escalation (`EULEN_UX_BLUEPRINT.md` §6.3).
**[VERIFIED]** the claim exists; **[SPECULATIVE]** that it transfers to Arabic academic material.

### 1.6 Non-obvious, transferable ideas (independent of adopting the repo)

1. **Address-based provenance instead of text-offset provenance.** `(article_id, tile_index,
   chunk_index, x_offset, y_offset, height, width)` is a stable, cheap, verifiable pointer into
   a source. Eulen's citation contract needs exactly this shape even in a pure-OCR pipeline —
   store the page-image rectangle *alongside* the extracted text so the student can be shown the
   actual page region under the quote. **[VERIFIED pattern → adapt as idea]**
2. **Lazy evidence reconstruction** (`render_ondemand.py`): persist vectors + addresses;
   materialise the pixel evidence only on a citation expand. Turns a ~150 GB image tier into a
   cold/on-demand tier. **[VERIFIED → adapt]**
3. **MD5 tile hashing for incremental re-ingestion** (`_compute_tile_hashes()`): re-scanning or
   re-OCRing a textbook after a pipeline improvement should not re-embed unchanged pages.
   **[VERIFIED → adapt]**
4. **One index + metadata filter, not N indexes**, for the university/major silo cascade
   (`department` filter, Qdrant payload indexes). **[VERIFIED → adapt]**
5. **Single-vector was chosen over late-interaction purely on scale grounds**, and it still beat
   text. At Eulen's much smaller corpus, late-interaction (ColPali-style) is *affordable* where
   it was not for PixelRAG — the constraint that forced their choice does not bind Eulen.
   **[INFERRED]**
6. **Their measured dead ends are free negative results** — anyone building a page-image
   pipeline should read `docs/screenshot-throughput-optimization.md` before writing a capture
   harness. **[VERIFIED → retain as reference]**

### 1.7 Blind spots in Eulen's current design that this repo exposes

- **The "OCR → clean → chunk → embed" pipeline in `AIMWARE_CONCEPT.md` §4.2 is stated as a
  settled sequence, but the alternative was never evaluated.** PixelRAG is peer-reviewed-grade
  evidence that for **table-, figure-, and layout-heavy** content — which is most of a science
  or engineering textbook — text extraction *destroys retrievable signal* (+9.1 pts on
  table-evidence questions, +7.9 on paragraph-evidence). This does **not** mean Eulen should
  abandon OCR; OCR is still required for the verbatim-citation contract and for a text-only
  reader. It means **the pipeline should be documented as an open design question with a
  hybrid option**, not as a closed one. That is a documentation change, not a decision.
- **The chunking step is under-specified.** `AIMWARE_CONCEPT.md` §4.2 says "chunking and
  filtering (discard front matter/indices/boilerplate, retain academic content)" with no
  statement that chunking is document-structure-aware. Naive fixed-size splitting of textbook
  text will cut through tables, equations, and figure captions and will make §6.2's "show the
  passage" degrade badly. PixelRAG sidesteps this entirely by never producing text spans; a
  text pipeline must solve it explicitly.
- **No evaluation harness is specified anywhere in Eulen's docs for retrieval quality.**
  PixelRAG ships `eval/`, `train/run_all_evals.sh`, and a judged SFT results table. Eulen has
  a strongly-worded correctness culture (`CLAUDE.md` §6.6) and, currently, no way to measure
  whether a retrieval change helped.
- **No security posture in the reference serving code.** PixelRAG's `/search` has no auth, no
  rate limit, `allow_origins=["*"]`, and `/tile?path=` takes a caller-supplied path. Anything
  lifted from `serve/api.py` must be rebuilt against §4.15, and the `path` parameter is an
  obvious traversal surface to review. **[VERIFIED]**

### 1.8 Concrete opportunities — disposition, effort, impact

| # | Opportunity | Disposition | Effort | Impact | Cost-efficiency read |
|---|---|---|---|---|---|
| 1 | Address-based provenance schema (pixel rect + page + doc id) carried through OCR chunks | **Adapt as idea, adopt now** | Low (schema design, done once) | High — it is what §6.2 actually needs | Best ratio in this report; costs nothing at runtime |
| 2 | Hybrid experiment: page-image embedding for *retrieval*, OCR text for *citation and reading* | **Test experimentally** | Medium — ~1–2 weeks on a 50-book Arabic/English sample | Potentially decisive for table/figure-heavy STEM textbooks | Justified: cheap to run, and the alternative is guessing |
| 3 | Single index + `department`-style metadata filter for the university/major cascade | **Adapt as idea** | Low | Medium-high — avoids N-index ops burden | Strong |
| 4 | MRL truncation to ≤1024 dims to stay inside pgvector's HNSW ceiling | **Adopt as constraint** | Trivial | High if it prevents a late rework | Strong |
| 5 | Lazy evidence reconstruction for page images | **Adapt as idea** | Medium | Medium — storage-tier economics | Good, but only once corpus size justifies it |
| 6 | `pixelshot` / patched Chromium capture stack | **Retain as reference only** | High to adopt | ~Zero for Eulen | **Reject.** It optimises web-page rendering; Eulen's inputs are scans and PDFs, which never touch a browser |
| 7 | LoRA screenshot-compression economics (`train/sft/RESULTS.md`) | **Retain as reference only** | — | — | **Blocked by `AIMWARE_CONCEPT.md` §4.2.1 (no training).** Read for the ViT-unfreezing insight, do not plan around it |
| 8 | `serve/api.py` as a FastAPI contract reference | **Retain as reference** | Low | Low-medium | Fine, provided §4.15 is applied from scratch |
| 9 | Using the published English `wiki-screenshot-embedding-lora` on Arabic textbooks | **Do not** | — | — | The paper's own domain-transfer failure argues against it; base checkpoint is the sane starting point |

---

## 2. Repo 2 — Unlimited-OCR (`baidu/Unlimited-OCR`)

### 2.1 What it actually is — and how it relates to the PaddleOCR family

**[VERIFIED]** The repo exists, is real, and is very large: **24.1k stars, 2.5k forks, 120
watchers, ~50 open issues, MIT license**. Tagline: "Unlimited OCR Works: Welcome the Era of
One-shot Long-horizon Parsing." Released **22 June 2026**. Paper: **arXiv:2606.23050**,
"Unlimited OCR Works", Youyang Yin, Huanhuan Liu, Qunyi Xie, Chaorun Liu, Shiqi Yang, Shaohua
Wang, Zhanlong Liu, Hao Zou, Jinyue Chen, Shu Wei, Jingjing Wu, Mingxin Huang, Zhen Wu, Guibin
Wang, Tengyu Du, Lei Jia (Baidu Inc.).

**It is a distinct project from PaddleOCR / PaddleOCR-VL**, not a rebrand. **[VERIFIED]** —
different org path (`baidu/` not `PaddlePaddle/`), different license (MIT vs Apache-2.0),
different architecture lineage (**DeepSeek-OCR's DeepEncoder**, not PaddleOCR-VL's
NaViT-encoder + ERNIE-4.5-0.3B), different framing (long-horizon multi-page parsing vs
multilingual coverage). Both are Baidu. This matters for Eulen: **the two Baidu models are
complementary, and the *other* one is the one with documented Arabic support** (§3.1).

It is a **released production model + inference code**, not a library and not a benchmark. The
GitHub tree is deliberately minimal **[VERIFIED]**: `README.md`, `infer.py`, `LICENSE`,
`/assets`, `/wheel` (an SGLang wheel). All the substance is the weights on Hugging Face
(`baidu/Unlimited-OCR`, ~**3B params, BF16**, MIT, tagged `multilingual`, >3.2M monthly
downloads **[VERIFIED from model card]**) plus the paper.

### 2.2 Verified architecture

From `arXiv:2606.23050` **[VERIFIED]**:

- **Encoder: DeepEncoder**, taken from DeepSeek-OCR — SAM-ViT cascaded into CLIP-ViT, **16×
  token compression**, a 1024×1024 page → **~256 visual tokens**. **Frozen during training.**
- **Decoder: a Mixture-of-Experts LLM, 3B total / 500M activated**, with **all standard
  attention layers replaced by R-SWA**.
- **R-SWA (Reference Sliding Window Attention)** — the paper's actual contribution. "Each
  generated token attends to all reference tokens (visual tokens in OCR) and the preceding n
  output tokens (128 by default)." KV cache is pinned at `L_m + min(n,T) ≤ L_m + n` regardless
  of total generated length `T`. Result: **constant KV cache and constant per-token latency
  across dozens of pages**, versus DeepSeek-OCR's linear growth.
- Explicit generality claim: R-SWA is "a general-purpose parsing attention mechanism — beyond
  OCR, it is equally applicable to tasks such as ASR, translation, etc."
- Training: ~**2M document OCR samples**, **9:1 single-page:multi-page**, multi-page synthesised
  by concatenating 2–50 single pages; **4,000 steps, batch 256, max seq 32K, 8×16 A800 GPUs,
  EP=4, AdamW, lr 1e-4**, LLM-only (encoder frozen).
- Output: coordinates normalised to **0–1000**, `<page>` delimiters between pages. Supports text
  recognition, formula recognition, table structure, and reading-order prediction. OmniDocBench
  evaluation "requires post-processing to remove detection markers" **[VERIFIED from README]**.

Runtime configuration **[VERIFIED from README + `infer.py`]**:

| Setting | Value |
|---|---|
| "gundam" mode | `base_size=1024, image_size=640, crop_mode=True` (single images only) |
| "base" mode | `base_size=1024, image_size=1024, crop_mode=False` (**required** for multi-page/PDF) |
| max_length | 32,768 |
| `no_repeat_ngram_size` | 35 |
| `ngram_window` | 128 (single image) / 1,024 (multi-page) |
| prompts | `"<image>document parsing."` / `"<image>Multi page parsing."` |

`infer.py` **[VERIFIED]**: imports `argparse, base64, json, os, subprocess, sys, tempfile,
time, concurrent.futures, requests`, `fitz` (PyMuPDF), `sglang`. Functions `pdf_to_images()`,
`encode_image()`, `build_content()`, `start_server()`, `infer_one()`,
`collect_stream_silent()`, `run()`. Serves `baidu/Unlimited-OCR` on
`http://127.0.0.1:10000`, attention backend `"fa3"` (FlashAttention-3), `context_length=32768`,
`temperature=0`, **PDF rasterised at 300 DPI**, `--concurrency` default 8, timeout 1200 s, 5
retries. Deployment paths: transformers, **vLLM (Docker, CUDA 12.9/13.0)**, **SGLang
(OpenAI-compatible API — recommended)**.

### 2.3 Verified benchmarks

OmniDocBench v1.5, vs DeepSeek-OCR baseline **[VERIFIED, paper]**:

| Metric | Unlimited OCR | Δ vs DeepSeek-OCR |
|---|---|---|
| Overall | **93.23%** | +6.22 (DeepSeek-OCR 87.01%) |
| Text edit distance | 0.038 | −0.035 |
| Formula CDM | 92.61% | +9.24 |
| Table TEDS | 90.93% | +5.96 |
| Table TEDS-S | 94.07% | +5.27 |
| Read-order edit distance | 0.045 | −0.041 |

OmniDocBench v1.6 **[VERIFIED]**: Unlimited OCR **93.92**, Qianfan-OCR (4B) 93.90,
Logics-Parsing-v2 (4B) 93.33 — i.e. **SOTA by 0.02 points**, a statistical tie with two other
2026 models.

Long-horizon, in-house set **[VERIFIED, paper]**:

| Pages | Distinct-20 | Distinct-35 | Edit distance |
|---|---|---|---|
| 2 | 99.76% | 99.87% | 0.0362 |
| 5 | 99.78% | 99.98% | 0.0452 |
| 10 | 97.49% | 99.83% | 0.0526 |
| 20 | 98.73% | 99.89% | 0.0572 |
| 40+ | 96.08% | 96.90% | **0.1069** |

Throughput **[VERIFIED]**: 5,580 TPS at 512 concurrency (vs DeepSeek-OCR 4,951, +12.7%); at
6,000 output tokens it "lags by 35%" against a standard-attention baseline on raw speed while
holding constant memory.

Third-party benchmark on the HF card **[VERIFIED, but note it is unflattering]**: on
`llamaindex/ParseBench`, mean **46.17**, Text Content **86.81**, **Text Formatting 0.97**. The
formatting score is near-zero, which is a strong hint that raw output needs the documented
detection-marker post-processing before it is usable as Markdown.

Hardware **[INFERRED, secondary source — corrected 2026-10-17]**: ~**7 GB VRAM for FP16/BF16
inference** (Spheron's GPU recommender page — a third-party tool, not Baidu docs). That is a
memory figure for the weights. It says nothing about which GPUs the recommended serving path
runs on, and this paragraph used to read it as "a single GPU ≥8 GB is sufficient", which the
serving documentation contradicts. **[VERIFIED 2026-10-17]** The README's SGLang command
selects `--attention-backend fa3`, and SGLang's own cookbook entry for the model
(`unlimited-ocr.jsx`, `supportedHardware`) lists **H100, H200, B200, B300, GB200 and GB300**
as merged (`sgl-project/sglang` commit `1589603114`, 2026-06-27, under `docs_new/`) and
**H100 only** at the current head (`aaf5f397a5`, 2026-10-16, under `docs/`). A small card is
therefore not a documented SGLang target. The one third-party timing on a Tesla T4 (issue
#100, bfloat16: 14.6, 30.9 and 20.6 s per page against Tesseract's 0.78–1.79 s) does not say
which inference path it used. SGLang is "highly recommended" over transformers for speed and
cache handling. I found **no first-party pages/second figure**.

Stated limitation, verbatim **[VERIFIED]**: "Unlimited OCR cannot achieve truly unlimited
parsing under a finite context length (e.g., 32K), as it is also constrained by the prefill
length." Future work: 128K training, automatic prefill KV chunk fetching to "simulate
page-flipping."

### 2.4 Arabic / RTL support — explicit findings

This is the section the assignment flagged as first-order, so the labelling is strict.

- **[VERIFIED] No Arabic support is documented anywhere.** The README, the HF model card, and
  the paper contain **no language list, no per-language benchmark, and no language breakdown of
  the ~2M training samples**. The paper describes training data only by *document type*
  (academic papers, books, textbooks, exam papers, magazines, newspapers, notes) — never by
  language.
- **[VERIFIED] The HF card carries a `multilingual` tag with nothing behind it.** A tag is not
  evidence of Arabic competence.
- **[VERIFIED, corrected 2026-10-17] Four open issues ask for language information. Two have a
  maintainer answer, and it confirms the gap; two have none** (each issue and its comments read
  with `gh api` on 2026-10-17):
  - **#3 "Language Support"** — opened by `Obeidat98`, 22 Jun 2026: "What languages does this
    tool currently support?" — open, **answered by a maintainer** (`MurphyYin`, repository
    contributor) on 23 Jun 2026: "In this version, we mainly support English and Chinese.", and
    on 25 Jun 2026: "We are currently collecting more multilingual training data and plan to
    release a future version of the model with language coverage aligned as closely as
    possible with the Deepseek-OCR supported language list."
  - **#25 "Language support list"** — `maifeeulasad`, 25 Jun 2026 — open, **answered by the same
    maintainer** on 25 Jun 2026: "We currently mainly support Chinese and English. We are
    collecting more multilingual datasets for training, and plan to release a future version
    of the model with broader language support."
  - **#89 "Enhancement / Discussion: Benchmark and Support for Arabic Language Parsing via
    arafix"** — `bio-colab`, 3 Aug 2026 — an offer to benchmark Arabic and contribute Arabic
    native-PDF samples, naming exactly Eulen's problem set: "right-to-left layout, complex
    ligatures, letter-joining rules, and encoding/stream issues in native PDFs." **Open, no
    assignee, no label, no comments.**
  - **#95 "ArabicOCR"** — `BizMapper`, 12 Aug 2026: "When are we expecting the support for
    Arabic OCR?" — open, no comments.
- **[VERIFIED] There is a reported RTL failure mode on a sibling script.** Issue **#90**
  (`aseel1`, 4 Aug 2026): "Hebrew text: model outputs a hallucinated token while Latin text on
  the same image is read correctly." Hebrew is not Arabic, but it is RTL, and the failure is
  *asymmetric within a single image* — the Latin run on the same page is fine. That is the
  signature of a script the decoder was not trained on, and it is the single most predictive
  data point available. **[INFERRED]** that Arabic is likely to behave similarly; **only a
  direct test on real Jordanian textbook pages settles it.**
- **[VERIFIED] Ecosystem interest is real but also unanswered**: `docling-project/docling` #3679
  proposes it as a VLM OCR preset, `immich-app/immich` #30624 as an OCR option,
  `ollama/ollama` #16938 as a model request — none of which say anything about Arabic.

**Conclusion, stated plainly:** Unlimited-OCR is **not a defensible choice for Eulen's
Arabic-language book library on current evidence**, and the burden of proof sits on a test
Eulen would have to run itself. Its *English/Chinese* document-parsing numbers are genuinely
state-of-the-art, and its long-horizon property is architecturally novel — those are real,
verified, and separately useful.

### 2.5 Applicability to Eulen, by subsystem

**Document processing / indexing / reading — the only high-relevance subsystem, and it splits
into two very different cases.**

*Case A — the in-house book-scanning pipeline (`AIMWARE_CONCEPT.md` §4.2).* The R-SWA
long-horizon property is a real fit here in principle: a scanned chapter is exactly a
"dozens-of-pages in one forward pass" workload, and constant KV cache means predictable batch
cost. The verified numbers say quality degrades meaningfully past ~20 pages (edit distance
0.0572 at 20 pages → **0.1069 at 40+**, and Distinct-20 drops to 96.08%). **[INFERRED]** the
right operating point is chapter-sized batches of ≤20 pages, not whole books — which
substantially reduces the advantage over per-page parsers, since per-page parsers parallelise
trivially across GPUs anyway. Combined with the undocumented Arabic support, the case is weak.

*Case B — user-facing attachment OCR (`EULEN_UX_BLUEPRINT.md` §4.2 "scanned pages", §6.4).*
Here the workload is **1–20 phone-camera pages, interactive latency, unpredictable quality**.
Long-horizon batching is worth nothing, a 3B MoE needs a warm GPU, and the ~7 GB VRAM figure
means a dedicated always-on GPU per replica. **[INFERRED]** This is the wrong tool for the
interactive path.

**Citation & grounding UX (§6.2) — genuinely relevant.** Unlimited-OCR emits **coordinates
normalised to 0–1000** and `<page>` delimiters **[VERIFIED]**. That is precisely the raw
material for anchoring a verbatim quote to a rectangle on a page image — the same provenance
shape PixelRAG produces from the other direction (§1.6 idea 1). Any OCR engine Eulen picks
**must emit bounding boxes**, and this is a concrete demonstration that modern VLM-OCR does.

**Infrastructure — one important scope clarification.** Running an OCR model on a GPU is **not**
a violation of "no self-hosted fine-tune / no training" (`AIMWARE_CONCEPT.md` §4.2.1), which
governs the *LLM serving Eulen's conversations*. OCR is offline batch document preprocessing.
That said, the economics discipline still applies: an always-on GPU for the interactive
attachment path is a standing cost, whereas the book-library path is a bounded batch job that
can rent capacity (DeepInfra lists A100 at $0.89/hr, H100 at $1.79/hr **[VERIFIED, secondary
source]**) and shut down. **[INFERRED]** Those are two different cost structures and should be
two different engineering decisions.

**Model performance / agent performance / Council / web search / memory — no relevance found.**
R-SWA is theoretically interesting for any long-output decode (the paper explicitly names ASR
and translation), but it is a *training-time architectural change* to a model, and Eulen trains
nothing. **[INFERRED]** Retain as reading, not as an option.

### 2.6 Non-obvious, transferable ideas

1. **Constant-KV-cache decoding for long structured outputs** — R-SWA's core insight (attend to
   *all* reference tokens + a sliding window of *own* output) is a clean answer to "why does
   long-form transcription get slower and worse." Useful as a lens when evaluating any future
   long-output component. **[VERIFIED concept → retain as reference]**
2. **Synthetic long-document training by concatenating single pages (2–50)** — a data trick
   worth knowing exists, though inapplicable to Eulen directly.
3. **The `no_repeat_ngram_size=35` + `ngram_window` guard** — a practical, verified mitigation
   for the repetition-collapse failure mode that all VLM-OCR models exhibit on dense pages.
   Whatever engine Eulen uses, **the ingestion pipeline needs an explicit repetition/degeneracy
   detector on OCR output**, because a silently repeated paragraph poisons a retrieval index
   invisibly. **[VERIFIED → adapt as idea]** This is a real gap in Eulen's §4.2 pipeline
   description, which lists "text cleaning" without saying what it defends against.
4. **`temperature=0` + 300 DPI rasterisation as the reference PDF settings** — a concrete,
   verified starting configuration for a scan pipeline.
5. **The near-zero ParseBench "Text Formatting" score (0.97)** is a useful warning: OmniDocBench
   SOTA does not imply clean Markdown out of the box. **Budget for post-processing.**
   **[VERIFIED → retain]**

### 2.7 Blind spots in Eulen's design that this repo exposes

- **`AIMWARE_CONCEPT.md` §4.2's pipeline names OCR as a single step with no engine selection
  criteria and no Arabic acceptance bar.** Unlimited-OCR is the perfect illustration of why that
  is dangerous: a model can be #1 on the leading document-parsing benchmark and still have
  **zero evidence** of competence on the majority language of Eulen's corpus. Eulen needs a
  written **Arabic OCR acceptance gate** (a held-out set of real Jordanian textbook pages, a CER
  threshold, and mixed Arabic/English/formula pages) before any engine is chosen.
- **No repetition/degeneracy check is specified in "text cleaning."** (see idea 3 above).
- **No statement that OCR must emit bounding boxes.** §6.2's citation promise silently depends
  on it.
- **The interactive vs batch OCR split is not acknowledged anywhere.** §4.2 (book library) and
  §6.4 / UX §4.2 (student scans) are treated as one "OCR" capability; they have opposite
  latency, quality, and cost profiles and almost certainly want different engines.

### 2.8 Concrete opportunities — disposition, effort, impact

| # | Opportunity | Disposition | Effort | Impact | Cost-efficiency read |
|---|---|---|---|---|---|
| 1 | Adopt Unlimited-OCR as Eulen's primary book-library OCR | **Do not — not on current evidence** | — | — | Undocumented Arabic + verified RTL failure on Hebrew (#90) + maintainers answering that the model "mainly" supports English and Chinese (#3, #25) + two language issues with no response (#89, #95). Would need Eulen to fund the benchmark Baidu hasn't published |
| 2 | Test it on a 200-page Arabic/English Jordanian textbook sample alongside PaddleOCR-VL and Qari-OCR | **Test experimentally** | Low to medium (MIT license; `infer.py` needs the SGLang build with `fa3`, whose documented hardware is H100-class — not a ~7 GB card; see §2.3) | High — settles the question with data instead of inference | Excellent ratio; this is a 1–2 day experiment that de-risks a foundational choice |
| 3 | Require bounding-box output from whatever OCR engine is chosen | **Adopt as a hard requirement** | Trivial to state, medium to honour downstream | High — §6.2 depends on it | Strong |
| 4 | Add repetition/degeneracy detection to the "text cleaning" stage | **Adapt as idea, adopt** | Low | Medium-high — prevents silent index poisoning | Strong |
| 5 | Chapter-sized (≤20 page) OCR batching rather than whole-book | **Adapt as idea** | Low | Medium — quality/throughput tradeoff, verified by the long-horizon table | Good |
| 6 | R-SWA as an architectural technique | **Retain as reference** | — | — | Interesting, unusable without training |
| 7 | Use it as the *English*-language OCR path only, if the Arabic test fails but the English test passes | **Consider after test 2** | Medium (two-engine pipeline) | Medium | Only worth it if the English-side margin over a single multilingual engine is measurably large — otherwise one engine is cheaper to operate |

---

## 3. Complementary Python package / model landscape

Grouped by role. **Arabic findings are labelled explicitly in every row.**

### 3.1 VLM document parsers (OCR + layout + reading order in one model)

**PaddleOCR-VL / PaddleOCR-VL-0.9B** — *the most important finding in this section.*
**[VERIFIED]** Also from Baidu (`PaddlePaddle/PaddleOCR-VL`, **Apache-2.0**), architecture =
**NaViT-style dynamic-resolution visual encoder (init from Keye-VL) + ERNIE-4.5-0.3B LLM +
2-layer GELU MLP projector, merge size 2**, ~**0.9B params** (≈1.0B on the card, BF16).
- **Arabic: [VERIFIED and quantified.]** The paper (arXiv:2510.14528) states **109 languages**
  including "Russian, Arabic, and Hindi", and reports a **per-language in-house OCR benchmark**
  where **Arabic edit distance = 0.122**, versus **Qwen2.5-VL-72B 0.405** and **MinerU2.5
  0.978**. Scripts evaluated: Arabic, Korean, Tamil, Greek, Thai, Telugu, Devanagari, Cyrillic,
  Latin, Japanese. **This is the only model in this entire report with a published Arabic
  document-parsing number.**
- Benchmarks: OmniDocBench **v1.5 overall 92.56**, text edit distance **0.035**, formula CDM
  **91.43**; olmOCR-bench **80**. Note that Unlimited-OCR's 93.23 is *higher overall*, but
  PaddleOCR-VL's text edit distance (0.035) is *better* than Unlimited-OCR's (0.038)
  **[VERIFIED both]** — and text fidelity is what matters most for a retrieval corpus.
- Throughput **[VERIFIED]**: **1.22 pages/s, 1,881 tok/s on a single A100 (vLLM)**; the paper
  reports **43.7 GB VRAM** in that configuration (an HF discussion thread complains about the
  same figure) — **[INFERRED]** this is vLLM KV/preallocation, not the 0.9B weights (~2 GB
  BF16), and is tunable via `gpu_memory_utilization`.
- Deployment: transformers (+flash-attn), vLLM, and the PaddleOCR library's CLI/Python API.
- **Where it plugs into Eulen:** primary candidate for **both** the book-library batch pipeline
  and the interactive attachment path. 0.9B is small enough to be economical; Apache-2.0 is
  clean for a paid product; Arabic is measured, not assumed.

**dots.ocr (`rednote-hilab/dots.ocr`)** — **[VERIFIED]** 1.7B-LLM VLM unifying layout detection
and content recognition with reading order, released 2025-07-30. Claims **~100 languages** and
an in-house benchmark of **1,493 PDF images across 100 languages**, with stated "decisive
advantages" on low-resource languages. SOTA on OmniDocBench for text/tables/reading-order at
release; formula recognition comparable to Doubao-1.5 / Gemini-2.5-Pro.
- **Arabic: [INFERRED]** — covered by the "~100 languages" claim and the multilingual benchmark,
  but **no per-language Arabic number was found**. Weaker evidence than PaddleOCR-VL.
- **Where it plugs in:** second candidate in the same slot; particularly worth testing for
  **layout detection on complex textbook pages**, which it treats as a first-class output.

**MinerU 2.5** — **[VERIFIED]** 1.2B VLM, leads OmniDocBench across categories: text edit
0.047, formula CDM 88.46, table TEDS 88.22, TEDS-S 92.38, reading-order edit 0.044. Strongest
reputation on **CJK**.
- **Arabic: [VERIFIED — poor.]** PaddleOCR-VL's per-language table records **MinerU2.5 Arabic
  edit distance 0.978**, i.e. effectively unusable on Arabic. This is a competitor-published
  number and should be treated with the usual caution, but it is the only Arabic datapoint for
  MinerU I found. **Do not select MinerU for the Arabic corpus.**

**olmOCR 2 (`allenai/olmocr`)** — **[VERIFIED]** Apache-2.0, a fine-tune of **Qwen2.5-VL-7B-
Instruct** on `olmOCR-mix-1025`, trained with "unit test rewards" (arXiv:2510.19817).
- **Arabic: [VERIFIED — explicitly not supported.]** The model documentation states it was
  fine-tuned on **English** documents using a multilingual base VLM, and that "other languages
  may work"; **olmOCR-Bench is an English-language benchmark.** Strong English-side tooling,
  wrong tool for Eulen's majority corpus.

**granite-docling-258M (IBM)** — **[VERIFIED]** Apache-2.0, released Jan 2026, Granite-3
backbone + SigLIP2 encoder, replacing SmolDocling-256M-preview. **Arabic: [VERIFIED —
experimental.]** IBM's own materials describe Japanese, Arabic and Chinese support as
**experimental**. Extremely small (258M) — attractive on cost, but "experimental" is not an
acceptance gate.

### 3.2 Arabic-specialist OCR

**QARI-OCR (`NAMAA-Space/Qari-OCR-*`)** — **[VERIFIED]** arXiv:2506.02295, a series fine-tuned
from **Qwen2-VL-2B-Instruct** on synthetic Arabic data. **QARI v0.2 reports WER 0.160, CER
0.061, BLEU 0.737** on diacritically-rich text — described as open-source SOTA for Arabic at
publication. Explicitly handles **tashkeel**, diverse fonts, and low-resolution images.
- **Where it plugs into Eulen:** a **specialist fallback / second-opinion engine** for
  Arabic-heavy pages, and a very strong candidate for the **evaluation baseline** in the Arabic
  acceptance gate. Caveat **[INFERRED]**: trained heavily on *synthetic* Arabic; real
  phone-camera scans of Jordanian textbooks are a different distribution, and a 2B Qwen2-VL
  derivative is likely weaker on **mixed Arabic/English/formula/table** pages than a
  purpose-built layout parser.

**Baseer** — **[VERIFIED]** an Arabic document-to-Markdown VLM trained on ~500K synthetic +
real Arabic documents; best **WER 0.25** and **TEDS 66** on the **Misraj-DocOCR** benchmark
(400 expert-verified Arabic images), reported to beat most open and commercial systems there.
- **Where it plugs in:** the closest published match to Eulen's actual task shape
  (**document → Markdown, in Arabic, with table structure**). Worth including in the bake-off.

**KITAB-Bench (`mbzuai-oryx/KITAB-Bench`, ACL 2025 Findings)** — **[VERIFIED]** the evaluation
asset, not a model: **8,809 samples, 9 domains, 36 sub-domains**, including handwriting, tables,
and 21 chart types. Headline result: **VLMs beat classical OCR on Arabic by ~60% average CER**,
with **Gemini-2.0-Flash CER 0.13 / WER 0.32**, **Tesseract CER 0.54**, **EasyOCR CER 0.58**,
**PaddleOCR (classical) CER 0.79**, and **Surya CER 4.95** (catastrophic).
- **This is the single most useful artifact in this section for Eulen**: it is a ready-made,
  peer-reviewed Arabic OCR acceptance gate. **[INFERRED]** Pairing KITAB-Bench with a small
  in-house set of real Jordanian textbook pages would satisfy the acceptance-gate gap identified
  in §2.7 at very low cost.
- **Version caveat [VERIFIED]:** the Surya and PaddleOCR figures are from the **early-2025
  classical** versions. Surya 2 is now a single VLM and PaddleOCR-VL is a different model
  entirely; those numbers must **not** be carried forward to the current releases.

### 3.3 Classical / pipeline OCR engines

| Tool | License | Arabic finding | Role for Eulen |
|---|---|---|---|
| **Tesseract / `pytesseract`** | Apache-2.0 | **[VERIFIED]** `ara` traineddata exists; KITAB-Bench **CER 0.54** — poor on real Arabic documents | Only as a cheap sanity baseline, or for born-digital Latin text. Not a corpus engine |
| **EasyOCR** | Apache-2.0 | **[VERIFIED]** supports Arabic; KITAB-Bench **CER 0.58** | Same as above |
| **PaddleOCR (classical, non-VL)** | Apache-2.0 | **[VERIFIED]** KITAB-Bench **CER 0.79** | Superseded for Eulen's purposes by PaddleOCR-VL |
| **docTR** (Mindee) | Apache-2.0 | **[SPECULATIVE]** — I found no Arabic benchmark; its recognition models are predominantly Latin-script | Not a candidate for Arabic |
| **Surya / Surya 2** (`datalab-to/surya`) | **Code Apache-2.0; weights modified AI-Pubs OpenRAIL-M — free only under $5M funding/revenue** **[VERIFIED]** | **[VERIFIED, but version-split]** claims 90+ languages incl. Arabic; **Surya v1 scored CER 4.95 on KITAB-Bench**. Surya 2 is a single VLM doing layout + OCR + tables and has not, as far as I found, been re-benchmarked on Arabic | **License is a real constraint for a paid product** — the revenue cap makes it a licensing decision, not just a technical one. Flag before any adoption |
| **RapidOCR / OcrMac / NVIDIA Nemotron OCR** | varies | **[VERIFIED]** all are pluggable Docling OCR backends | Relevant only as Docling backends |

### 3.4 Document-pipeline frameworks (the layer *around* the OCR model)

**Docling (IBM)** — **[VERIFIED]** **MIT**, pluggable OCR backends (EasyOCR, Tesseract,
RapidOCR, OcrMac, NVIDIA Nemotron OCR), plus its own `granite-docling` VLM. Multilingual support
for Arabic/Chinese/Japanese is **flagged experimental and not enterprise-validated**.
- **Where it plugs into Eulen:** this is the strongest candidate for the **pipeline harness** —
  the format detection, page iteration, structured `DoclingDocument` model, and export layer —
  with a *different* model doing the actual Arabic recognition. That separation (harness ≠
  engine) is exactly the "dependency-first, no manual sloppy work" posture
  `AIMWARE_CONCEPT.md` §4.13 asks for, and it keeps the engine choice swappable while the
  Arabic evidence matures. **[INFERRED]**
- Ecosystem signal **[VERIFIED]**: Docling issue #3679 is an open request to add Unlimited-OCR
  as a VLM OCR preset — i.e. the harness/engine split is how the ecosystem is already thinking.

**Marker / Marker 2 (`datalab-to/marker`)** — **[VERIFIED]** Marker 2 balanced scores **76.0%
on olmOCR-bench at 2.9 pages/s**, >5× MinerU's pipeline throughput (MinerU 72.7% at 0.54
pages/s). **Same OpenRAIL-M weights-licensing constraint as Surya** (same vendor).
**[SPECULATIVE]** Arabic quality — no Arabic benchmark found. Fast, but the license question
must be answered first for a commercial product.

**`unstructured`** — general-purpose ingestion for many formats with OCR delegation.
**[SPECULATIVE]** on Arabic. Its real value to Eulen is the **non-PDF attachment types**
(§6.4's per-type capability-and-risk test) rather than scanned books. **Note:** enumerating
which types pass is **Open Risk #4** and this report does not enumerate them.

**LayoutParser** — **[INFERRED, from general knowledge of the project rather than a file I
opened this session; treat as unverified]** a classical layout-detection toolkit (Detectron2-era
models). Largely superseded by VLM parsers that do layout and recognition jointly. Retain as
reference only.

**Nougat (Meta)** — academic-PDF → LaTeX/Markdown transformer. **[INFERRED]** Latin-script
scientific documents only; no Arabic path. Interesting only for the **formula-heavy English**
subset of the corpus, and PaddleOCR-VL's CDM 91.43 / Unlimited-OCR's 92.61 both exceed what
Nougat was built to do.

**PyMuPDF / `pymupdf4llm`** — **[VERIFIED by dependency]** PyMuPDF ≥1.27.2.3 is a core PixelRAG
dependency and `fitz` is what Baidu's `infer.py` uses for PDF rasterisation. For **born-digital**
PDFs (some Jordanian university material will be), direct text extraction is free, exact, and
strictly better than OCR — **[INFERRED]** Eulen's §4.2 pipeline should branch on
born-digital-vs-scanned before spending a GPU-second, which the current linear pipeline
description does not do.

### 3.5 Vision-retrieval models (the ColPali family — PixelRAG's alternative)

**ColPali / ColQwen2 / ColQwen2.5 (`vidore/*`)** — **[VERIFIED]** ColQwen2.5 is a
**Qwen2.5-VL-3B** extension producing **ColBERT-style multi-vector (late-interaction)**
representations of page images. Training set: **127,460 query-page pairs**, 63% academic
datasets + 37% synthetic web-PDF pages, and **"the training set [is] fully English by design to
study zero-shot generalization to non-English languages."**
- **Arabic: [VERIFIED — English-trained by design; explicitly a zero-shot question.]**
- **Multilingual variants exist [VERIFIED]**: `tsystems/colqwen2.5-3b-multilingual-v1.0` and
  `Metric-AI/ColQwen2.5-7b-multilingual-v1.0` / `Metric-AI/colqwen2.5-3b-multilingual`, trained
  with `llamaindex/vdr-multilingual-train`. **[SPECULATIVE]** whether Arabic is in that mix at
  useful quality — I did not verify the language composition of `vdr-multilingual-train`.
- **Where it plugs into Eulen:** this is the **direct, better-suited alternative to PixelRAG's
  single-vector approach at Eulen's scale**. PixelRAG rejected late interaction *only* because
  30M tiles made it infeasible (§1.2, verified from the paper's limitations). At ~500K page
  images (§1.5 arithmetic) late interaction is affordable, and late interaction is materially
  better at **fine-grained, within-page localisation** — which is what a citation UX needs.
  **[INFERRED]**
- Efficiency literature exists: "Visual RAG Toolkit: Scaling Multi-Vector Visual Retrieval with
  Training-Free Pooling and Multi-Stage Search" (arXiv:2602.12510) and "Spatially-Grounded
  Document Retrieval via Patch-to-Region Relevance Propagation" (arXiv:2512.02660) —
  **[VERIFIED they exist]**; the latter's patch-to-region propagation is conceptually exactly the
  "show me *where on the page* this came from" primitive §6.2 needs. **[INFERRED]**

**Qwen3-VL-Embedding-2B / -8B** — **[VERIFIED]** Apache-2.0, **30+ languages including Arabic**,
2048-dim with **MRL down to 64**, 32K context, sentence-transformers / vLLM / SGLang support;
the 8B scores 77.8 on MMEB-V2 and 70.58 mean(Task) on MMTEB.
- **Where it plugs in:** the single-vector visual-retrieval option, with a documented Arabic
  claim that PixelRAG's English LoRA does not have. **[INFERRED]** If Eulen tests visual
  retrieval at all, test the **base Qwen3-VL-Embedding-2B at MRL-1024**, not the PixelRAG
  adapter — it is both more multilingual and pgvector-index-compatible (§1.5).

---

## 4. Cross-cutting synthesis for Group 3

Ranked by practical value × impact ÷ effort.

### 4.1 — Neither assigned repo has demonstrated Arabic competence, and a Baidu sibling does. **[VERIFIED]**

Unlimited-OCR publishes **no language list**, has **four open language issues** (#3, #25, #89,
#95) — the maintainer answered #3 and #25 with "mainly English and Chinese", and #89 and #95
have no response — and has a **verified RTL failure report on Hebrew** (#90) where Latin text
on the same image read correctly. PixelRAG's paper contains **no multilingual statement at all**
and its adapter is verified to be domain-brittle even within English. Meanwhile
**PaddleOCR-VL** — also Baidu, Apache-2.0, 0.9B — publishes an **Arabic edit distance of 0.122**
against MinerU2.5's 0.978 and Qwen2.5-VL-72B's 0.405.

*Action:* treat **PaddleOCR-VL as the default candidate**, **Qari-OCR and Baseer as Arabic
specialists in the bake-off**, and **Unlimited-OCR / dots.ocr as challengers that must earn
their place on an Arabic test**. Effort: low. Impact: foundational — it is the difference
between a corpus that works and a corpus that silently doesn't.

### 4.2 — Eulen has no Arabic OCR acceptance gate, and one exists off the shelf. **[VERIFIED asset, INFERRED application]**

`AIMWARE_CONCEPT.md` §4.2 names OCR as a pipeline step with no engine criteria, no quality
threshold, and no evaluation harness anywhere in the repo. **KITAB-Bench** (ACL 2025, 8,809
samples, 9 domains, 36 sub-domains, handwriting + tables + 21 chart types) plus **Misraj-DocOCR**
(400 expert-verified Arabic images) are published, ready to run, and were built for exactly this
decision. Add ~100 pages of real Jordanian textbook scans (including phone-camera captures, per
`EULEN_UX_BLUEPRINT.md` §4.2) and the gate is complete.

*Action:* stand up the gate **before** choosing an engine. Effort: low-medium (days). Impact:
high — it converts the largest open technical risk in the book library from judgement to
measurement. This is the highest cost-efficiency item in the report.

### 4.3 — Pixel-space retrieval is a real, evidenced alternative to OCR-then-chunk, and Eulen's docs currently treat the OCR pipeline as settled when it was never compared. **[VERIFIED evidence, INFERRED implication]**

PixelRAG's verified numbers — **+9.1 pts on table-evidence, +7.9 on paragraph-evidence
SimpleQA**, 47.0 vs 42.5 on NQ-Tables, all at **token parity** (~875 visual tokens/tile vs
1024-token text chunks) — are a serious argument that text extraction discards retrievable
signal on exactly the content type a STEM textbook is made of.

Three things stop this from being a recommendation to switch:
1. **The reader must be a VLM.** Eulen's served model is a text model, and changing that touches
   the **[OPEN]** provider/model question (`AIMWARE_CONCEPT.md` §4.2.1). *Not resolved here.*
2. **The citation contract wants verbatim text** (§6.2), and pixels are not quotable.
3. **PixelRAG's cost lever is LoRA-based compression training**, which "no training of any kind"
   forecloses. **[VERIFIED constraint × VERIFIED table]**

*Action:* **do not switch; do document.** Record in `AIMWARE_CONCEPT.md` §4.2 that the
OCR-then-chunk pipeline was chosen over visual retrieval **without a comparison**, and that a
**hybrid** — visual embeddings for *ranking*, OCR text for *quoting and reading* — is an
untested option. Run it as a bounded experiment on ~50 books. Effort: medium (1–2 weeks).
Impact: potentially large; at minimum it closes a real reasoning gap. **This is the one place
where Group 3 argues an existing assumption should become a documented open question rather
than remain an unexamined default.**

### 4.4 — Both repos independently converge on rectangle-addressed provenance; Eulen's citation UX silently depends on it and nowhere requires it. **[VERIFIED both sides]**

PixelRAG's `Hit` carries `(article_id, tile_index, chunk_index, y_offset, tile_height,
article_pages)` and can return the crop. Unlimited-OCR emits **0–1000-normalised coordinates**
and `<page>` delimiters. `EULEN_UX_BLUEPRINT.md` §6.2 promises "the passage, not just a title"
— and `AIMWARE_CONCEPT.md` §4.2's pipeline never says OCR must emit boxes or that chunks must
retain page rectangles.

*Action:* make **bounding-box emission and rectangle-preserving chunking a hard requirement** of
the ingestion pipeline, and store `(doc_id, page, rect)` on every chunk so a citation can show
the quote *and* the page region it came from. Effort: low if decided now, expensive if
retrofitted after a corpus is built. Impact: high — it is the difference between §6.2 shipping
as designed and shipping as a title list.

### 4.5 — Four cheap, concrete engineering constraints that are free now and costly later. **[mixed, labelled]**

1. **pgvector's HNSW ceiling is 2,000 dims (`vector`) / 4,000 (`halfvec`)** **[VERIFIED]**, and
   Qwen3-VL-Embedding-2B is natively **2048** **[VERIFIED]** — so any visual-embedding
   experiment on Eulen's Postgres must use **MRL truncation to ≤1024/1536** or `halfvec`.
   **[INFERRED conclusion]**
2. **Add repetition/degeneracy detection to "text cleaning."** Unlimited-OCR ships
   `no_repeat_ngram_size=35` for a reason; a silently duplicated paragraph poisons a retrieval
   index invisibly. **[VERIFIED mitigation → adapt]**
3. **Branch born-digital vs scanned before spending GPU time** — PyMuPDF text extraction is
   exact and free where the PDF has a text layer. §4.2's pipeline is described linearly with no
   such branch. **[INFERRED]**
4. **Split interactive attachment OCR from batch book-library OCR as two engineering decisions.**
   Opposite latency, quality, and cost profiles; §4.2 and §6.4 currently imply one capability.
   **[INFERRED]** Also note that running an OCR model on a GPU is *not* a violation of
   §4.2.1's no-self-hosting rule, which governs the conversational LLM — but the standing-cost
   difference between an always-on interactive GPU and a rent-and-release batch job is real
   (DeepInfra A100 $0.89/hr, H100 $1.79/hr **[VERIFIED, secondary source]**).

Effort for all four: low. Impact: medium each, high in aggregate, and all four are cheap only
while the pipeline is still on paper.

---

## 5. What I could not verify

Stated explicitly rather than glossed, per `CLAUDE.md` §6.6:

- **Unlimited-OCR's actual Arabic CER/WER.** No published number exists from any source I found.
  The Hebrew failure in issue #90 is suggestive, not conclusive.
- **PixelRAG base-checkpoint retrieval quality on Arabic scanned textbook pages.** No benchmark
  exists; Qwen3-VL-Embedding's "30+ languages including Arabic" is a model-card claim, not a
  document-retrieval measurement.
- **Unlimited-OCR first-party throughput (pages/s) and official VRAM figures.** The ~7 GB figure
  is from a third-party GPU-recommender page, not Baidu documentation, and is a memory figure
  only: it is not evidence of which GPUs the SGLang serving path supports (§2.3).
- **Any benchmark of Unlimited-OCR by Eulen.** None was run: it is not among the engines the
  OCR acceptance gate scored (`eval/ocr/README.md`).
- **The language composition of `llamaindex/vdr-multilingual-train`**, and therefore the real
  Arabic capability of the multilingual ColQwen2.5 variants.
- **Arabic performance of Marker 2, docTR, dots.ocr (per-language), and Surya 2.** Only
  Surya **v1** has an Arabic number (KITAB-Bench CER 4.95) and it should not be carried forward
  to Surya 2.
- **Whether any managed/serverless provider hosts PaddleOCR-VL, dots.ocr, or Unlimited-OCR as an
  API.** I searched and found nothing; the working assumption must be self-hosted GPU for OCR.
- **`embed.py`'s embedding dimension is never hardcoded** — it is inferred from model output at
  runtime, so the 2048 figure comes from the Qwen model card, not from PixelRAG's code.
- **LayoutParser's current state** — included above from general knowledge, not from a file read
  this session; treat that row as unverified.
