# Unlimited-OCR evaluation against Eulen

- Source: https://github.com/baidu/Unlimited-OCR, cloned depth 1 at commit `92ad94b53a51950fea0416aced42331dfb4dd59e` (authored 2026-10-12), examined 2026-10-15.
- Project: `aimware-ai/eulen-backend`, `origin/main` at `6e97525fdd88f49730d69082d7fad23a363eec60` (fetched 2026-10-15; the worktree branches from it).
- Runtime of every executed run: Python 3.13.16, uv 0.11.32, `uv sync --frozen` (default groups; the `ingest` group is not installed, so `pypdf` and the Azure SDK are absent), Linux, 4 CPUs, 15 GB RAM, no GPU.
- Environment limits that apply to every item: `huggingface.co`, `modelscope.cn`, `arxiv.org`, `api.deepinfra.com`, `recipes.vllm.ai` answer the egress proxy with 403/tunnel failure; no `INGESTION_*`, `AZURE_*` or `INFERENCE_*` variable is set, so no hosted engine can be called.

## 1. Findings

No finding was proven for this source. Every item examined is in §2 with its proof of rejection, and every unit examined is in §3.

## 2. Rejected

Each item: source location, proof, conflict with a `[DECIDED]` item or closure of an `[OPEN]` item. `[DECIDED]` and `[OPEN]` are the tags defined at `EULEN_BACKEND_ARCHITECTURE.md:31-35`. No item below closes an `[OPEN]` item.

### R1. Unlimited-OCR (3B-A0.5B, MIT code) as an Eulen OCR engine, self-hosted or hosted

- **Source.** `README.md:46-131` (transformers), `:133-149` (vLLM), `:151-294` (SGLang), `LICENSE` (MIT, "Copyright (c) 2026 Baidu"), model id `baidu/Unlimited-OCR`.
- **Proof.**
  1. Not measurable here: `nvidia-smi` is absent, and the weights, model card and hosted recipes are unreachable (403). No Arabic number for this model exists in this evaluation; it is recorded as unverified in §3.7.
  2. Maintainer statements, fetched live 2026-10-15: issue #3 (MurphyYin, Contributor, 2026-06-23) "In this version, we mainly support English and Chinese" and 2026-06-25 "We are currently collecting more multilingual training data and plan to release a future version"; issue #25 (MurphyYin, 2026-06-25) "mainly supports Chinese and English". Open and unanswered: #89 (Arabic benchmark offer, 2026-08-03), #90 (Hebrew invoice at 200 DPI: empty output at every size preset, invented token on a header crop, 2026-08-04), #95 "ArabicOCR" (2026-08-12).
  3. Lineage: paper §4.2 (p. 8) starts from the DeepSeek-OCR checkpoint with the DeepEncoder frozen; paper §4.1 (p. 8) annotates single-page training data with PaddleOCR. Eulen's acceptance gate scored `deepseek-ocr-2` at Arabic typeset 0.454 / Arabic handwriting 0.052 and recorded `deepseek-ai/DeepSeek-OCR` as not reaching a comparable score (`eval/ocr/README.md:153-158`), and scored `paddleocr` at 0.722 / 0.386 (`eval/ocr/README.md:31-33`). Unlimited-OCR itself is not among the 14 engines scored.
  4. Headline benchmark carries no Arabic: OmniDocBench language tags are `en`, `simplified_chinese`, `en_ch_mixed` (opendatalab/OmniDocBench `README.md:237-240`); the paper's Table 1 (p. 9) and the in-house long-horizon set (§5.1, p. 8) name no Arabic.
  5. Serving requirements: the SGLang cookbook merged upstream lists `supportedHardware: ["h100","h200","b200","b300","gb200","gb300"]` with `--attention-backend fa3 --page-size 1` (sgl-project/sglang commit `1589603114`, `docs_new/src/snippets/configs/baidu/unlimited-ocr.jsx:6`); the README's own SGLang command uses `fa3` (`README.md:167-179`).
  6. Third-party timing, issue #100 (2026-09-28, Tesla T4, bfloat16, transformers): 14.6 s, 30.9 s, 20.6 s per page against Tesseract 0.78–1.79 s; our adopted engine's measured mean is 4.98 s per page (`eval/ocr/acceptance-v1/report.json`).
  7. The handwriting capability is declared only for engines a recorded run cleared (`eulen/knowledge/ingestion/runtime.py:117-130`); no run exists for this model.
