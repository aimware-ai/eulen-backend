# CocoIndex evaluation against Eulen

| Item | Value |
|---|---|
| Source 1 | https://github.com/cocoindex-io/cocoindex — commit `439b785b782a1aa4e4ecf085f973c7195f5953f1` (`git describe`: `v1.0.25-48-g439b785b`, committed 2026-10-15 19:10:08 -0700); licence Apache-2.0 (`LICENSE`) |
| Source 2 | https://cocoindex.io/ — not reachable from the evaluation environment (ledger §3.2); its documentation source is `docs/` of Source 1 |
| Executed artefact | PyPI `cocoindex==1.0.25`, wheel `cocoindex-1.0.25-cp311-abi3-manylinux_2_28_x86_64.whl` (9,852,654 bytes) |
| Target | `aimware-ai/eulen-backend` `main` at `6e97525fdd88f49730d69082d7fad23a363eec60` (fetched 2026-10-16) |
| Runtime | CPython 3.13.16; dependencies exactly as `uv.lock` (`uv sync --frozen --group dev --group ingest`) |
| Date | 2026-10-16 |
| Result | 2 findings (F1 native rewrite, F2 deep engineering); 24 rejected items (R1–R24). Adoption: F1 adopted 2026-10-19; F2 superseded 2026-10-20 by a native bracket-depth splitter (§1, "Adoption") |
| Decision check | Neither finding conflicts with a `[DECIDED]` item or closes an `[OPEN]` item of `EULEN_BACKEND_ARCHITECTURE.md` §33 (checks recorded per finding) |

## 1. Findings

### F1. Structure-aware chunk boundaries for code and Markdown on the TEXT route

**What is useful.** Chunk boundaries chosen from the source's own structure (syntax tree or block structure), packed to a size target by minimum boundary cost, instead of boundaries chosen by blank lines and greedy packing.

**Where in the source.**
- `rust/ops_text/src/split/recursive.rs` — cost constants `:13-16`; default separator hierarchy `:62-77`; atom collection from a syntax tree or separator hierarchy `:279-328`, `:344-415`; minimum-cost boundary search over atoms `:425-568`; routing between syntax tree, custom language and default separators `:650-690`. URL: https://github.com/cocoindex-io/cocoindex/blob/439b785b782a1aa4e4ecf085f973c7195f5953f1/rust/ops_text/src/split/recursive.rs
- `python/cocoindex/ops/text.py` — `detect_code_language` `:20`, `RecursiveSplitter` `:121`, `split` `:155`, size unit stated as bytes `:170`.
- `docs/src/content/docs/ops/text.mdx` — language table (39 syntax-aware languages in the table; 110 further languages use separator-only splitting).

**Why.** Current behaviour, traced:
- `eulen/knowledge/ingestion/plain.py:98,101-104,125-129` — the TEXT route (27 source extensions at `registry.py:496-529`, plus `.txt`, `.md`, `.markdown`) forms blocks by splitting on blank lines only.
- `eulen/knowledge/ingestion/chunking.py:200-230` — blocks are packed greedily to 1,400 characters; `:155-197` — a block above the target is cut at a sentence pattern (`:103`) or at the length limit (`:181`).
- A function, class or fenced code block that contains a blank line is therefore several blocks that `_pack` can place in different chunks.
- Consumers of chunk text: citation verification requires a quoted span to be a literal substring of one chunk (`eulen/knowledge/citations.py:223`, module docstring `:29-41`); personal material is retrieved by chunk (`eulen/knowledge/ranking.py:196-198`); an attachment is inlined whole only inside the byte budget and is otherwise reduced to a placeholder (`eulen/chat/attachment_context.py:222-233`, `:261-264`); Library items are `corpus_documents` retrieved by chunk (`EULEN_BACKEND_ARCHITECTURE.md` §16.1).

**Proof (executed 2026-10-16; metric = share of definitions or blocks of at most 1,400 characters that sit whole inside one chunk, whitespace-insensitive match).**

| Corpus (units) | Eulen current | CocoIndex 1.0.25 `RecursiveSplitter` | CocoIndex chunks passed as blocks through Eulen `chunking.chunk` | Native throwaway prototype through Eulen `chunking.chunk` |
|---|---|---|---|---|
| Python, 28 files, 695 definitions (ground truth: stdlib `ast`) | 653 (94.0 %), 332 chunks | 686 (98.7 %), 347 chunks | 687 (98.8 %), 342 chunks | 692 (99.6 %), 317 chunks |
| Markdown, 113 files, 708 fenced blocks (ground truth: fence regex) | 641 (90.5 %), 1,512 chunks | 683 (96.5 %), 1,643 chunks | 676 (95.5 %), 1,640 chunks | 708 (100.0 %), 1,546 chunks |

| Language (files; units; ground truth tree-sitter 0.26.0 node types) | Eulen current | CocoIndex 1.0.25 |
|---|---|---|
| Go (25; 424; function/method/type declarations) | 402 (94.8 %) | 424 (100.0 %) |
| JavaScript (25; 234; function/class/method) | 194 (82.9 %) | 234 (100.0 %) |
| C (22; 337; function definition/struct/enum) | 315 (93.5 %) | 334 (99.1 %) |
| Rust (25; 592; fn/impl/struct/enum/trait) | 572 (96.6 %) | 589 (99.5 %) |

Corpus definitions (size bands are `find -size` predicates in 1 KiB units, rounded up): Python = files directly under the CPython 3.13.16 stdlib directory, 3–30 KiB, sorted by path, every third (28). Markdown = tracked `.md` files above 3,000 bytes in Source 1 (113). Go = `/usr/local/go/src` non-test `.go`, 4–40 KB, sorted, every 70th (25). JavaScript = `/opt/node22/lib/node_modules` `.js`, 4–40 KB, sorted, every 13th (25). C = host `*.c`, 4–40 KB, sorted, every 7th (22). Rust = Source 1 `rust/**/*.rs`, 4–40 KB, every 5th (25). CocoIndex arm: `chunk_size=1400`, `chunk_overlap=150`, `language` set per corpus; the pass-through arm uses `chunk_overlap=0` and feeds each chunk to Eulen's `ParsedBlock`. Ground truth for Go/JavaScript/C/Rust uses the same upstream tree-sitter grammars as CocoIndex; Python uses stdlib `ast` and Markdown uses a regex, both independent of CocoIndex.

Further executed facts: parsing untrusted source text executes nothing (a Python file containing `os.system` and `open(...,'w')` calls was passed to `ast.parse` and to `RecursiveSplitter`; no marker file was created), which is the property `plain.py:110-116` and the `READ_AS_TEXT_NEVER_EXECUTED` mitigation (`registry.py:160`) state.

**How (mechanism of the measured native prototype, kept outside the repository).**
1. Atoms: Python — line spans of `ast` function/class nodes (a class or function above the target contributes its header and then its child nodes); Markdown — line spans of top-level `markdown-it-py` block tokens (`token.map`).
2. Each atom is an exact source slice; an atom above the target is cut at line boundaries.
3. Atoms are handed to the existing `chunking.chunk` as `ParsedBlock`s, so overlap at block granularity, minimum-fragment folding, quality flags and the `Chunk` contract are unchanged.

Measured cost of the native route: Python `ast` on 25 MiB of realistic source 40.7 s and 6,722 MiB peak RSS; on a 2.9 MiB list literal 2.0 s and 1,050 MiB; `markdown-it-py` on 25 MiB of paragraphs 20.7 s and 1,558 MiB; none of ten adversarial inputs (nested parentheses, indentation, block quotes, nested lists, emphasis runs, fence runs) aborted the process or raised. Eulen's current path on the seven large inputs listed under F2: 0.01–18.0 s, at most 290 MiB.

**References.** Source 1 files above; `tests/eulen/knowledge/ingestion/test_chunking.py` and `test_plain.py` pass (42) on the unchanged tree; `markdown-it-py>=4.0` is already a runtime dependency (`pyproject.toml`).

**Exact target points in the project.** `eulen/knowledge/ingestion/plain.py:101-104` (`_paragraph_blocks`) and `:125-129` (`TextParser.parse`); `eulen/knowledge/ingestion/pipeline.py:381-395` (non-paged route; `parser.parse(data, language=language)` at `:382`) and `:616` (`chunking.chunk`); `eulen/knowledge/ingestion/chunking.py:155-197`, `:200-230`; the parser protocol carries no file name (`eulen/knowledge/ingestion/parsers.py:259`); the file name exists at `eulen/chat/ingestion.py:85` and `eulen/knowledge/ingestion/upload.py:448`; the extension list is `eulen/knowledge/ingestion/registry.py:496-529`; the overlap contract the reader depends on is `eulen/chat/attachment_context.py:88-104`.

**Decision check.** `EULEN_BACKEND_ARCHITECTURE.md` §10.4 leaves chunking parameters and structural boundaries to the §10.13 harness; §33 holds no chunking item; §7.6 (`[DECIDED]`, code read as text, never executed, interpreted or written to a path) is met by the execution check above; paged/OCR routes are untouched.

**Adoption type.** Native rewrite (standard-library `ast`, existing `markdown-it-py`).

### F2. The same capability for 25 further extensions through the `cocoindex` package (tree-sitter, `RecursiveSplitter`)

**What is useful.** `cocoindex.ops.text.RecursiveSplitter(...).split(text, chunk_size, chunk_overlap, language=...)` applies syntax-aware boundaries to every language in the CocoIndex table (39); `detect_code_language(filename=...)` resolves 26 of Eulen's 27 code extensions (`.m` returns `None`; `.h` resolves to C++).

**Where in the source.** As F1, plus `rust/code_ast/src/prog_langs.rs` (language registry), `rust/code_ast/src/hazards.rs:14` (`MAX_TREE_DEPTH = 500`), `rust/code_ast/src/source.rs` (lazy parse; no timeout), `rust/core/src/telemetry/mod.rs:18,20,48`, `docs/src/content/docs/about/telemetry.mdx`.