- **Conflict.** None with a `[DECIDED]` item; the OCR engine is `[ARCHITECTURE — §32.12, §10.3.4]` (`EULEN_BACKEND_ARCHITECTURE.md:178`). A GPU worker kept running between batches contradicts `EULEN_BACKEND_ARCHITECTURE.md:2511` (`[ARCHITECTURE — §32.1]`) and `eulen/knowledge/ingestion/batch.py:4-8`.

### R2. Reference Sliding Window Attention (R-SWA)

- **Source.** Paper §3.4 (pp. 6–7), `Unlimited-OCR.pdf`; `assets/Unlimited-OCR.png`.
- **Proof.** It is a decoder attention change that exists only inside trained weights (paper §4.2: 4,000 steps, batch 256, 8×16 A800 GPUs). No Eulen component trains or serves a decoder it controls: OCR is a hosted service (`eulen/knowledge/ingestion/azure_ocr.py:300-307`) and the served LLM cannot be fine-tuned (`EULEN_BACKEND_ARCHITECTURE.md:718`, `:728`, `:2703`, `:2867`). The paper's ASR and translation uses (abstract; §7, p. 11) are stated as future work and ship no model.
- **Conflict.** None with a `[DECIDED]` item: §4.2.1 governs the served LLM, and the repository already records that running an OCR model on a GPU is outside it (`eval/launch/pixel_retrieval.json`, citing `doc/repo-research/GROUP3_PIXELRAG_UNLIMITEDOCR.md:911-913`). Rejection rests on there being no Eulen component that trains or serves an OCR decoder.

### R3. Decode-time no-repeat n-gram logit processor (`no_repeat_ngram_size=35`, window 128 / 1,024)

- **Source.** `README.md:94-104`, `:223-236`; `infer.py:33-34`, `:40-47`, `:197-202`; wheel `sglang/srt/sampling/custom_logit_processor.py:139-202`.
- **Proof.** It needs per-request logit access on a server the caller runs. `EULEN_BACKEND_ARCHITECTURE.md:724` and `:2428` record that logit-level libraries are "unavailable by architecture" behind a managed provider; the only generative OCR path Eulen registers calls `INFERENCE_BASE_URL/chat/completions` (`eulen/knowledge/ingestion/candidates.py:318-424`), and the production OCR engine is not a decoder Eulen controls. The guard's own failures are open upstream: issue #55 (2026-06-30; guard misses repeating units shorter than 35 tokens; 0.24 % of pages loop in gundam mode, 1.2 % in base mode; still open), issue #84 (2026-07-26; a digit-changing loop of 51,815 characters passes the guard), issue #58 (2026-07-02; sequential-number and boilerplate hallucination on image-only pages); issue #82 (2026-07-25; llama.cpp, CPU: output repeats until stopped; the reporter's repetition stopped after a repeat penalty of 1.2 over a 512-token window, a larger context and 300-DPI input).
- **Conflict.** None with a `[DECIDED]` item. Precluded by the recorded managed-provider constraint on logit access (`EULEN_BACKEND_ARCHITECTURE.md:724`, `:2428`, tagged `[EVIDENCE]`).

### R4. Repetition / degeneracy measurement (Distinct-n; repetition gate on OCR output)

- **Source.** Paper §5.1 (p. 8) definition of Distinct-n; Table 3 (p. 11); `README.md` n-gram parameters.
- **Proof.** Already shipped. `eulen/knowledge/ingestion/quality.py:141-153` (`repetition_ratio`) computes repeated n-grams over all n-grams, which equals 1 − Distinct-n; gate 2 is selected by `from_ocr` (`quality.py:181-184`, `chunking.py:288`). Executed run P1: 5,686 comparisons over 2,000 random texts at n = 8, 20, 35; maximum |(1 − Distinct-n) − `repetition_ratio`| = 1.11e-16. The bake-off already scores a looping decoder as zero fidelity: executed run P7 (`eulen/knowledge/ingestion/bakeoff.py:325-338`) gives `text_fidelity` 0.000 both for a loop alone and for a correct transcription followed by a 400-repeat loop (40.0× the truth length).
- **Conflict.** None.

### R5. Per-request retry and backoff in `infer.py`

- **Source.** `infer.py:205-227`.
- **Proof.** Executed run P2 against a loopback server: HTTP 400 and HTTP 401 are each retried 5 times with sleeps of 3, 6, 9, 12 s (30 s wasted, then `FAILED`); HTTP 502 is retried 5 times with the same schedule. Ours: retry only for 408/429/500/502/503/504 with the service's own `Retry-After` and a per-page deadline (`azure_ocr.py:200-205`, `:534-550`, `:701-736`); a refusal waiting cannot fix ends at once (`azure_ocr.py:549-550`).
- **Conflict.** None.

### R6. Longest-first dispatch (`infer.py:230-237` sorts images by file size, descending)

- **Source.** `infer.py:237`.
- **Proof.** Executed run P3 on the 120 real per-page latencies of `eval/ocr/acceptance-v1/report.json`, batches of 8, 4 workers: first-come order 166.6 s, an oracle that knows each page's true duration 162.8 s, a saving of 3.8 s = 2.30 %; over 2,000 random batchings the oracle saving has median 2.78 % and 5th–95th percentile 0.83 %–5.03 %. The report holds no per-case file size (keys: `case`, `language`, `modality`, `capture`, `reading_order`, `text_fidelity`, `table_structure`, `seconds`, `failed`, `grounding`), so the size–latency relation the source assumes has no data here. A file-size key is an approximation of that ordering.
- **Conflict.** None.

### R7. 300 DPI page rasterisation

- **Source.** `README.md:109`, `:124`, `:198`; `infer.py:26`, `:50-62`.
- **Proof.** The source reports no measurement for 300 versus another resolution. Ours is 200 DPI (`eulen/knowledge/ingestion/ocr.py:67-75`); a 300-DPI page has 2.25× the pixels (`ocr.py:70-72`). A recognition comparison of the adopted engine at 200 versus 300 DPI cannot be run here (no endpoint or key).
- **Conflict.** None.

### R8. PyMuPDF (`fitz`) for PDF-to-image conversion