**Why.** F1 measurements for Go, JavaScript, C and Rust (Eulen current → CocoIndex: 94.8 → 100.0, 82.9 → 100.0, 93.5 → 99.1, 96.6 → 99.5 %) and Python/Markdown (94.0 → 98.7, 90.5 → 96.5 %). Gain was not measured for Java, C#, Ruby, PHP, Swift, Kotlin, R, SQL, shell, HTML, CSS, JSON, YAML, TOML or XML.

**Proof of package facts (executed).**
- Licence: package Apache-2.0; the wheel's `THIRD_PARTY_NOTICES.html` lists MIT 70, Apache-2.0 32, ISC 18, BSD-3-Clause 5, Unicode-3.0 2, CDLA-Permissive-2.0 1, zlib 1; no GPL, LGPL, AGPL or MPL entry.
- Resolution: adding `cocoindex==1.0.25` to a copy of `pyproject.toml` and `uv.lock` resolves in 12.6 s and changes no existing pin; it adds `cocoindex` 1.0.25, `msgspec` 0.22.0, `watchdog` 6.0.0; `numpy` 2.3.5 and `psutil` 7.2.2 (already locked, outside the base runtime closure) enter it. `requires-python >=3.11`; the wheel is `abi3`.
- Runs under the locked versions (`numpy 2.3.5`, `rich 14.3.4`, `click 8.4.2`, `python-dotenv 1.2.3`): 98 chunks for `argparse.py`, identical to the unlocked environment.
- Cost: import 123 ms and +34 MiB RSS; 101 KiB of Python in 15.5 ms (Eulen current 4.5 ms); GIL released during `split` (1,037 of ~1,050 expected ticks of a concurrent thread); 8 threads × 20 splits on one shared splitter gave identical output; edge inputs (empty, whitespace, CRLF, one 50 KB line, mixed Arabic/Latin/emoji, unknown language, syntax error) returned without error, every chunk an exact source slice and at most 1,400 bytes.
- CocoIndex's own tests `python/tests/ops/test_text.py` and `test_code.py` against the wheel: 57 passed, 1 failed (`test_nix_structural_matching`, a Nix feature newer than 1.0.25).
- Size unit is UTF-8 bytes (`ops/text.py:170`, `recursive.rs:48`): on 108 Arabic abstracts joined, `chunk_size=1400` yields a median 574.5 characters (max 794) against Eulen's median 1,089.5 (max 1,416); English medians are 934.0 against 932.

**Proof of hazards (executed, `language` set, `COCOINDEX_DISABLE_USAGE_TRACKING=1`, inputs within the 25 MiB per-file cap `registry.py:65`).**

| ID | Input | Result |
|---|---|---|
| H1 | Markdown block quote of 300 `>` characters (303 bytes) | process aborted, exit 134 (SIGABRT), `tree-sitter-0.25.10/src/parser.c:415: ts_parser__external_scanner_serialize: Assertion 'length <= 1024' failed`; 250 levels completed |
| H1 | Markdown nested list, 300 levels (about 89 KiB) | same abort; 250 levels (62 KiB) completed |
| H1 | YAML, 270 nested levels (about 36 KiB) | same abort; 250 levels completed |
| H2 | Python, 20,000 nested parentheses (39 KiB) | 1.8 s; 200,000 nested (0.4 MiB) 20.0 s |
| H2 | HTML or XML, 20,000 nested tags (137 KiB) | 10.1 s / 9.9 s |
| H2 | JSON, 1,000,000 nested arrays (1.9 MiB) | 102.2 s, 772 MiB |
| H2 | Python list literal, 1,000,000 elements (2.9 MiB) | 55.4 s |
| H3 | 25 MiB realistic Python | 16.2 s, 1,630 MiB |
| H3 | 25 MiB one-line minified JavaScript | 87.2 s, 4,972 MiB |
| H3 | 25 MiB XML with 4.4 million attributes | 41.8 s, 2,621 MiB |
| H3 | 25 MiB flat JSON array; 3.1 MiB of 300,000 nested HTML tags | both exceeded the 120 s limit and were killed |
| H4 | parse limits | no `set_timeout`/progress-callback in `rust/code_ast` or `rust/ops_text`; only a depth limit (`hazards.rs:14`) |
| H5 | telemetry | first use sent an HTTPS POST attempt to `cocoindex.gateway.scarf.sh` (egress proxy log `connect_rejected`, 2026-10-16T02:57:21Z); disabled by `COCOINDEX_DISABLE_USAGE_TRACKING` (`telemetry/mod.rs:20`); the failure is logged at INFO to stdout |

Eulen's current path, run on the seven H2/H3 inputs of the table that are not abort cases (Python 25 MiB, Python 200,000 parentheses, JSON nested arrays, JSON flat, JavaScript one-line, HTML nested tags, XML attributes), completed each in 0.01–18.0 s with at most 290 MiB and no abort.

**How.** `split` is called with a language chosen from the file name; the Rust call aborts the interpreter process on H1 inputs, so process containment is part of the mechanism rather than an option of it.

**Exact target points.** As F1 plus: extraction runs on a thread of the worker process (`eulen/knowledge/ingestion/upload.py:311`, `eulen/knowledge/ingestion/batch.py:363`); the `long_running` pool runs ten jobs in one process (`eulen/worker.py:1082`, `OPERATIONS.md:915`); `eulen/` contains no `subprocess`, `multiprocessing`, `ProcessPoolExecutor` or `setrlimit` use (grep); `Pipeline.extract` signature `eulen/knowledge/ingestion/pipeline.py:328`; dependency list `pyproject.toml` (base `dependencies`), lock `uv.lock`.

**Decision check.** `EULEN_BACKEND_ARCHITECTURE.md` §28 requires a licence check per added dependency — met by the licence facts; no `[DECIDED]` item is touched.

**Adoption type.** Deep engineering. The work entails a process boundary with CPU and memory limits and abort containment between `Pipeline.extract` and the parse step (absent today), a filename-to-language path through the `DocumentParser` protocol and `Pipeline.extract` callers (three modules), a per-document bytes/characters conversion, and a base-runtime dependency with a 60 MB native extension (`site-packages/cocoindex` 60 MB installed). It exceeds an enhancement, optimisation or native rewrite because H1 is a process abort that in-process code cannot catch and because the isolation layer is a new subsystem.

### Adoption (2026-10-19)

| Item | Outcome |
|---|---|
| F1 | **Adopted** natively — `eulen/knowledge/ingestion/source.py`, `EULEN_BACKEND_ARCHITECTURE.md` §32.98. Three departures from the measured prototype, each on a measurement taken during adoption: Python structure comes from `tokenize` rather than `ast` (`ast` peaked at 344 MiB on 4 MiB of source and 375 MiB on a 1 MiB list literal; `tokenize` read 25 MiB in 3.4 s within 100 MiB); Markdown is parsed for its block structure only, with the inline stage disabled (inline parsing was super-linear: 64 KiB of `[` in 1.28 s, 256 KiB in 5.98 s; block-only parsing was linear on every shape tried); and both readers stop at 1 MiB, beyond which a file is read as indentation-preserving blank-line blocks (at 25 MiB a run of fences peaked at 2.1 GB, and a one-line statement took 36 s to tokenize). Re-measured with the shipped code on the §1 corpus definitions: Python 759 of 759 definitions whole (100.0 %) against 716 (94.3 %) on the prose route (30 files from the local CPython 3.13.9 standard library, which differs from 3.13.16's 28); Markdown 647 of 647 fenced blocks (100.0 %) against 586 (90.6 %), in the same 113 files of Source 1 at `439b785` (the fence regex requires a matching closing fence, hence 647 rather than 708). |
| F2 | **Adopt in a follow-up** (founders, 2026-10-19): only behind a sandboxed parse process, tracked in https://github.com/aimware-ai/eulen-backend/issues/11. H1 reproduced independently on Windows with the `cocoindex==1.0.25` `win_amd64` wheel, one subprocess per case: a Markdown block quote of 300 levels (306 bytes), a Markdown nested list of 300 levels and YAML nested 270 levels each terminated the interpreter with `Assertion failed: length <= 1024 … tree-sitter-0.25.10/src/parser.c, line 415`; the same shapes at 250 levels completed. |
| F2, superseded (2026-10-20) | **Not adopted; its capability delivered natively** (founders, 2026-10-20; `EULEN_BACKEND_ARCHITECTURE.md` §32.99; issue #11 closed). A bracket-depth splitter in `source.py` — a linear, possessive regex lexer per family that counts only brackets outside strings and comments — keeps 99.5 % of 4,503 tree-sitter units whole in one chunk across C, C++, C#, Rust, Go, Java, Kotlin, Swift, JavaScript, TypeScript, PHP and CSS, against 99.0 % for `RecursiveSplitter` on the same files (99.5 % on the four languages it was written against and on the eight held out), with no dependency, no native code and no process boundary. tree-sitter's own Python bindings were also run on the H1 inputs and segfault (exit 139), so the hazard is in tree-sitter's external scanners, not in this package's build. |
| R1–R24 | Unchanged; nothing rejected was implemented. |

### Future evaluation backlog — unverified coverage gap (recorded 2026-10-20)

**Classification: an unverified coverage gap — not a proven defect, and not a mandatory implementation task.** The nine `text/x-source` types below were never measured, by this evaluation or by the adoption work. Each is read today as indented source (`EULEN_BACKEND_ARCHITECTURE.md` §32.98: blank-line blocks, exact slices, indentation and line ends kept), and that read is not known to be wrong for any of them. Nobody has measured how often a unit is split across chunks, so there is no evidence that a structure-aware read would gain anything, nor that it would justify its cost. The entries are research questions for a later evaluation, decided on measurement as F1 and §32.99 were. None of them reopens a `[DECIDED]` item or §32.99's choices. Shell is not listed: it was measured, and stays on the indented-source read by decision (§32.99, ruled-out item (e)).

| Type (extensions) | Read today | What an evaluation would have to establish |
|---|---|---|
| Ruby (`.rb`) | indented source | Whether `def`/`class`/`module` … `end` units holding blank lines are split across chunks, and how often. Ruby blocks are delimited by keywords as well as braces, so bracket depth alone is not expected to apply; this is the shell case, which measured worse by bracket depth. |
| R (`.r`) | indented source | Whether functions (`name <- function(…) { … }`) holding blank lines are split. R is brace-delimited with `#` comments, so a bracket family might apply, but no family was measured for it. |
| SQL (`.sql`) | indented source | Whether statements and procedure bodies (`BEGIN … END`, dialect-specific) holding blank lines are split. The natural unit is the `;`-terminated statement; dialect variation (PL/pgSQL, T-SQL) is the open question. |
| HTML (`.html`) | indented source | Whether elements spanning blank lines are split. Units would follow tag nesting, which needs a tag-aware read (void elements, unclosed tags, embedded `<script>`/`<style>`), not bracket depth. |
| XML (`.xml`) | indented source | As HTML, with well-formed nesting. Whether element-depth units improve on blank-line blocks for the files students actually upload is unmeasured. |
| JSON (`.json`) | indented source | Whether top-level members or array elements are split across chunks. JSON is bracket-delimited with only `"…"` strings, so it is the closest to §32.99's method, but no corpus was run. |
| YAML (`.yaml`, `.yml`) | indented source | Whether top-level mappings holding blank lines are split. Units follow indentation, not brackets. tree-sitter's YAML grammar crashes on deep nesting (F2, H1), so it is unfit as an in-process reader or ground truth on untrusted input. |
| TOML (`.toml`) | indented source | Whether `[table]` sections are split. Tables usually hold no blank lines, so the blank-line read may already keep them whole; that is unmeasured. |
| `.m` | indented source | Which language the files are first: Objective-C (brace-delimited) or MATLAB/Octave (`function` … `end`). The extension alone cannot tell, so any routing would need content evidence. |

**Method, if the backlog is taken up:** the §32.99 protocol.
- Score per type against independent ground truth: the share of units of at most 1,400 characters kept whole in one chunk.
- Compare against the indented-source read, on a corpus drawn from public projects, with a held-out split.
- Run adversarial inputs at the 1 MiB structure bound.
- Change a type's read only where the measured gain is material and the reader is linear and native.

## 2. Rejected

| ID | Item and source location | Proof of rejection |
|---|---|---|
| R1 | Memoised / incremental recomputation: `python/cocoindex/_internal/memo_fingerprint.py`, `function.py`, `rust/core/src/state_store/*`, `docs/.../advanced_topics/memoization_keys.mdx`, `benchmarks/state_store/` | Eulen already skips on content digest plus pipeline version (`eulen/knowledge/ingestion/batch.py:314-353`) and keeps billed OCR pages (`checkpoint.py`, architecture §10.3.7 lines 875-879). What remains un-memoised is embedding: `$0.01` per million input tokens (`eulen/accounts/pricing/catalog.toml`, embedding entries) × measured mean tokens per chunk (Eulen chunker over `eval/gold/v1/corpus.jsonl`, `eulen.inference.tokens.count_text`: English 201.2, Arabic 362.7) = `$2.01` / `$3.63` per 1,000,000 chunks per full pass. The engine keeps its state in LMDB (`docs/.../advanced_topics/internal_storage.mdx`), a second store beside Postgres (architecture §32.20, `[ARCHITECTURE]`) |
| R2 | Reuse of derived data across users by content hash (the R1 mechanism applied across tenants; target `eulen/knowledge/ingestion/upload.py`) | Architecture §10.3.7 states the OCR checkpoint is private and "not a cache shared between students" (`EULEN_BACKEND_ARCHITECTURE.md:877`); a privacy trade-off is the founders' decision (`CLAUDE.md` §8.8) |
| R3 | Live / continuous sync: `_internal/live_component.py`, `resources/live_map.py`, localfs watch (`watchdog`), Kafka/Iggy topic sources, `docs/.../programming_guide/live_mode.mdx` | Conflicts with `[DECIDED]` §10.3.5 / §6.1 "Continuous ingestion is not MVP" (`EULEN_BACKEND_ARCHITECTURE.md:840-842`) |
| R4 | Declarative table targets and target-state diffing: every `connectors/*/_target.py`, `connectorkits/statediff.py`, `_internal/target_state.py` | Schema authority is Alembic (`[ARCHITECTURE]` §32.3, architecture lines 164, 209); one Postgres for transactional data and vectors (§32.20). `connectors/postgres/_target.py:178,294,460,544-552` supports `halfvec` and hnsw/ivfflat, which Eulen already uses (`eulen/data/migrations/versions/0013_visual_page_embeddings.py:84,99-100`, `0006_retrieval_grounding_and_citations.py:221-222`) |
| R5 | Source connectors (S3, Azure Blob, OCI, Google Drive, Postgres source, localfs): `connectors/*/_source.py`, `docs/.../connectors/*` | Eulen reads objects with `boto3` on R2 (`eulen/data/objects.py`); neither `EULEN_UX_BLUEPRINT.md`, the architecture nor `eulen/` mentions Google Drive, OneDrive or Dropbox (grep: no match) |
| R6 | `RetryWithSmallerBatch` batch bisection: `_internal/batching.py` | Eulen's embedding is all-or-nothing per document by design (`eulen/knowledge/ingest.py:90-95`, `:104-127`); bisection changes how a failing input is located, not the document outcome; the provider limit measured at 1,024 inputs per request against a batch of 256 (`ingest.py:65-74`) |
| R7 | Entity resolution (faiss + LLM pair resolver): `ops/entity_resolution/*`, `docs/.../ops/entity_resolution.mdx`, `benchmarks/entity_resolution/` | Memory is a `[DECIDED]` bespoke per-fact store (`EULEN_MEMORY_ARCHITECTURE.md:1-60`, "Founder-confirmed, `[DECIDED]`"); reference deduplication is `[DECIDED]` by DOI then normalised title+year (architecture §16.1 line 1476; `eulen/workspace/reference_manager/service.py:53`) |
| R8 | Embedder / transcriber wrappers and local models: `ops/litellm.py`, `ops/sentence_transformers.py`, `_internal/runner.py` (GPU runner) | Inference is `[DECIDED]` DeepInfra-hosted (architecture §3). `ops/litellm.py` never reads the response `usage`; `eulen/inference/client.py:827-831` refuses an embedding without it because it cannot then be charged (§18.9) |
| R9 | ColPali multi-vector visual retrieval: `examples/image_search_colpali`, `examples/multi_format_indexing` | Evaluated before: no ColPali-class model is served by DeepInfra and self-hosting was ruled out by the owner on 2026-09-17 (`eval/launch/pixel_embedding_catalogue_survey.json`, `doc/repo-research/GROUP3_PIXELRAG_UNLIMITEDOCR.md:805-830`); the examples import local `torch`/`colpali_engine` and Qdrant (imports of `multi_format_indexing/main.py`), against §32.20 |
| R10 | Audio / speech examples: `examples/audio_to_text`, `examples/slides_to_speech`, `LiteLLMTranscriber` | Audio summaries are `[DECIDED]` out of scope (founder, 2026-08-21; architecture lines 1572, 3103-3105). `LiteLLMTranscriber.transcribe` is one call per file with no segmentation (`ops/litellm.py:605-655`); Eulen's route is measured to accept 200 MiB in one request (`eval/launch/whisper_limits.json`) |
| R11 | Structural code matching, source views, code-element extraction: `ops/code.py`, `resources/view.py`, `rust/code_match/*`, `rust/code_ast/src/{elements,view}/*` | No Eulen feature queries code structure: code is consumed only by the TEXT route (`registry.py:496-529`) and ranked by lexical + vector arms (`ranking.py`); `resources/view.py:1-4` itself calls the rendering "(future)" |
| R12 | Chunk line/column positions as citation locators: `resources/chunk.py`, `rust/code_ast/src/positions.rs` | Eulen citations address pages (`eulen/knowledge/citations.py` page pattern) and characters inside a chunk (`message_citations.char_start/char_end`, architecture line 237); no measured need for line locators |
| R13 | `RecursiveSplitter` on prose (external rung `eulen/knowledge/external/boundary.py:384-434`, `materialise.py:256`) | Executed on 655 real abstracts above 1,400 characters (385 English, 262 Arabic, `eval/papers/free-stack-raw-v1.jsonl` and `free-stack-translated-raw-v1.jsonl`): sentences of at most 1,400 characters kept whole in one chunk — Eulen English 5,752 / 5,894 (97.6 %), Arabic 2,669 / 2,776 (96.1 %); CocoIndex with bytes-scaled size English 5,622 (95.4 %), Arabic 2,573 (92.7 %); unscaled English 94.6 %, Arabic 88.1 %. Lower on the property §10.12 verifies |
| R14 | `RecursiveSplitter` on tabular text (CSV / XLSX): `eulen/knowledge/ingestion/plain.py:211-315` | Executed on five CSV files (four numpy RNG test files, one CSV built from `eval/gold/v1/corpus.jsonl`): rows of at most 1,400 characters kept whole — Eulen 3,992 / 4,102 (97.3 %), CocoIndex 4,044 (98.6 %); 58 rows still severed. Gain 1.3 points |
| R15 | Bytes-weighted in-flight admission: `rust/utils/src/concur_control.rs`, `rust/core/src/engine/admission.rs`, `docs/.../advanced_topics/concurrency_control.mdx` | Not proven: the capacity simulation does not exercise ingestion (`eval/launch/capacity_sim/REPORT.md:349`); the ingestion pool is bounded by job count (`eulen/worker.py:1082`, `OPERATIONS.md:915`) and ARQ has no weighted slots; no measurement of memory per job against file size exists in the repository |
| R16 | Rate limiter, deadlines, stable IDs: `resources/rate_limit.py`, `_internal/deadline.py`, `resources/id.py` | Eulen's pacing is fleet-wide through Redis (`eulen/knowledge/external/pacing.py:1`, architecture lines 288, 1739 Lua token buckets); CocoIndex's limiter is an in-process `governor` limiter (`rust/utils/src/ratelimit.rs:1`) |
| R17 | Coding-agent skills and hooks: `skills/`, `dev/agent-skills/`, `.claude/`, `.agents/` | Eulen untracks `.claude/` (`.gitignore:6-10`) and enforces ruff and `mypy --strict` in pre-commit and CI (`.pre-commit-config.yaml:45-61`, `.github/workflows/ci.yml:159-160`) |
| R18 | README / product claims: CocoIndex-code MCP server ("70% fewer tokens", "80-90% cache hits"), "30–80× faster" Rust SDK benchmark | Claims only: the product's repository is not among the sources, `https://cocoindex.io/cocoindex-code` is unreachable, and the benchmark compares the Rust SDK with the Python SDK (R21); nothing executed |
| R19 | LLM extraction examples: `examples/paper_metadata`, `manuals_llm_extraction`, `hn_trending_topics`, `patient_intake_extraction_{baml,dspy}`, `multi_codebase_summarization` | Grobid was chosen over "an LLM extraction pass" (`eulen/knowledge/ingestion/grobid.py:6-12`, architecture §32.13); `dspy` is an offline compiler only (§32.35); structured output is `instructor` + `json-repair` (§32.10); no executed comparison exists |
| R20 | Graph targets and knowledge-graph examples: `connectors/{neo4j,falkordb,surrealdb}`, `examples/{conversation_to_knowledge,docs_to_knowledge_graph,meeting_notes_graph_*,product_recommendation}` | The architecture has no graph store (grep: no match for knowledge graph / Neo4j); one Postgres (§32.20); memory is `[DECIDED]` bespoke (R7) |
| R21 | Rust SDK, Rust examples, Rust benchmarks: `rust/sdk/**`, `examples/rust/**`, `benchmarks/file_summarization/` | The target is Python 3.13 (architecture §3 runtime row) |
| R22 | Framework machinery: `App`, `Environment`, contexts, CLI, progress, inspect, stats, settings, LMDB state | Eulen's job and schedule machinery is decided: ARQ (§32.7) and a Postgres-backed schedule table (§32.8); no capability of this layer maps to an Eulen gap |
| R23 | Other examples: `image_search`, `face_recognition`, `sec_edgar_analytics`, `entire_session_search`, `csv_to_kafka`, `kafka_to_lancedb`, `postgres_source`, text-embedding variants | No Eulen surface; hybrid reciprocal-rank fusion already exists (`eulen/knowledge/external/fusion.py`); vector stores other than Postgres conflict with §32.20 |
| R24 | `SeparatorSplitter`, `CustomLanguageConfig`: `ops/text.py:20-120`, `rust/ops_text/src/split/by_separators.rs` | No measured benefit; the documented call `SeparatorSplitter().split(text, chunk_size, chunk_overlap, separators)` (`docs/.../ops/text.mdx`) does not match the released API (separators in the constructor, `split(text)` only: `ops/text.py:51-75`) |


## 3. Coverage ledger

### 3.1 Method codes and provenance

| Code | Meaning |
|---|---|
| RF | read in full (all lines) |
| RP a-b | read lines a–b only |
| INV | enumerated with `git ls-files`; header extracted by script and reviewed (Python: module docstring and public symbol names via `ast`; Rust: first `//!` line and line count; Markdown: front-matter title/description; examples: README title; some `main.py` import lists) — body not read |
| GREP | keyword search with the matching lines inspected |
| LS | enumerated by path only |
| EXEC | executed |
| F# / R# | classification: finding / rejected item of §1 / §2; `N/A` = no capability maps to the project, reason given |

Provenance: Source 1 cloned from https://github.com/cocoindex-io/cocoindex (1,213 tracked files, 309 `.py`, 270 `.rs`, 160 `.md`, 64 `.mdx`). Executed library = PyPI `cocoindex==1.0.25` (the repository HEAD is 48 commits after tag `v1.0.25`; HEAD was not built). Project worktree `.claude/worktrees/cocoindex-evaluation` on branch `claude/cocoindex-evaluation` created from `origin/main` after `git fetch`.

### 3.2 Source 2 — https://cocoindex.io/

| Unit | Classification | Method | Result |
|---|---|---|---|
| `https://cocoindex.io/` (and `/docs`, `/cocoindex-code`, `/react-cocoindex`, `/blobs/*` linked from `README.md`) | UNVERIFIED | EXEC `curl` and `WebFetch` | `curl`: `CONNECT tunnel failed, response 403`; `WebFetch`: `getaddrinfo ENOTFOUND`; egress proxy status records `connect_rejected` for `cocoindex.io:443` at 2026-10-16T02:44:25Z. No live content was read. The site's documentation source is `docs/` of Source 1 (ledger S8) |
| `https://cocoindex.gateway.scarf.sh` (telemetry endpoint) | F2 hazard H5 | EXEC (observed attempt) | `connect_rejected` at 2026-10-16T02:57:21Z |
| https://pypi.org/pypi/cocoindex/json | version, wheel list, `requires-python` | EXEC `curl` | HTTP 200; version 1.0.25; `requires-python >=3.11`; wheels `cp311-abi3` for manylinux x86_64/aarch64, macOS x86_64/arm64, win_amd64, plus `cp314t` |

### 3.3 Executed runs

| ID | Run | Outcome (summary; numbers in §1/§2) |
|---|---|---|
| E1 | Python definition integrity, 4 arms, 28 files | F1 table |
| E2 | Markdown fenced-block integrity, 4 arms, 113 files | F1 table |
| E3 | Go / JavaScript / C / Rust unit integrity, 2 arms | F1 table |
| E4 | CSV row integrity, 2 arms, 5 files | R14 |
| E5 | Prose sentence integrity, 3 arms, 655 abstracts | R13 |
| E6 | Arabic vs English chunk length under a bytes size unit | F2 |
| E7 | Adversarial and size-limit inputs through `RecursiveSplitter` (24 language/shape pairs, 8 large cases, 9 further Markdown/Python shapes, threshold sweeps for Markdown block quote, Markdown nested list and YAML; one subprocess per case, exit codes recorded) | F2 H1–H3 |
| E8 | The same large inputs through Eulen's current TEXT path | F1, F2 (0.01–18.0 s, ≤ 290 MiB) |
| E9 | Native throwaway prototype (`ast`, `markdown-it-py`): integrity, ten adversarial inputs | F1 |
| E10 | Edge inputs, determinism, 8-thread run, GIL probe, import time / RSS / throughput | F2 |
| E11 | `uv add` of `cocoindex==1.0.25` into a copy of `pyproject.toml` + `uv.lock`; `uv sync --frozen` and run under the locked versions | F2 |
| E12 | Wheel licence inventory (`THIRD_PARTY_NOTICES.html`) | F2 |
| E13 | CocoIndex `python/tests/ops/test_text.py` + `test_code.py` against the wheel | 57 passed, 1 failed (Nix, newer than 1.0.25) |
| E14 | `detect_code_language` over 33 extensions | 26 of Eulen's 27 code extensions resolved (`.m` → `None`) |
| E15 | Execution check: `ast.parse` and `RecursiveSplitter` on source containing `os.system`/`open(..., 'w')` | no side effect |
| E16 | Embedding-cost arithmetic: tokens per chunk with `eulen.inference.tokens.count_text` over 155 English and 126 Arabic chunks | R1 |
| E17 | Project tests on the unchanged tree: `tests/eulen/knowledge/ingestion` (562 passed, 14 failed, 52 skipped, after `test_decoders.py::test_a_real_file_of_every_offered_type_is_read` (20 parameter cases) was deselected because its PDF case failed with the same proxy error), `tests/eulen/chat/test_attachments.py`, `test_turn_attachments.py`, `tests/eulen/knowledge/external/test_boundary.py`, `tests/eulen/knowledge/test_citations.py` (223 passed, 42 skipped) | the 15 failures: 14 are Docling model downloads refused by the egress proxy (`huggingface.co:443`, `ProxyError 403`), 1 (`test_runtime.py::test_images_are_offered_when_an_engine_serves_them`) needs `onnxruntime` from the `bakeoff` group, which this environment did not install; CI installs `--all-groups` (`.github/workflows/ci.yml:133`) |

### 3.4 Source 1 ledger


#### S1. Python package `python/cocoindex` (100 files)

| Unit | Classification | Method |
| --- | --- | --- |
| `python/cocoindex/__init__.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/__init__.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/api.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/app.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/batching.py` | R6 | RF |
| `python/cocoindex/_internal/component_ctx.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/context_keys.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/core.pyi` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/datatype.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/deadline.py` | R16 | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/environment.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/function.py` | R1 | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/inspect_api.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/live_component.py` | R3 | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/logic_propagated_to_callers.py` | R1 | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/memo_fingerprint.py` | R1 | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/pending_marker.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/runner.py` | R16 | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/rwlock.py` | R16 | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/serde.py` | R1 | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/setting.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/stable_path.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/target_state.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/target_state_codec.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/typing.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_internal/update_stats.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_version.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/_version_check.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/cli.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/connectorkits/__init__.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectorkits/async_adapters.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectorkits/fingerprint.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectorkits/statediff.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectorkits/target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/amazon_s3/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/amazon_s3/_source.py` | R5 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/azure_blob/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/azure_blob/_source.py` | R5 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/bigquery/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/bigquery/_target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/doris/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/doris/_target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/falkordb/__init__.py` | R20, R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/falkordb/_cypher.py` | R20, R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/falkordb/_target.py` | R20, R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/google_drive/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/google_drive/_source.py` | R5 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/iggy/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/iggy/_source.py` | R5 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/iggy/_target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/kafka/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/kafka/_source.py` | R5 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/kafka/_target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/lancedb/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/lancedb/_target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/localfs/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/localfs/_common.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/localfs/_source.py` | R5 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/localfs/_target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/neo4j/__init__.py` | R20, R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/neo4j/_cypher.py` | R20, R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/neo4j/_target.py` | R20, R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/oci_object_storage/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/oci_object_storage/_source.py` | R5 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/postgres/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/postgres/_source.py` | R5 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/postgres/_target.py` | R4 | INV; GREP halfvec/hnsw/ivfflat |
| `python/cocoindex/connectors/qdrant/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/qdrant/_target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/snowflake/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/snowflake/_target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/sqlite/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/sqlite/_target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/surrealdb/__init__.py` | R20, R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/surrealdb/_target.py` | R20, R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/turbopuffer/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/turbopuffer/_target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/valkey/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/valkey/_target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/connectors/zvec/__init__.py` | R4/R5 | LS |
| `python/cocoindex/connectors/zvec/_target.py` | R4 | INV (ast symbols + docstring) |
| `python/cocoindex/engine_object.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/inspect.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/ops/__init__.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/ops/code.py` | R11 | RF |
| `python/cocoindex/ops/entity_resolution/__init__.py` | R7 | RP lines 1-200 + INV |
| `python/cocoindex/ops/entity_resolution/llm_resolver.py` | R8/R7 | INV (ast symbols + docstring) |
| `python/cocoindex/ops/litellm.py` | R8, R10 | INV; GREP transcribe/split/size/duration |
| `python/cocoindex/ops/sentence_transformers.py` | R8/R7 | INV (ast symbols + docstring) |
| `python/cocoindex/ops/text.py` | F1, F2, R24 | RF; EXEC (PyPI 1.0.25 wheel) |
| `python/cocoindex/py.typed` | R22 (framework plumbing) | INV (ast symbols + docstring) |
| `python/cocoindex/resources/chunk.py` | F2 (Chunk/TextPosition); R12 | RF |
| `python/cocoindex/resources/embedder.py` | R8/R4/R5 | INV (ast symbols + docstring) |
| `python/cocoindex/resources/file.py` | R8/R4/R5 | INV (ast symbols + docstring) |
| `python/cocoindex/resources/id.py` | R16 | INV (ast symbols + docstring) |
| `python/cocoindex/resources/live_map.py` | R3 | INV (ast symbols + docstring) |
| `python/cocoindex/resources/rate_limit.py` | R16 | RF |
| `python/cocoindex/resources/schema.py` | R8/R4/R5 | INV (ast symbols + docstring) |
| `python/cocoindex/resources/view.py` | R11 | RF |
| `python/cocoindex/user_app_loader.py` | R22 (framework plumbing) | INV (ast symbols + docstring) |

#### S2. Rust crates (engine, text ops, AST, matcher, bindings, utils, SDK) — source files (175 files)

| Unit | Classification | Method |
| --- | --- | --- |
| `rust/code_ast/Cargo.toml` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/config.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/hooks.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/lang/cfamily.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/lang/csharp.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/lang/go.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/lang/java.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/lang/javascript.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/lang/kotlin.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/lang/mod.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/lang/python.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/lang/rust.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/lang/swift.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/lang/typescript.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/mod.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/elements/types.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/hazards.rs` | F2 | RF |
| `rust/code_ast/src/lib.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/positions.rs` | R12 | INV (`//!` + size) |
| `rust/code_ast/src/prog_langs.rs` | F2 (language registry behind detect_code_language) | INV (`//!` + size); EXEC detect_code_language over 33 extensions |
| `rust/code_ast/src/source.rs` | F2 | RP lines 1-80; GREP timeout |
| `rust/code_ast/src/view/frames.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/view/lang.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/view/mod.rs` | R11 | INV (`//!` + size) |
| `rust/code_ast/src/view/render.rs` | R11 | INV (`//!` + size) |
| `rust/code_match/Cargo.toml` | R11 | INV (`//!` + size) |
| `rust/code_match/README.md` | R11 | RP lines 1-120 |
| `rust/code_match/src/config.rs` | R11 | INV (`//!` + size) |
| `rust/code_match/src/lexer.rs` | R11 | INV (`//!` + size) |
| `rust/code_match/src/lib.rs` | R11 | INV (`//!` + size) |
| `rust/code_match/src/matcher.rs` | R11 | INV (`//!` + size) |
| `rust/code_match/src/prefilter.rs` | R11 | INV (`//!` + size) |
| `rust/core/Cargo.toml` | R22 | INV (`//!` + size) |
| `rust/core/src/engine/admission.rs` | R15 | RP lines 1-80 |
| `rust/core/src/engine/app.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/component.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/context.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/deadline.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/environment.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/execution.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/function.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/id_sequencer.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/live_component.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/logic_registry.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/mod.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/profile.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/progress_display.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/runtime.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/stats.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/engine/target_state.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/inspect/db_inspect.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/inspect/mod.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/lib.rs` | R22 | INV (`//!` + size) |
| `rust/core/src/prelude.rs` | R22 | INV (`//!` + size) |
| `rust/core/src/state/db_schema.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/state/mod.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/state/stable_path.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/state/stable_path_set.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/state/target_state_path.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/state_store/app_store.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/state_store/mod.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/state_store/storage.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/state_store/submit_session.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/state_store/test_support.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/state_store/txn.rs` | R1/R22 | INV (`//!` + size) |
| `rust/core/src/telemetry/mod.rs` | F2 (hazard H5) | RF |
| `rust/ops_text/Cargo.toml` | F2 (text ops crate) | INV (`//!` + size) |
| `rust/ops_text/src/lib.rs` | F2 (text ops crate) | INV (`//!` + size) |
| `rust/ops_text/src/pattern_matcher.rs` | R11 | INV (size) |
| `rust/ops_text/src/split/by_separators.rs` | R24 | INV (`//!` + size) |
| `rust/ops_text/src/split/mod.rs` | F2 (text ops crate) | INV (`//!` + size) |
| `rust/ops_text/src/split/recursive.rs` | F1, F2 | RF |
| `rust/py/Cargo.toml` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/app.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/batching.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/code.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/component.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/context.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/deadline.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/environment.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/fingerprint.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/function.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/gpu_pool.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/inspect.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/lib.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/live_component.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/logic_registry.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/memo_fingerprint.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/ops.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/prelude.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/profile.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/ratelimit.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/runtime.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/rwlock.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/stable_path.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/target_state.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/target_state_codec.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py/src/value.rs` | F2 (PyO3 bindings of the splitter: ops.rs, code.rs)/R22 | INV (`//!` + size) |
| `rust/py_utils/Cargo.toml` | R22 | INV (names + size) |
| `rust/py_utils/src/convert.rs` | R22 | INV (names + size) |
| `rust/py_utils/src/error.rs` | R22 | INV (names + size) |
| `rust/py_utils/src/future.rs` | R22 | INV (names + size) |
| `rust/py_utils/src/lib.rs` | R22 | INV (names + size) |
| `rust/py_utils/src/prelude.rs` | R22 | INV (names + size) |
| `rust/sdk/SHOWCASE.md` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/Cargo.toml` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/app.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/batched.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/amazon_s3.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/doris.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/falkordb.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/gdrive.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/iggy.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/kafka.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/lancedb.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/mod.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/neo4j.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/oci_object_storage.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/postgres.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/qdrant.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/sqlite.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/surrealdb.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/turbopuffer.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/connectors/valkey.rs` | R21, R4/R5 | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/ctx.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/cypher_graph.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/entity_resolution.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/error.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/finite.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/lib.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/live_component.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/logic.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/memo.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/mount.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/ops/api.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/ops/code.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/ops/image.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/ops/mod.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/ops/sentence_transformers.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/ops/text.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/prelude.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/profile.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/resources/chunk.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/resources/embedder.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/resources/file.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/resources/fs.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/resources/id.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/resources/live_map.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/resources/mod.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/resources/rate_limit.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/resources/schema.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/row_schema.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/sql_ident.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/statediff.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/stats.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/target_state.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/typemap.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex/src/user_state.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex_macros/Cargo.toml` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/sdk/cocoindex_macros/src/lib.rs` | R21 (Rust SDK; this project is Python) | INV (`//!` + size) |
| `rust/utils/Cargo.toml` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/batching.rs` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/concur_control.rs` | R15 | RP lines 1-60 |
| `rust/utils/src/db.rs` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/deser.rs` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/error.rs` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/fingerprint.rs` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/gpu_pool.rs` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/http.rs` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/immutable.rs` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/lib.rs` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/prelude.rs` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/ratelimit.rs` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/retryable.rs` | R6/R15/R16/R22 | INV (names + size) |
| `rust/utils/src/slow_warn.rs` | R6/R15/R16/R22 | INV (names + size) |

#### S3. Library tests `python/tests` (153 files)

| Unit | Classification | Method |
| --- | --- | --- |
| `python/tests/connectors/` — 29 files, 588 test functions | N/A: library tests | files listed and test functions counted by regex; not executed |
| `python/tests/core/` — 76 files, 574 test functions | N/A: library tests | files listed and test functions counted by regex; not executed |
| `python/tests/ops/` — 12 files, 148 test functions | F2 evidence; R11; R7; R8 | EXEC for `ops/test_text.py` and `ops/test_code.py` only (57 passed, 1 failed); other files counted by `def test_` regex |
| `python/tests/cli/` — 16 files, 56 test functions | N/A: library tests | files listed and test functions counted by regex; not executed |
| `python/tests/internal/` — 4 files, 49 test functions | N/A: library tests | files listed and test functions counted by regex; not executed |
| `python/tests/resources/` — 4 files, 39 test functions | N/A: library tests | files listed and test functions counted by regex; not executed |
| `python/tests/connectorkits/` — 2 files, 1 test functions | N/A: library tests | files listed and test functions counted by regex; not executed |
| `python/tests/common/` — 7 files, 0 test functions | N/A: library tests | files listed and test functions counted by regex; not executed |
| `python/tests/` — 2 files, 0 test functions | N/A: library tests | files listed and test functions counted by regex; not executed |

#### S4. Rust tests, benches and crate examples (42 files)

| Unit | Classification | Method |
| --- | --- | --- |
| `rust/code_match/**/{tests,benches,examples}` — 4 files | R11/R21/R22 (Rust-side tests of the matched crate) | LS; `#[test]` counted by regex; not executed |
| `rust/core/**/{tests,benches,examples}` — 2 files | R11/R21/R22 (Rust-side tests of the matched crate) | LS; `#[test]` counted by regex; not executed |
| `rust/sdk/**/{tests,benches,examples}` — 36 files | R11/R21/R22 (Rust-side tests of the matched crate) | LS; `#[test]` counted by regex; not executed |

#### S5. `rust/code_match/src/lang` (32 files)

| Unit | Classification | Method |
| --- | --- | --- |
| `rust/code_match/src/lang/{bash,c,cmake,cpp,csharp,css,elm,fortran,go,hcl,html,java,javascript,json,julia,kotlin,mod,nix,pascal,php,python,r,ruby,rust,scala,solidity,sql,swift,toml,typescript,xml,yaml}.rs` | R11 (per-language literal-syntax tables of the structural matcher) | LS (names listed) |

#### S6. Python examples `examples/*` (294 files in 38 directories, plus 1 files at `examples/` root)

| Unit | Classification | Method |
| --- | --- | --- |
| `examples/amazon_s3_embedding/` — 5 files | R5 | INV: README title |
| `examples/audio_to_text/` — 6 files | R8, R10 | INV: README title; `main.py` read in full |
| `examples/azure_blob_embedding/` — 5 files | R5 | INV: README title |
| `examples/bigquery_target/` — 5 files | R4 | INV: README title |
| `examples/code_embedding/` — 5 files | F1 (same splitter on code), R4 | INV: README title |
| `examples/code_embedding_lancedb/` — 5 files | F1 (same splitter on code), R4 | INV: README title |
| `examples/conversation_to_knowledge/` — 12 files | R20 | INV: README title |
| `examples/csv_to_kafka/` — 7 files | R3, R4 | INV: README title |
| `examples/docs_to_knowledge_graph/` — 8 files | R20 | INV: README title |
| `examples/entire_session_search/` — 7 files | R18 (coding-agent session search; no Eulen surface) | INV: README title |
| `examples/face_recognition/` — 9 files | R23 | INV: README title |
| `examples/files_transform/` — 7 files | N/A: markdown-it-py render, already a dependency | INV: README title; imports of `main.py` |
| `examples/gdrive_text_embedding/` — 5 files | R5 | INV: README title |
| `examples/hn_trending_topics/` — 6 files | R19 | INV: README title |
| `examples/image_search/` — 18 files | R23 | INV: README title |
| `examples/image_search_colpali/` — 18 files | R9 | INV: README title |
| `examples/kafka_to_lancedb/` — 5 files | R3, R4 | INV: README title |
| `examples/manuals_llm_extraction/` — 8 files | R19 | INV: README title; imports of `main.py` |
| `examples/meeting_notes_graph_falkordb/` — 5 files | R20 | INV: README title |
| `examples/meeting_notes_graph_neo4j/` — 5 files | R20 | INV: README title |
| `examples/meeting_notes_graph_surrealdb/` — 7 files | R20 | INV: README title |
| `examples/multi_codebase_summarization/` — 7 files | R11, R19 | INV: README title |
| `examples/multi_format_indexing/` — 9 files | R9 | INV: README title; imports of `main.py` |
| `examples/oci_object_storage_embedding/` — 5 files | R5 | INV: README title |
| `examples/paper_metadata/` — 10 files | R19 | INV: README title; imports of `main.py` |
| `examples/patient_intake_extraction_baml/` — 12 files | R19 | INV: README title |
| `examples/patient_intake_extraction_dspy/` — 12 files | R19 | INV: README title |
| `examples/pdf_embedding/` — 8 files | N/A: Docling is already Eulen's structural parser; splitter = F1 surface | INV: README title; imports of `main.py` |
| `examples/pdf_to_markdown/` — 6 files | N/A: Docling already adopted | INV: README title; imports of `main.py` |
| `examples/postgres_source/` — 6 files | R5, R4 | INV: README title |
| `examples/product_recommendation/` — 14 files | R23, R20 | INV: README title |
| `examples/sec_edgar_analytics/` — 8 files | R23 (RRF hybrid fusion exists in `eulen/knowledge/external/fusion.py`) | INV: README title; imports of `main.py` |
| `examples/slides_to_speech/` — 6 files | R10 | INV: README title |
| `examples/snowflake_target/` — 5 files | R4 | INV: README title |
| `examples/text_embedding/` — 8 files | F1 (splitter use), R4 | INV: README title |
| `examples/text_embedding_lancedb/` — 8 files | R4 | INV: README title |
| `examples/text_embedding_qdrant/` — 6 files | R4 | INV: README title |
| `examples/text_embedding_turbopuffer/` — 6 files | R4 | INV: README title |
| `examples/AGENTS.md` | N/A: agent-instruction/index file | LS |

#### S7. Rust examples `examples/rust/*` (146 files in 26 directories)

| Unit | Classification | Method |
| --- | --- | --- |
| `examples/rust/{amazon_s3_embedding,audio_to_text,code_embedding,code_embedding_lancedb,conversation_to_knowledge,csv_to_iggy,csv_to_kafka,files_to_sqlite,files_transform,gdrive_text_embedding,hn_trending_topics,image_search,image_search_colpali,kafka_consume,meeting_notes_graph_falkordb,meeting_notes_graph_neo4j,multi_codebase_summarization,oci_object_storage_embedding,paper_metadata,pdf_embedding,pdf_to_markdown,postgres_source,text_embedding,text_embedding_lancedb,text_embedding_qdrant,text_embedding_turbopuffer}/` | R21 (Rust SDK examples; this project is Python) | LS (directory names and file counts: amazon_s3_embedding=4, audio_to_text=6, code_embedding=4, code_embedding_lancedb=4, conversation_to_knowledge=9, csv_to_iggy=6, csv_to_kafka=6, files_to_sqlite=7, files_transform=4, gdrive_text_embedding=5, hn_trending_topics=4, image_search=8, image_search_colpali=5, kafka_consume=4, meeting_notes_graph_falkordb=5, meeting_notes_graph_neo4j=5, multi_codebase_summarization=6, oci_object_storage_embedding=4, paper_metadata=8, pdf_embedding=7, pdf_to_markdown=6, postgres_source=5, text_embedding=7, text_embedding_lancedb=7, text_embedding_qdrant=5, text_embedding_turbopuffer=5) |

#### S8. Documentation content `docs/src/content` (docs pages and example posts) (97 files)

| Unit | Classification | Method |
| --- | --- | --- |
| `docs/src/content/docs/about/community.mdx` | N/A: community/contributing | INV (front-matter title/description) |
| `docs/src/content/docs/about/telemetry.mdx` | F2 (hazard H5) | RF |
| `docs/src/content/docs/advanced_topics/concurrency_control.mdx` | R15 | INV (front-matter title/description) |
| `docs/src/content/docs/advanced_topics/custom_target_connector.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/advanced_topics/exception_handlers.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/advanced_topics/index.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/advanced_topics/internal_storage.mdx` | R1 | INV (front-matter title/description) |
| `docs/src/content/docs/advanced_topics/live_component.mdx` | R3 | INV (front-matter title/description) |
| `docs/src/content/docs/advanced_topics/memoization_keys.mdx` | R1 | INV (front-matter title/description) |
| `docs/src/content/docs/advanced_topics/multiple_environments.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/advanced_topics/progress_monitoring.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/advanced_topics/timeouts.mdx` | R16 | INV (front-matter title/description) |
| `docs/src/content/docs/cli.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/cli_commands.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/common_resources/data_types.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/common_resources/id_generation.mdx` | R16 | INV (front-matter title/description) |
| `docs/src/content/docs/common_resources/index.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/common_resources/live_map.mdx` | R3 | INV (front-matter title/description) |
| `docs/src/content/docs/common_resources/rate_limiting.mdx` | R16 | INV (front-matter title/description) |
| `docs/src/content/docs/common_resources/vector_schema.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/amazon_s3.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/azure_blob.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/bigquery.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/doris.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/falkordb.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/google_drive.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/iggy.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/index.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/kafka.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/lancedb.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/localfs.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/neo4j.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/oci_object_storage.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/postgres.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/qdrant.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/snowflake.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/sqlite.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/surrealdb.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/turbopuffer.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/valkey.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/connectors/zvec.mdx` | R4/R5 | INV (front-matter title/description) |
| `docs/src/content/docs/contributing/guide.mdx` | N/A: community/contributing | INV (front-matter title/description) |
| `docs/src/content/docs/contributing/setup_dev_environment.mdx` | N/A: community/contributing | INV (front-matter title/description) |
| `docs/src/content/docs/faq.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/getting_started/ai_coding_agents.mdx` | R17 | INV (front-matter title/description) |
| `docs/src/content/docs/getting_started/installation.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/getting_started/markdown_files.zip` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/getting_started/overview.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/getting_started/quickstart.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/getting_started/rust_quickstart.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/ops/entity_resolution.mdx` | R7 | INV (front-matter title/description) |
| `docs/src/content/docs/ops/index.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/ops/litellm.mdx` | R8 | INV (front-matter title/description) |
| `docs/src/content/docs/ops/sentence_transformers.mdx` | R8 | INV (front-matter title/description) |
| `docs/src/content/docs/ops/text.mdx` | F1, F2, R24 (site docs source) | RF |
| `docs/src/content/docs/programming_guide/app.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/programming_guide/context.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/programming_guide/core_concepts.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/programming_guide/function.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/programming_guide/index.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/programming_guide/live_mode.mdx` | R3 | INV (front-matter title/description) |
| `docs/src/content/docs/programming_guide/processing_component.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/programming_guide/sdk_overview.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/docs/programming_guide/serialization.mdx` | R1 | INV (front-matter title/description) |
| `docs/src/content/docs/programming_guide/target_state.mdx` | R22 (framework documentation) | INV (front-matter title/description) |
| `docs/src/content/example-posts/amazon-s3-embedding.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/audio-to-text.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/csv-to-kafka.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/docs-to-knowledge-graph.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/entire-session-search.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/face-recognition.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/files-transform.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/google-drive-embedding.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/hackernews-trending-topics.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/image-search-colpali.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/image-search.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/index-codebase.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/kafka-to-lancedb.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/manuals-llm-extraction.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/meeting-notes-to-knowledge-graph.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/multi-codebase-summarization.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/multi-format-indexing.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/oci-object-storage-embedding.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/paper-metadata.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/patient-intake-baml.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/patient-intake-dspy.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/pdf-embedding.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/pdf-to-markdown.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/podcast-to-knowledge-graph.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/postgres-source.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/product-recommendation.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/sec-edgar-analytics.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/slides-to-speech.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/text-embedding-lancedb.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/text-embedding-qdrant.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/text-embedding-turbopuffer.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |
| `docs/src/content/example-posts/text-embedding.md` | see the example it documents (R9/R10/R19/R20/R23) | INV (front-matter title) |

#### S9. Documentation-site code and assets (73 files)

| Unit | Classification | Method |
| --- | --- | --- |
| `docs/src/{components,layouts,pages,styles}`, `docs/public`, `docs/scripts`, docs build manifests — (docs root)=13, components=31, data=6, icons=4, images=1, img=2, layouts=1, lib=3, pages=11, styles=1 | N/A: documentation-site build/UI code and static assets | LS |

#### S10. Benchmarks, agent skills/hooks, contributor tooling, CI and root files (100 files)

| Unit | Classification | Method |
| --- | --- | --- |
| `.agents/skills/cocoindex` | R17 | LS |
| `.agents/skills/cocoindex-diagrams` | R17 | LS |
| `.agents/skills/target-connector` | R17 | LS |
| `.agents/skills/upgrade-examples` | R17 | LS |
| `.cargo/config.toml` | N/A: repository/CI/tooling configuration file | LS |
| `.claude/.gitignore` | R17 | LS |
| `.claude/hooks/docs-build-check.sh` | R17 | LS |
| `.claude/hooks/docs-build-run.sh` | R17 | LS |
| `.claude/hooks/py-typecheck-flag.sh` | R17 | RF |
| `.claude/hooks/py-typecheck-run.sh` | R17 | RF |
| `.claude/launch.json` | R17 | LS |
| `.claude/settings.json` | R17 | RF |
| `.claude/skills/cocoindex-diagrams` | R17 | LS |
| `.claude/skills/target-connector` | R17 | LS |
| `.claude/skills/upgrade-examples` | R17 | LS |
| `.env.lib_debug` | N/A: repository/CI/tooling configuration file | LS |
| `.github/ISSUE_TEMPLATE/\360\237\220\233-bug-report.md` | N/A: community issue template | LS |
| `.github/ISSUE_TEMPLATE/\360\237\222\241-feature-request.md` | N/A: community issue template | LS |
| `.github/SECURITY.md` | N/A: CI/community files | LS |
| `.github/dependabot.yml` | N/A: CI/community files | LS |
| `.github/scripts/update_version.py` | N/A: CI/community files | LS |
| `.github/workflows/CI.yml` | N/A: CI/community files | LS |
| `.github/workflows/_docs_release.yml` | N/A: CI/community files | LS |
| `.github/workflows/_test.yml` | N/A: CI/community files | LS |
| `.github/workflows/docs_release.yml` | N/A: CI/community files | LS |
| `.github/workflows/docs_test.yml` | N/A: CI/community files | LS |
| `.github/workflows/e2e_type_check.yml` | N/A: CI/community files | LS |
| `.github/workflows/fast_check.yml` | N/A: CI/community files | LS |
| `.github/workflows/links.yml` | N/A: CI/community files | LS |
| `.github/workflows/prek_autoupdate.yml` | N/A: CI/community files | LS |
| `.github/workflows/release.yml` | N/A: CI/community files | LS |
| `.gitignore` | N/A: repository/CI/tooling configuration file | LS |
| `.gitleaks.toml` | N/A: repository/CI/tooling configuration file | LS |
| `.lycheeignore` | N/A: repository/CI/tooling configuration file | LS |
| `.pre-commit-config.yaml` | N/A: repository/CI/tooling configuration file | LS |
| `.python-version` | N/A: repository/CI/tooling configuration file | LS |
| `AGENTS.md` | N/A: build/community/agent-instruction file | LS |
| `CLAUDE.md` | N/A: build/community/agent-instruction file | LS |
| `CODE_OF_CONDUCT.md` | N/A: build/community/agent-instruction file | LS |
| `CONTRIBUTING.md` | N/A: build/community/agent-instruction file | LS |
| `Cargo.lock` | N/A: build/community/agent-instruction file | LS |
| `Cargo.toml` | N/A: build/community/agent-instruction file | LS |
| `LICENSE` | Licence: Apache-2.0 | RP lines 1-5 |
| `README.md` | N/A: marketing/overview; claims not accepted as proof (R18) | RP lines 1-200 |
| `about.hbs` | N/A: licence-notice template | LS |
| `about.toml` | N/A: build/community/agent-instruction file | LS |
| `benchmarks/entity_resolution/.env.example` | R7 | LS |
| `benchmarks/entity_resolution/.gitignore` | R7 | LS |
| `benchmarks/entity_resolution/README.md` | R7 | RP lines 1-12 |
| `benchmarks/entity_resolution/benchmark.py` | R7 | LS |
| `benchmarks/entity_resolution/pyproject.toml` | R7 | LS |
| `benchmarks/file_summarization/.gitignore` | R21 | LS |
| `benchmarks/file_summarization/BENCHMARK_REPORT.md` | R21; R18 (README-class claims) | RP lines 1-12 |
| `benchmarks/file_summarization/README.md` | R21 (Rust SDK vs Python SDK benchmark) | RP lines 1-12 |
| `benchmarks/file_summarization/python/benchmark.py` | R21 | LS |
| `benchmarks/file_summarization/python/common.py` | R21 | LS |
| `benchmarks/file_summarization/python/pyproject.toml` | R21 | LS |
| `benchmarks/file_summarization/python/runner.py` | R21 | LS |
| `benchmarks/file_summarization/run.sh` | R21 | LS |
| `benchmarks/file_summarization/rust/Cargo.lock` | R21 | LS |
| `benchmarks/file_summarization/rust/Cargo.toml` | R21 | LS |
| `benchmarks/file_summarization/rust/src/main.rs` | R21 | LS |
| `benchmarks/state_store/README.md` | R1 (engine state-store cost benchmark) | RP lines 1-40 |
| `benchmarks/state_store/main.py` | R1 | LS |
| `benchmarks/state_store/pyproject.toml` | R1 | LS |
| `benchmarks/state_store/run.sh` | R1 | LS |
| `benchmarks/state_store/runner.py` | R1 | LS |
| `context7.json` | N/A: build/community/agent-instruction file | LS |
| `dev/README.md` | N/A: contributor tooling | LS |
| `dev/agent-checks/docs-build-run.sh` | N/A: contributor tooling | LS |
| `dev/agent-checks/py-typecheck-run.sh` | R17 | RF |
| `dev/agent-skills/cocoindex-diagrams/SKILL.md` | R17 | LS |
| `dev/agent-skills/cocoindex-diagrams/assets/starter.astro` | R17 | LS |
| `dev/agent-skills/cocoindex-diagrams/references/layout-patterns.md` | R17 | LS |
| `dev/agent-skills/cocoindex-diagrams/references/pitfalls.md` | R17 | LS |
| `dev/agent-skills/cocoindex-diagrams/references/workflow.md` | R17 | LS |
| `dev/agent-skills/cocoindex-diagrams/scripts/preview.sh` | R17 | LS |
| `dev/agent-skills/target-connector/SKILL.md` | R17 | LS |
| `dev/agent-skills/target-connector/attachments.md` | R17 | LS |
| `dev/agent-skills/target-connector/input_safety.md` | R17 | LS |
| `dev/agent-skills/upgrade-examples/SKILL.md` | R17 | LS |
| `dev/check_sdk_no_pyo3.sh` | N/A: contributor tooling | LS |
| `dev/generate_cli_docs.py` | N/A: contributor tooling | LS |
| `dev/neo4j.yaml` | N/A: contributor tooling | LS |
| `dev/plans/rust-sdk-ergonomics.md` | N/A: contributor tooling | LS |
| `dev/postgres.yaml` | N/A: contributor tooling | LS |
| `dev/run_cargo_test.sh` | N/A: contributor tooling | LS |
| `dev/run_cargo_test_rust_externs.sh` | N/A: contributor tooling | LS |
| `dev/run_maturin_develop.sh` | N/A: contributor tooling | LS |
| `dev/rust-guidelines.md` | N/A: contributor tooling | LS |
| `dev/update_rust_extern_locks.sh` | N/A: contributor tooling | LS |
| `pyproject.toml` | N/A: packaging manifest (deps, python>=3.11) | RF |
| `ruff.toml` | N/A: build/community/agent-instruction file | LS |
| `skills/cocoindex/SKILL.md` | R17 | LS |
| `skills/cocoindex/references/api_reference.md` | R17 | LS |
| `skills/cocoindex/references/connectors.md` | R17 | LS |
| `skills/cocoindex/references/patterns.md` | R17 | LS |
| `skills/cocoindex/references/setup_database.md` | R17 | LS |
| `skills/cocoindex/references/setup_project.md` | R17 | LS |
| `uv.lock` | N/A: build/community/agent-instruction file | LS |

### 3.5 Target-project ledger (`aimware-ai/eulen-backend` at `6e97525`)

#### P1. Governing documents

| Unit | Classification | Method |
|---|---|---|
| `CLAUDE.md` (byte-identical to `AGENTS.md`) | governs method (precedence, §8.2 `[DECIDED]`/`[OPEN]` rule, §8.8) | RF |
| `EULEN_BACKEND_ARCHITECTURE.md` (3,351 lines) | decision register for every finding and rejection | RF lines 1-330 (preamble, §1–§4.6), 455-555 (§7.6–§8.1), 738-997 (§10.1–§10.7.3); RP 1468-1480 (§16.1), 2441-2457 (§28), 3103-3106; GREP over the whole file for `OPEN`, `DECIDED`, chunk, ingest, Alembic, dspy, TTS, graph, Lua, §32 records (§32.3, §32.7, §32.8, §32.10, §32.13, §32.20, §32.35) and §33 |
| `EULEN_MEMORY_ARCHITECTURE.md` | R7 | RP 1-60 |
| `EULEN_UX_BLUEPRINT.md`, `OPERATIONS.md`, `README.md`, `EULEN_REPO_RESEARCH_SYNTHESIS.md`, `doc/repo-research/GROUP3_PIXELRAG_UNLIMITEDOCR.md`, `doc/*.md` | R9, R10, R15, R20 | GREP; RP `OPERATIONS.md` 901-918, synthesis 560-580, GROUP3 800-830 |
| Remaining root documents (`EULEN_BLUEPRINT_AUDIT.md`, `EULEN_COMPETITIVE_LANDSCAPE.md`, `EULEN_PROVIDER_LADDER_ARCHITECTURE.md`, `EULEN_UNIT_ECONOMICS.md`, `EULEN_VOICE.md`, `FREE_STACK_RETRIEVAL_FINAL_REPORT.md`, `ITEM_6_FINAL_REPORT.md`, `MERGE_RECONCILIATION.md`, `APP_RETENTION_PSYCHOLOGY_PLAYBOOK.md`, `PRICING_PSYCHOLOGY_REPORT.md`, `EULEN_BACKEND_IMPLEMENTATION_PLAN.md`) | no CocoIndex capability maps | LS; GREP `cocoindex` over the whole tree (no match) |

#### P2. Code read in full or in part

| Unit | Classification | Method |
|---|---|---|
| `eulen/knowledge/ingestion/chunking.py` | F1, F2, R13, R14 target | RF |
| `eulen/knowledge/ingestion/plain.py` | F1, F2, R14 target | RF |
| `eulen/knowledge/ingestion/parsers.py` | F1, F2 target (protocol) | RF |
| `eulen/knowledge/ingestion/pipeline.py` | F1, F2 target | RF |
| `eulen/knowledge/ingestion/batch.py` | R1, R2, R15 | RF |
| `eulen/knowledge/ingestion/transcribe.py` | R10 | RF |
| `eulen/knowledge/ingestion/__init__.py` | R1 (`INGESTION_VERSION`) | RF |
| `eulen/knowledge/ingestion/registry.py` | F1, F2 (extensions, caps) | RP 60-70, 494-545; GREP |
| `eulen/knowledge/ingestion/sniff.py` | F1 decision check | RP 1-120 |
| `eulen/knowledge/ingestion/grobid.py` | R19 | RP 1-80 |
| `eulen/knowledge/ingestion/hardening.py` | F1 (notebook route) | RP 382-416 |
| `eulen/knowledge/ingestion/upload.py` | F1, F2, R2 | RP 296-330; GREP |
| `eulen/knowledge/ingestion/checkpoint.py` | R1, R2 | GREP |
| `eulen/knowledge/ingest.py` | R6, R8 | RF |
| `eulen/knowledge/reembed.py` | R1, R6 | RF |
| `eulen/knowledge/corpus.py` | R1, R12 | RF |
| `eulen/knowledge/passages.py` | F1 (model-visible passages) | RF |
| `eulen/knowledge/citations.py` | F1, R12 | RP 1-120; GREP `verify` |
| `eulen/knowledge/ranking.py` | F1 | RP 190-200; GREP |
| `eulen/knowledge/external/boundary.py` | R13 | RP 384-434; GREP symbols |
| `eulen/knowledge/external/materialise.py` | R13 | RP 225-300 |
| `eulen/knowledge/external/pacing.py`, `fusion.py`, `cache.py` | R16, R23 | RP first lines; GREP |
| `eulen/chat/attachment_context.py` | F1 | RF |
| `eulen/chat/ingestion.py` | F1, F2 | RF |
| `eulen/workspace/indexing.py` | R1, R8 | RF |
| `eulen/workspace/reference_manager/service.py`, `entries.py` | R7 | GREP; RP 40-130 |
| `eulen/memory/service.py`, `lifecycle.py` | R7 | GREP |
| `eulen/inference/client.py` | R8 | RP 800-841 |
| `eulen/worker.py` | F2, R15 | RP 1060-1102; GREP |
| `eulen/accounts/pricing/catalog.toml` | R1 | RP 36-75, 118-141 |
| `config/base.py` | R8 | GREP (embedding, retrieval settings) |
| `eulen/data/migrations/versions/0006_*.py`, `0013_*.py` | R4 | GREP |
| `tools/{ledger,clients,collector,evidence,spend}.py` | R1 (evaluation re-run capture) | RP 1-40 |
| `eval/gold/v1/corpus.jsonl`, `eval/papers/free-stack-raw-v1.jsonl`, `free-stack-translated-raw-v1.jsonl` | corpora of E5, E6, E16 | structure (keys) inspected; used as input |
| `eval/launch/whisper_limits.json`, `eval/launch/capacity_sim/REPORT.md`, `eval/launch/pixel_embedding_catalogue_survey.json` | R10, R15, R9 | RP 1-60; GREP |
| `pyproject.toml`, `uv.lock`, `.python-version`, `.gitignore`, `.pre-commit-config.yaml`, `.github/workflows/*.yml` | F2, R17 | RF `pyproject.toml` (comments excluded from review); `uv.lock` parsed with `tomllib` (package graph, base-closure computation); GREP others |

#### P3. Remaining units, screened by keyword

Method for every row: all files enumerated with `git ls-files` and line counts; a keyword scan of `eulen/` for `chunk`, `embed`, `split`, `memoiz|lru_cache|functools.cache`, `incremental`, `knowledge graph|entity resolution|dedup`, `token bucket|rate limit` listed the matching files; every matching file not listed in P2 was not read in full — its match was inspected by line where it bore on a finding or rejection. No CocoIndex capability maps to these units unless a finding or rejected item names them.

| Package | Files | Classification |
|---|---|---|
| `eulen/accounts` | 33 | no target (credits, entitlements, pricing, identity) |
| `eulen/agent` | 16 | no target (agent tasks, Deep Research, Council, skills) |
| `eulen/analytics` | 15 | no target (Tinybird, outbox, signing) |
| `eulen/billing` | 10 | no target (Stripe) |
| `eulen/chat` (other than P2) | 14 | no target (turns, streaming, conductor) |
| `eulen/data` | 31 | R4 context (engine, redis, objects, scheduling, 25 migrations) |
| `eulen/inference` (other than P2) | 13 | no target (client, admission, context, tokens); `tokenizer_cache` blob not read |
| `eulen/knowledge` (other than P2) | 65 | R13/R16/R23 context (external providers, fetch, sanitise, language, text, silos, scope, routing, evaluation) |
| `eulen/memory` | 5 | R7 context |
| `eulen/observability`, `eulen/retention`, `eulen/security`, `eulen/workspace` (other than P2), `eulen/main.py`, `eulen/scheduler.py`, `eulen/__init__.py` | 8 + 11 + 7 + 33 + 3 | no target |
| `tests/` | 354 | the ingestion directory, `test_attachments.py`, `test_turn_attachments.py`, `test_boundary.py`, `test_citations.py` executed (E17); others LS |
| `tools/`, `economics/`, `eval/`, `config/`, `deploy/`, `vendors/`, `doc/` | 96 + 25 + 1,055 + 5 + 3 + 17 + 22 | no target except the files named in P2; LS |

### 3.6 Unverified

| Item | Reason |
|---|---|
| Content of `https://cocoindex.io/` and `https://cocoindex.io/cocoindex-code` | host refused by the egress proxy (§3.2) |
| Behaviour of repository HEAD `439b785` | not built; all executions are of the PyPI 1.0.25 wheel (one CocoIndex test written for HEAD fails on it) |
| Gain from `RecursiveSplitter` on Java, C#, Ruby, PHP, Swift, Kotlin, R, SQL, shell, HTML, CSS, JSON, YAML, TOML, XML | not measured (hazards H1–H3 were measured for several of them) |
| Abort behaviour of tree-sitter grammars not fuzzed | only Markdown and YAML aborted among the 24 language/shape pairs and 9 further shapes run; other grammar and input combinations were not run |
| Eulen tests that load Docling models, and the RapidOCR engine test | not passing in this environment (`huggingface.co` refused; `onnxruntime` not installed) |
| Production memory limit of `worker-long-running` | not stated in the repository |
| CocoIndex-code, CocoIndex Rust SDK and README performance claims | not executed (R18, R21) |