- **Source.** `README.md:107-119`, `:161`, `:188-208`; `infer.py:50-62`.
- **Proof.** PyPI metadata fetched 2026-10-15: `pymupdf` 1.27.2.2 and the latest 1.28.2 both state "Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial License". `EULEN_BACKEND_ARCHITECTURE.md:2430` and `:2448` exclude it ("Excluded (§27)"). Our renderer is `pypdfium2` (`ocr.py:151`, `pyproject.toml` `pypdfium2>=5.13`).
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md` §27/§28 licensing register (`:2430`, `:2448`).

### R9. `<|det|>` post-processing (`remove_det`)

- **Source.** `README.md:296-327`.
- **Proof.** It parses one model's output markup. Executed run P5 with the function's text: a single-bracket box (`[10, 20, 500, 60]`) matches; a nested-bracket box does not match and the line passes through unchanged. No Eulen route consumes this markup; the engines Eulen registers return polygons (`ocr.py:192-226`, `azure_ocr.py:738-792`) or text without boxes (`candidates.py:332-337`).
- **Conflict.** None.

### R10. One-shot multi-page generation (`Multi page parsing.`, `<page>` delimiters, base mode)

- **Source.** `README.md:94-130`, `:262-269`; paper §5.4 and Table 3 (pp. 10–11).
- **Proof.** Table 3: edit distance 0.0362 (2 pages), 0.0452 (5), 0.0526 (10), 0.0787 (15), 0.0572 (20), 0.1069 (40+); Distinct-35 96.90 % at 40+. The set is in-house and unnamed by language. Eulen's engine is per page and its checkpoint is keyed per page image (`azure_ocr.py:488-559`, `checkpoint.py:102-104`), which a single multi-page generation cannot populate page by page.
- **Conflict.** None.

### R11. The bundled SGLang wheel and `infer.py` server lifecycle

- **Source.** `wheel/sglang-0.0.0.dev11416+g92e8bb79e-py3-none-any.whl` (3,073 entries), `infer.py:77-148`, `README.md:153-179`.
- **Proof.** The model support in the wheel is merged upstream (sgl-project/sglang commit `1589603114`, "model: support baidu unlimited-ocr (#29186)", 2026-06-27); the five files that PR touches and that the wheel contains (§3.4) differ from the merged versions by 54, 50, 30, 9 and 134 lines (executed diff); the wheel holds the unmerged versions. `infer.py` starts a local GPU server (`infer.py:94-136`); Eulen's OCR is a hosted call. Upstream defects open against `infer.py`: #102 (output filename collision; reproduced in run P5: `a/b.png` and `a__b.png` both map to `a__b.md`), #103, #104, #105. The README pins `kernels==0.9.0` in prose and installs `kernels==0.11.7` in the command (`README.md:154`, `:160`).
- **Conflict.** None.

### R12. Image modes (`gundam`, `base`, `tiny`, `small`, `large`) and 0–1000 normalised coordinates

- **Source.** `README.md:80-92`; wheel `sglang/srt/multimodal/processors/unlimited_ocr.py:18-50`; paper §3.3 (p. 6) and §4.1 (p. 8).
- **Proof.** Model-input settings meaningful only with R1. Coordinates in Eulen are already stored as fractions of the visible page (`eulen/knowledge/geometry.py`, `ocr.py:192-226`, `parsers.py:68-107`).
- **Conflict.** None.

### R13. OmniDocBench as an evaluation set

- **Source.** `README.md:296`; paper §5.1.
- **Proof.** Language tags exclude Arabic (opendatalab/OmniDocBench `README.md:237-240`); Eulen's gate is built from KITAB-Bench components that are Arabic and English (`eval/ocr/README.md:239-257`); §22.1 requires both languages. Licence of the benchmark repository: Apache-2.0 (its `LICENSE`).
- **Conflict.** None.

### R14. Streaming SSE consumption and token/TPS reporting (`collect_stream_silent`, `run`)

- **Source.** `infer.py:151-185`, `:267-300`.
- **Proof.** Eulen's hosted OCR candidate uses a non-streaming call and records provider-reported tokens and cost (`candidates.py:371-433`); the adopted engine is not a token stream. Chunks are counted as tokens in `infer.py:175`.
- **Conflict.** None.

### R15. One worker pool over every page, with no per-batch barrier

- **Source.** `infer.py:277-283` (one `ThreadPoolExecutor` over all page requests, results via `as_completed`); every page is rasterised before the pool starts (`infer.py:240-250`, `pdf_to_images` at `:242`); `README.md:272-287`.
- **Proof.** Executed run P4: the real `Pipeline._recognise`, the real `ocr.render_pages` and the real Azure engine pool, with the service call replaced by the latency measured per page in `eval/ocr/acceptance-v1/report.json` (120 pages, concurrency 4), over two 120-page image-only PDFs.

  | Page content (1700×2200, 200 DPI) | Mean PNG per page (first 8 pages) | Shipped loop, batches of 8 | One pool over all 120 pages, all pages rendered first |
  |---|---:|---:|---:|
  | Sparse dark marks on white | 385,015 B | 182.8 s | 167.0 s (−8.6 %) |
  | Grain over the whole page | 5,415,500 B | 308.5 s | 298.6 s (−3.2 %) |

  The source's form needs every rendered page held at once: 46.2 MB (sparse) to 649.9 MB (grain) for 120 pages, against the stated bound that "a 900-page scan never holds 900 rendered pages" (`eulen/knowledge/ingestion/pipeline.py:30-36`); the batch caller passes `keep_page_images=False` so that a 900-page book never sits in memory whole (`pipeline.py:350-352`, `eulen/knowledge/ingestion/batch.py:363-371`) and a document may have up to 5,000 pages (`eulen/knowledge/ingestion/hardening.py:70`). The interactive caller already retains every rendered page (`pipeline.py:528-529`, `eulen/knowledge/ingestion/upload.py:316`), so the memory argument does not apply there; the gain on that path is the table's.
- **Conflict.** None with a `[DECIDED]` item. Contradicts the memory bound stated at `pipeline.py:30-36` on the batch path.

## 3. Coverage ledger

### 3.1 Legend

Method: `read` = file read in full by line; `read-head` = leading lines read (docstring) and symbols searched; `executed` = code or data run; `enumerated` = listed, not opened; `scan` = regex over file contents; `live` = fetched from the live service 2026-10-15. Classification: `rejected (Rn)`, `no overlap`, `already present`. "SGLang package" means a wheel file belonging to the SGLang package per its `METADATA` (Homepage `github.com/sgl-project/sglang`); only the five files named in §3.4 were diffed against upstream.

### 3.2 Source repository units (10 tracked files)

| Unit | Method | Classification |
|---|---|---|
| `.gitignore` | read | no overlap |
| `CONTRIBUTING.md` | read | no overlap |
| `LICENSE` | read | MIT; no overlap with a code adoption |
| `README.md` (348 lines) | read; `remove_det` executed (P5); transformers, vLLM and SGLang blocks not executed (GPU) | R1, R3, R7, R8, R9, R10, R12, R15 (`:272-287`) |
| `infer.py` (330 lines) | read; `build_jobs`, `collect_dataset_images`, `infer_one`, `parse_args` executed (P2, P5); `get_ngram_processor_str`, `pdf_to_images`, `encode_image`, `server_ready`, `start_server`, `stop_server`, `collect_stream_silent`, `run`, `main` read only (need sglang, PyMuPDF, a GPU server) | R15 (`run`), R3, R5, R6, R7, R8, R11, R14 |
| `Unlimited-OCR.pdf` (14 pages) | `pdftotext -layout` then read in full (736 lines); Tables 1–4 read | R1, R2, R4, R10, R12 |
| `assets/Unlimited-OCR.png` | opened (925×283 RGB) and viewed | R2 (figure of R-SWA) |
| `assets/baidu.png` | opened (440×133 RGBA) | no overlap (logo) |
| `assets/long-horizon-ocr.gif` | structure only (1916×954, 280 frames, 50 ms first frame, loop 0); frames not viewed | no overlap (demo animation) |
| `wheel/sglang-0.0.0.dev11416+g92e8bb79e-py3-none-any.whl` | unzipped; all 3,073 entries enumerated; 1,711 `.py` scanned; 18 files naming the model read (§3.4) | R11, R3, R2 |

`infer.py` functions: `get_ngram_processor_str` (R3), `pdf_to_images` (R7, R8), `encode_image`/`build_content` (R14, no overlap), `server_ready`/`start_server`/`stop_server` (R11), `collect_stream_silent` (R14), `infer_one` (R5, R3), `collect_dataset_images` (R6), `build_jobs` (R11), `run` (R15, R14), `parse_args`/`main` (no overlap).

### 3.3 Wheel directories (all 3,073 entries)

| Directory (wheel path) | Files | Types | Method | Classification |
|---|---:|---|---|---|
| `sglang-0.0.0.dev11416+g92e8bb79e.dist-info/METADATA` | 1 | (none) 1 | enumerated | packaging metadata; first 40 lines read (version, licence classifier, dependency pins) |
| `sglang-0.0.0.dev11416+g92e8bb79e.dist-info/RECORD` | 1 | (none) 1 | enumerated | packaging metadata; enumerated, not read |
| `sglang-0.0.0.dev11416+g92e8bb79e.dist-info/WHEEL` | 1 | (none) 1 | enumerated | packaging metadata; enumerated, not read |
| `sglang-0.0.0.dev11416+g92e8bb79e.dist-info/entry_points.txt` | 1 | .txt 1 | enumerated | packaging metadata; enumerated, not read |
| `sglang-0.0.0.dev11416+g92e8bb79e.dist-info/top_level.txt` | 1 | .txt 1 | enumerated | packaging metadata; enumerated, not read |
| `sglang/README.md` | 1 | .md 1 | enumerated | SGLang package; not content-scanned (no `.py`) |
| `sglang/__init__.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/_mps_stub.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/_triton_stub.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/_version.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/auto_benchmark.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/auto_benchmark_lib.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/bench_offline_throughput.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/bench_one_batch.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/bench_one_batch_server.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/bench_serving.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/benchmark` | 3 | .py 3 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/benchmark/datasets` | 12 | .py 12 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/check_env.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/cli` | 6 | .py 6 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/compile_deep_gemm.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/eval` | 2 | .py 2 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/global_config.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/jit_kernel` | 37 | (none) 1, .py 36 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/jit_kernel/__pycache__` | 22 | .pyc 22 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/jit_kernel/benchmark` | 27 | .json 1, .py 26 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/jit_kernel/csrc` | 66 | .cpp 5, .cu 2, .cuh 43, .h 15, .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/jit_kernel/diffusion` | 12 | .py 12 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/jit_kernel/include` | 17 | .cuh 12, .h 4, .hpp 1 | enumerated | SGLang package; not content-scanned (no `.py`) |
| `sglang/jit_kernel/tests` | 43 | .py 43 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/jit_kernel/triton` | 2 | .py 1, .pyc 1 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/kernel_api_logging.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/lang` | 6 | .py 6 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/lang/backend` | 6 | .py 6 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/launch_server.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/multimodal_gen` | 5 | .md 1, .py 4 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/multimodal_gen/.claude` | 11 | .md 8, .py 2, .sh 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/multimodal_gen/apps` | 27 | .json 5, .md 3, .py 19 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/multimodal_gen/benchmarks` | 4 | .py 4 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/multimodal_gen/configs` | 80 | .json 2, .py 78 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/multimodal_gen/csrc` | 12 | .cpp 2, .cu 1, .h 1, .md 1, .py 7 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/multimodal_gen/model_overlays` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/multimodal_gen/runtime` | 242 | .py 242 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/multimodal_gen/test` | 48 | .json 5, .py 43 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/multimodal_gen/third_party` | 2 | .py 2 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/multimodal_gen/tools` | 2 | .py 2 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/profiler.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt` | 4 | .py 4 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/__pycache__` | 3 | .pyc 3 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/batch_invariant_ops` | 4 | .py 2, .pyc 2 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/batch_overlap` | 8 | .py 4, .pyc 4 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/checkpoint_engine` | 3 | .py 3 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/compilation` | 16 | .py 13, .pyc 3 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/configs` | 90 | .py 45, .pyc 45 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package (configs); `unlimited_ocr.py` read in full; `model_config.py`, `deepseek_ocr.py` hunks read |
| `sglang/srt/connector` | 18 | .py 9, .pyc 9 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/constrained` | 14 | .py 9, .pyc 5 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/debug_utils` | 93 | .py 89, .pyc 4 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/disaggregation` | 39 | .py 28, .pyc 11 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/distributed` | 41 | .py 22, .pyc 19 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/dllm` | 14 | .py 7, .pyc 7 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/elastic_ep` | 6 | .py 3, .pyc 3 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/entrypoints` | 77 | .md 1, .py 40, .pyc 36 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; `images_config` hunks in `protocol.py`, `serving_chat.py`, `serving_completions.py` read |
| `sglang/srt/eplb` | 22 | .py 12, .pyc 10 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/function_call` | 52 | .py 26, .pyc 26 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/grpc` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/hardware_backend` | 23 | .py 19, .pyc 4 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/layers` | 885 | .json 447, .md 4, .py 251, .pyc 183 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; `attention/flashattention_backend.py` model-specific hunks read; `.json` files are kernel tuning tables |
| `sglang/srt/lora` | 41 | .py 29, .pyc 12 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/managers` | 61 | .py 31, .pyc 30 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; model-specific hunks in `scheduler.py`, `schedule_batch.py`, `io_struct.py` read |
| `sglang/srt/mem_cache` | 89 | (none) 1, .cpp 4, .h 4, .md 8, .py 54, .pyc 16, .sample 1, .yaml 1 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; `pure_swa_radix_cache.py`, `chunk_cache.py` hunks read |
| `sglang/srt/model_executor` | 19 | .py 10, .pyc 9 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; `model_runner.py` hunks read |
| `sglang/srt/model_loader` | 12 | .py 6, .pyc 6 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/models` | 374 | .py 187, .pyc 187 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package (model zoo); `unlimited_ocr.py` read in full; others no source-specific symbol |
| `sglang/srt/multimodal` | 95 | .md 1, .py 47, .pyc 47 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; `processors/unlimited_ocr.py` read in full |
| `sglang/srt/multiplex` | 4 | .py 2, .pyc 2 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/observability` | 18 | .py 10, .pyc 8 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/parser` | 10 | .py 5, .pyc 5 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; `conversation.py` hunks read |
| `sglang/srt/ray` | 4 | .py 4 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/sampling` | 18 | .py 9, .pyc 9 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; `custom_logit_processor.py` read in full |
| `sglang/srt/speculative` | 34 | (none) 1, .py 27, .pyc 6 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/tokenizer` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/srt/utils` | 68 | .py 36, .pyc 32 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; `hf_transformers_utils.py` hunks read |
| `sglang/srt/weight_sync` | 3 | .py 2, .pyc 1 | enumerated; every `.py` content-scanned; `.pyc` enumerated only | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/test` | 49 | .py 48, .txt 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/test/ascend` | 5 | .py 5 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/test/attention` | 5 | .py 5 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/test/ci` | 5 | .py 5 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/test/external_models` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/test/kits` | 14 | .py 14 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/test/longbench_v2` | 5 | .md 1, .py 4 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/test/server_fixtures` | 4 | .py 4 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/test/speculative` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/utils.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `sglang/version.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |
| `tools/get_version_tag.py` | 1 | .py 1 | enumerated; every `.py` content-scanned | SGLang package; no model-specific symbol in any `.py` (content scan) |

Total entries: 3073; `.py` files content-scanned: 1711.

### 3.4 Wheel files naming the model or its decode-time mechanisms (18 of 1,711 `.py`)

| File | Method | Classification |
|---|---|---|
| `sglang/srt/models/unlimited_ocr.py` (464 lines) | read | R1, R2 |
| `sglang/srt/configs/unlimited_ocr.py` (621 lines) | read | R1, R12 |
| `sglang/srt/multimodal/processors/unlimited_ocr.py` (119 lines) | read | R12 |
| `sglang/srt/sampling/custom_logit_processor.py` (202 lines) | read | R3 |
| `sglang/srt/configs/deepseek_ocr.py` | hunk read (`NGRAM_NO_REPEAT_WINDOW = 90`, whitelist of the `<td>` token ids) | R3 |
| `sglang/srt/configs/model_config.py` | hunks read | no overlap |
| `sglang/srt/mem_cache/pure_swa_radix_cache.py` | scan (14 matches); not read in full | no overlap (serving internals) |
| `sglang/srt/mem_cache/chunk_cache.py` | hunk read | no overlap |
| `sglang/srt/layers/attention/flashattention_backend.py` | scan (7 matches); not read in full | no overlap (serving internals) |
| `sglang/srt/managers/scheduler.py`, `schedule_batch.py`, `io_struct.py` | hunks read | no overlap |
| `sglang/srt/model_executor/model_runner.py` | hunk read | no overlap |
| `sglang/srt/entrypoints/openai/protocol.py`, `serving_chat.py`, `serving_completions.py` | hunks read | no overlap |
| `sglang/srt/parser/conversation.py` | hunks read | no overlap |
| `sglang/srt/utils/hf_transformers_utils.py` | hunks read | no overlap |

Executed diff against upstream at commit `1589603114` for five files: `models/unlimited_ocr.py` 54 differing lines, `configs/unlimited_ocr.py` 50, `multimodal/processors/unlimited_ocr.py` 30, `sampling/custom_logit_processor.py` 9, `mem_cache/pure_swa_radix_cache.py` 134.

### 3.5 Executed runs

| ID | What was run | Inputs | Result |
|---|---|---|---|
| P1 | `eulen.knowledge.ingestion.quality.repetition_ratio` against the paper's Distinct-n | 2,000 seeded random texts (half random vocabulary, half looped units, 1–400 words, mixed Latin/Arabic tokens), n = 8, 20, 35 | 5,686 comparisons, max difference 1.11e-16 |
| P2 | `infer.py` `infer_one` against a loopback HTTP server, `time.sleep` recorded | server answers 400, 401, 502; sglang import stubbed (payload string only) | each status: 5 requests, sleeps [3, 6, 9, 12] s, 30 s total, 0 tokens |
| P3 | list-scheduling simulation, 4 workers, batches of 8 | `eval/ocr/acceptance-v1/report.json` per-case `seconds` (120 values) | FIFO 166.6 s, oracle longest-first 162.8 s (2.30 %); 2,000 random batchings median 2.78 %, 5th–95th 0.83 %–5.03 % |
| P4 | real `Pipeline._recognise` + real `AzureDocumentIntelligenceEngine` pool + real `render_pages`; service call replaced by the measured latency | 120-page image-only PDFs (two contents), `ocr_batch_pages` ∈ {8, 120} on both and {16, 32} on the sparse content, concurrency 4 | R15 table; batch 16: 177.8 s, batch 32: 176.9 s (sparse content) |
| P5 | source units: README `remove_det`, `infer.build_jobs`, `infer.parse_args --help` | tiny temp directory, sample strings | `remove_det` matches single-bracket boxes only; filename collision reproduced; `--help` exit 0 |
| P6 | wheel inventory and content scan | wheel zip | 3,073 entries, 95 directory groups, 1,711 `.py` scanned, 18 matches |
| P7 | `bakeoff.text_fidelity` and `bakeoff.reading_order` on looping output | one Arabic sentence as truth; a loop alone; the truth followed by 400 repeats | `text_fidelity` 0.000 in both cases; `reading_order` 0.250 and 1.000 |

### 3.6 Eulen units examined

| Unit | Method | Classification |
|---|---|---|
| `eulen/knowledge/ingestion/ocr.py` | read | R4, R7, R9, R15 |
| `eulen/knowledge/ingestion/quality.py` | read; executed (P1) | R4 |
| `eulen/knowledge/ingestion/candidates.py` | read | R3, R9, R14 |
| `eulen/knowledge/ingestion/azure_ocr.py` | read; pool executed (P4) | R5, R10, R15 |
| `eulen/knowledge/ingestion/pipeline.py` | read; `_recognise` executed (P4) | R15 |
| `eulen/knowledge/ingestion/batch.py` | read | R15 (batch caller) |
| `eulen/knowledge/ingestion/runtime.py` | read | R1 |
| `eulen/knowledge/ingestion/branch.py` | read | already present (born-digital branch, per-page) |
| `eulen/knowledge/ingestion/parsers.py` | read | no overlap |
| `eulen/knowledge/ingestion/checkpoint.py` | read | R10 |
| `eulen/knowledge/ingestion/chunking.py` | read | R4 |
| `eulen/knowledge/ingestion/capture.py` | read | no overlap |
| `eulen/knowledge/ingestion/bakeoff.py` | read | R4, R1 |
| `eulen/knowledge/ingestion/hardening.py` | read | R15 (`:70` page ceiling) |
| `eulen/knowledge/ingestion/registry.py` | read | no overlap |
| `eulen/knowledge/ingestion/metering.py` | read | no overlap |
| `eulen/knowledge/ingestion/structural.py` | read | no overlap |
| `eulen/knowledge/ingestion/upload.py` | read | R15 (interactive caller) |
| `eulen/chat/ingestion.py` | read | no overlap |
| `eulen/knowledge/ingestion/__init__.py`, `eulen/knowledge/pdfium.py`, `tools/ocr_bakeoff.py` | read | no overlap |
| `eulen/knowledge/ingestion/decoders.py`, `sniff.py`, `transcribe.py`, `plain.py`, `grobid.py`, `manifest.py`, `jobs.py` | read-head | no overlap |
| `eulen/chat/attachment_router.py`, `attachments.py`, `attachment_context.py`, `eulen/knowledge/geometry.py`, `eulen/knowledge/ingest.py`, `tools/ocr_corpus.py`, `tools/ocr_capture_quality.py`, `tools/layout_ab.py` | read-head | no overlap |
| `eval/ocr/README.md` | read | R1, R6 |
| `eval/ocr/acceptance-v1/report.json` | executed (structure, 120 scores, per-case seconds) | R6, R15 input |
| `eval/ocr/capture-quality-v1/report.json` | executed (axes and thresholds) | no overlap |
| `doc/repo-research/GROUP3_PIXELRAG_UNLIMITEDOCR.md` | read | prior evaluation of this source |
| `EULEN_REPO_RESEARCH_SYNTHESIS.md` (lines 50–100, 300–330, 376–392) | read | prior evaluation of this source |
| `EULEN_BACKEND_ARCHITECTURE.md` (tag legend; lines 161–195, 718–728, 828, 2425–2450, 2511, 2703, 2867, §33) | read | decided/open constraints |
| `config/base.py:1436-1446`, `pyproject.toml` (ingest group, `[tool.uv]`) | read | R15 (concurrency setting) |

### 3.7 Not verified

- Unlimited-OCR accuracy on Arabic, handwriting, or Eulen's acceptance set (no GPU; weights unreachable).
- Weights licence and model-card claims (`huggingface.co` unreachable); availability on Baidu Cloud, ModelScope, Hugging Face Spaces, vLLM recipe (unreachable).
- `arxiv.org/abs/2606.23050` (unreachable); the PDF in the repository was read instead.
- The actual `<|det|>` output format of the model (README regex only).
- Azure Document Intelligence latency while 4 pages are in flight (the injected latencies were measured one call at a time in the bake-off); recognition quality at 300 versus 200 DPI.
- Real scanned-page PNG sizes and render times for Jordanian scans (two synthetic contents bracket them).
- `.pyc` files in the wheel (767), `assets/long-horizon-ocr.gif` frames, wheel `pure_swa_radix_cache.py` and `flashattention_backend.py` bodies beyond the matching hunks.
- Issues read: #3, #25, #55, #58, #82, #84, #89, #90, #95, #100 individually; #102–#105 by index title only; counts: 57 open issues listed on the index at fetch time.
