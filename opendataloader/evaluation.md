# OpenDataLoader PDF — evaluation against Eulen

## Basis

- Sources: `https://github.com/opendataloader-project/opendataloader-pdf`, `https://opendataloader.org/`.
- `https://opendataloader.org/` was not reachable from the evaluation environment: the proxy refused the CONNECT to `opendataloader.org:443` (403) and the web fetch tool returned ENOTFOUND. Nothing from that site is read; it is unverified in section 3.
- Repository read: commit `78d98b18e937fa56fab1c95224921dcf7518be7d` (2026-10-15), version 2.5.14-SNAPSHOT / `dev0`.
- Executed ODL artefact: PyPI `opendataloader-pdf` 2.5.13 (shaded jar), Java 21.0.12. The executed jar (2.5.13) differs from the read source (2.5.14-SNAPSHOT); every executed ODL result below is a 2.5.13 result.
- Executed Eulen environment: base commit `6e97525`, Python 3.13.16, docling 2.123.1, docling-parse 7.16.0, pypdf 6.16.2, pypdfium2 5.13.0 (PDFium 153.0.7999.0), pdfplumber 0.11.10, weasyprint 69.0, installed from `uv.lock` (`ingest` and `dev` groups).
- Not executed: a full Docling `convert` (the Hugging Face model downloads are blocked in the environment, 403). Statements about Docling's pipeline are traced to Docling 2.123.1 source files and marked "traced". Probes that need a `DoclingDocument` build one by hand in the shape the traced source produces.
- Licences: ODL repository Apache-2.0 (`LICENSE`, sha256 `c95bae1d1ce0235ecccd3560b772ec1efb97f348a79f0fbe0a634f0c2ccefe2c`; `NOTICE`); veraPDF components MPL-2.0, chosen from dual-licensed options (`THIRD_PARTY/THIRD_PARTY_LICENSES.md` line 4); test-scope EPL-1.0/2.0 and CDDL-1.1 in the third-party list. No finding adopts an ODL package; every finding is an idea written natively.
- Probe scripts and generated PDFs were scratch files outside the repository and are not committed. Each proof below states its inputs, versions and measured values.
- Decision checks use `EULEN_BACKEND_ARCHITECTURE.md` at `6e97525`. No finding below closes an `[OPEN]` item (the register is §33.1–§33.2; none concerns these targets) or reopens a `[DECIDED]` item.

## 1. Findings

### F1 — Pages the Docling pipeline fails on are absent from the parsed document, unflagged and unrecorded

- **Useful, and where in the source.** ODL carries the engine's failed-page list through to the result and either re-processes those pages on another path or fails with the page numbers named; it does not emit a document that silently omits them.
  - `python/opendataloader-pdf/src/opendataloader_pdf/hybrid_server.py:285-306` (`_extract_failed_pages_from_errors`): reads failed page numbers from Docling error messages; its docstring states that Docling lists failed pages in the pages dict as empty entries.
  - `hybrid_server.py:698-783`: sets the response status `partial_success` and returns `failed_pages`.
  - `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/HybridDocumentProcessor.java:325-342`: re-processes backend-failed pages on a local path or, with fallback disabled, fails.
  - `HybridDocumentProcessor.java:460-483` (`failFastIfBackendFailedWithoutFallback`): the exception lists the 1-indexed failed pages; its Javadoc states the alternative is exit 0 with a sparse JSON that drops failed pages.
  - Tests: `DoclingFastServerClientTest.java:83-125,166-188` (failed pages parsed; non-integer entries ignored), `HybridBackendFailureIntegrationTest`, `HybridDocumentProcessorTest`, `python/opendataloader-pdf/tests/test_hybrid_server_partial_success.py`.
- **Why.** Eulen accepts `ConversionStatus.PARTIAL_SUCCESS` and keeps the surviving pages. A page the Docling pipeline failed on leaves no `ParsedPage`, no chunk and no flag. ARCH §10.3.3 states the discipline "flag rather than delete … never dropped silently at parse time".
- **How (source mechanism).** The engine's per-page failure list is read as data and surfaced to the caller; the caller decides per page (retry on another path, or fail) with the page numbers named.
- **Proof.**
  - Docling 2.123.1 (traced): `docling/pipeline/standard_pdf_pipeline.py:985-1023` (`_integrate_results` drops failed pages and sets `PARTIAL_SUCCESS`); `:1128-1172` (`_add_failed_pages_to_document` re-adds each failed page to `document.pages` as an empty `PageItem`); `docling/datamodel/base_models.py:320-336` (`ErrorItem` carries `page_no`, `None` for document-scoped errors); `standard_pdf_pipeline.py:1004-1017` (a stage timeout also sets `PARTIAL_SUCCESS`, with an `ErrorItem` that carries no page number).
  - Eulen (read): `eulen/knowledge/ingestion/structural.py:195-202` accepts `SUCCESS` and `PARTIAL_SUCCESS` and passes only `str(error.error_message)` as warnings; `structural.py:300-307` builds `ParsedPage` entries only for page numbers that have blocks; `structural.py:308-315` sets `page_count` from `document.pages`; `eulen/knowledge/ingestion/parsers.py:185` defines `ParsedDocument.warnings`; it is read nowhere outside `pipeline.py:524,580,589,690` (merge only; a search of `eulen/` and of `upload.py`, `batch.py`, `runtime.py` finds no consumer); `eulen/knowledge/ingestion/chunking.py:255-265,291-302` attach `quality_flags` only to chunk rows, so a page with no chunk has no flag carrier; `quality.py:174-175` (`SPARSE_PAGE`) is evaluated per page inside that same loop.
  - Executed (hand-built `DoclingDocument` shaped as the traced source shapes a `PARTIAL_SUCCESS`: three pages in `document.pages`, text items on pages 1 and 3, page 2 empty; warning text "Page 2: stage failed"): `structural._translate` returned `page_count` 3, page numbers `[1, 3]`, warnings `('Page 2: stage failed',)`; `chunking.chunk` returned chunks on pages `[1, 3]` with empty `quality_flags` on both. Nothing identifies page 2 in the chunk output.
  - Contrast inside Eulen: the OCR path appends an empty `ParsedPage` plus a warning for a page it could not render (`eulen/knowledge/ingestion/pipeline.py:525-527`); `branch.probe_pdf` routes a page docling-parse cannot decode to OCR (`branch.py:259-275`), which covers docling-parse failures only, not layout or table-stage failures that produce `PARTIAL_SUCCESS`.
  - Not executed: a real Docling run that fails a page (models unavailable).
- **References.** ARCH §10.3.3, §32.37.
- **Target point.** `eulen/knowledge/ingestion/structural.py:195-202` (status handling), `:300-315` (`_translate` page construction); consumers `eulen/knowledge/ingestion/parsers.py:171-185` (`ParsedDocument`), `chunking.py:291-302` (flag carrier), `quality.py:156-191` (`flags_for_page`).
- **Adoption type.** Idea; written natively in Eulen's conventions. No ODL code or package.
- **Decision check.** Consistent with ARCH §10.3.3 and §32.37 (the three-gate `QualityFlag` set is not extended by the facts above: `SPARSE_PAGE` exists). No `[OPEN]` item involved.

### F2 — A CID text layer with no usable `/ToUnicode` decodes to wrong letters in docling-parse, and no Eulen gate sees it

- **Useful, and where in the source.** ODL measures the share of replacement characters per page and warns / routes on it.
  - `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/TextProcessor.java:60` (`measureReplacementCharRatio`); `ContentFilterProcessor.java:75-79` (ratio stored per page; WARNING names CID-keyed fonts without ToUnicode mappings); `hybrid/TriageProcessor.java:715` (ratio read as a routing signal); test `CidFontDetectionTest.java:128-229` (synthetic Type0 Identity-H font without `/ToUnicode`: ratio ≥ 0.3; boundary tests at 0.29 and 0.30) and `TriageProcessorTest.java:359-370` (exact 0.3 routes to the backend).
- **Why.** ARCH §10.3.3 gate 1 is "closing a named silent-failure mode": a text layer that exists and does not decode. Eulen's signal for it is U+FFFD plus docling-parse `GLYPH<…>` placeholders (`eulen/knowledge/ingestion/branch.py:107-114,251-253`). For the construct below, docling-parse returns neither; it returns mapped but wrong characters, so the signal is blind.
- **How (source mechanism).** veraPDF yields U+FFFD for a glyph with no Unicode mapping; ODL counts those per page and acts at a 0.3 threshold.
- **Proof (executed).**
  - Input: a 5-line Latin page rendered by WeasyPrint 69.0 (DejaVu Sans, embedded as one Type0 `/Identity-H` `CIDFontType2` font); `/ToUnicode` removed from that Type0 font with pypdf 6.16.2 (1 Type0 font, 1 `/ToUnicode` removed).
  - ODL jar 2.5.13 on that file: the log reports "Page 1: 100% of characters are replacement characters (U+FFFD). This PDF likely contains CID-keyed fonts without ToUnicode mappings…" (`ContentFilterProcessor`), and the text output is empty.
  - Eulen `sanitise_pdf` → `probe_pdf` on that file: `born_digital=True`, `character_count=255`, `replacement_ratio=0.0`, `script_coverage=1.0`, `image_area_ratio=0.0`; docling-parse 7.16.0 word cells: 65 words, 319 characters, 0 U+FFFD, text that is the original letters shifted by a constant code offset.
  - Controls on the same page: original WeasyPrint bytes and a pypdf rewrite with `/ToUnicode` kept both give 70 words, 334 characters, 0 U+FFFD, correct text.
  - Gate values: `REPLACEMENT_RATIO_CEILING` 0.3 (`branch.py:60`); `GateThresholds.replacement_ratio` 0.3 (`quality.py`); `carries_text` (`branch.py:135-151`) is true for this page, so it is not routed to OCR and no `REPLACEMENT_CHARACTERS` or `SCRIPT_MISMATCH` flag is produced.
  - Prevalence: census of Type0 fonts (pypdf, page and form-XObject resources, each font object once) over the 11 documents `1901.03003.pdf`, `2408.02509v1.pdf` and the 9 `PDFUA-Ref-2-*` files: 17 Type0 fonts, 17 with `/ToUnicode`, 0 without. Prevalence in Eulen uploads is not measured. `branch.py:218-225` records that Prince-typeset OpenStax PDFs carry Type0 fonts without `/ToUnicode` that docling-parse decodes in full (`eval/launch/pixel_retrieval.json`), so absence of `/ToUnicode` alone does not separate the failing case.
  - Not executed: a full Docling `convert` on the file (models unavailable); the text-layer level is executed, the step from word cells to document items is traced (`docling/backend/docling_parse_backend.py`, `docling/utils/layout_postprocessor.py:303-321`).
- **References.** ARCH §10.3.2, §10.3.3 gate 1 (signal list, line 820).
- **Target point.** `eulen/knowledge/ingestion/branch.py:215-298` (`probe_pdf`: text assembly at `:251-253`, `PageProbe` fields at `:119-132`, `carries_text` at `:135-151`).
- **Adoption type.** Idea; written natively. No ODL code or package.
- **Decision check.** The 0.3 threshold ("the one number §10.3.3 fixes", `branch.py:60-63`) is not touched by the facts above. §10.3.3 gate 1 names five signals (replacement-character ratio, characters-per-page floor, script glyph coverage, image-area ratio, tagged structure) and states that the routing publishes its own precision/recall; none of the five measures decodability when docling-parse returns mapped characters. No `[OPEN]` item involved.

### F3 — The Docling converter is built without `allowed_formats`, so it enables all 31 Docling input formats

- **Useful, and where in the source.** `python/opendataloader-pdf/src/opendataloader_pdf/hybrid_server.py:1086-1096`: `DocumentConverter(allowed_formats=[InputFormat.PDF], …)` with the comment that `format_options` overrides options but does not restrict input, that Docling enables every format it knows (31 in 2.124.0, up from 17 in 2.94.0), and that content sniffing selects the backend regardless of the file suffix. Test `python/opendataloader-pdf/tests/test_hybrid_server_ocr_options.py:478-497` (`test_converter_restricts_input_to_pdf`).
- **Why.** ARCH §21.6: "no parser touching bytes that failed registry validation"; §7.6: every upload is sniffed and re-validated against the registry before ingestion. Eulen routes only PDF (`IngestionRoute.PAGED`), DOCX and PPTX (`IngestionRoute.STRUCTURAL`) to `DoclingParser` (`eulen/knowledge/ingestion/registry.py:317-345`, `runtime.py:230-244`).
- **How (source mechanism).** The converter is constructed with an explicit list of enabled formats.
- **Proof (executed).**
  - `InputFormat` has 31 members in docling 2.123.1; the converter built by `DoclingParser._build` reports 31 allowed formats.
  - A ZIP containing `mimetype` = `application/vnd.oasis.opendocument.text`, `content.xml` (ODT body) and `word/document.xml`: Eulen `sniff` declared as DOCX accepts it as the DOCX registry row (`sniff.py:112-122` checks member names only); Docling's own content guess selects the OpenDocument backend; `DoclingParser.parse` raised `DocumentParseError` with message `ImportError` (`docling/backend/opendocument_backend.py:165`, package `odfdo` absent). The bytes reached a backend for a format that is not in the registry.
- **References.** ARCH §7.6 (lines 455-494), §21.6 (line 2114).
- **Target point.** `eulen/knowledge/ingestion/structural.py:165-167` (`DoclingParser._build`, `DocumentConverter(...)` call); `eulen/knowledge/ingestion/sniff.py:112-122`.
- **Adoption type.** Idea; written natively.
- **Decision check.** Enforces the `[DECIDED]` allowlist of §7.6; changes nothing in it.

## 2. Rejected

Each entry: item — source location — basis. "Proof" cites the executed or read evidence; "Conflict" cites the governing decision.

- **R1. PDF hidden-text, off-page, tiny-text, hidden-layer filtering** — `FilterConfig.java`, `HiddenTextProcessor.java:35,56`, `ContentFilterProcessor.java`, `TextProcessor.filterTinyText` (`TextProcessorTest.java:262-273`), `--content-safety-off` (`CLIOptions`), README claims.
  - Proof (ODL behaviour): `FilterConfig` default `filterHiddenText=false` (`FilterConfigTest.java:14`); the hidden-text path runs only when that flag is true (`DocumentProcessor.java:413`) and no CLI, Python or Node option sets it true (`--content-safety-off` can only turn filters off; `options.json`). Executed on jar 2.5.13 with 8 generated variants (control, white text, render mode 3, covered by a rectangle, tiny font, off page, off crop box, optional-content group off): default output leaks white text, render-mode-3 and covered text and removes tiny font, off page, off crop box and OCG-off text. ODL's own fixture `samples/pdf/safety-trigger.pdf` (sha256 `08cd3eaa2e4eaa0f1c7eb72b1e4f8f7e409e608e66b057cc7c94bd1279a8d1eb`): default output keeps the three hidden lines (`safety-trigger.txt` lines 5-7); `verification/ci-verify.py:1252-1262` checks exit code and file existence only. `skills/odl-pdf/SKILL.md:267-269` and `.agents/skills/odl-fix/SKILL.md:603` state hidden text stays out of default output; the executed default contradicts both.
  - Proof (measurement for Eulen): PDFium (pypdfium2 5.13.0) exposes per-character fill colour and box. The rule of `HiddenTextProcessor` (WCAG contrast ratio of fill against the dominant surrounding colour below 1.2, under 1% drawn pixels) flagged 31/31 hidden characters in the white-text variant and 141 characters (the three hidden lines) in `safety-trigger.pdf`, and 0 characters in each of the other seven variants (control included). Over the 11 real documents (476,929 non-whitespace characters): 0 flagged in 9 documents; 31 (0.053%) in `PDFUA-Ref-2-01_Magazine-danish.pdf` and 254 (0.2505%) in `PDFUA-Ref-2-08_BookChapter.pdf`, all visible text over photographs: 285 false-positive characters (0.060%), 0 true positives. A text-matrix font-size rule flagged every character in 5 of 11 documents (`FPDFText_GetFontSize` returns the raw text-space size); a glyph-box-height ≤ 1 pt rule flagged 555 characters in `1901.03003.pdf` (dash, underscore and U+FFFE glyph boxes). Prevalence in the 11 documents: render-mode-3 characters 0 of 577,836 text-object characters; optional-content groups 0.
  - Eulen state (executed, `sanitise_pdf` then docling-parse word cells): white-text, render-mode-3, tiny-font, OCG-off and covered text reach the cells; off-page and off-crop-box text does not.
  - Conflict/standard: ARCH §32.81 `[DECIDED — founder, 2026-10-10]` states the standard "content is not discarded unless its exclusion is justified with high confidence and ambiguity biases toward retention" and rules out contrast heuristics (item (e)); that decision is scoped to the web boundary (HTML). The measured precision here is 0 of 285. ARCH §21.6 (uploads) lists no hidden-content handling; §32.12 carries forward "the hidden-content filters (§21.4)", and §21.4 is the retrieval-side choke point for fetched content. Whether uploaded PDFs are in scope of such a filter is not decided by those sections and is not decided here.
- **R2. ODL local engine / XY-Cut++ reading order for Arabic** — `XYCutPlusPlusSorter.java:556-578,644-649`, local JSON/Markdown/text output.
  - Proof (executed): a two-column right-to-left Arabic page (8 paragraphs, WeasyPrint, DejaVu Sans, ground truth in logical order): ODL jar 2.5.13 text, JSON and Markdown recovered 0/8 paragraphs verbatim and 0/8 as bags of words (characters in visual order, columns interleaved); docling-parse text-line cells recovered 8/8 verbatim; pdfplumber 0.11.10 `extract_text` 0/8. A tagged variant (`pdf_tags=True`, `/StructTreeRoot` present) with `--use-struct-tree`: 0/8. `XYCutPlusPlusSorterTest.java` asserts left-to-right column order only; `DEFAULT_BETA=2.0` (`XYCutPlusPlusSorter.java:47-50`).
  - Conflict: ARCH §32.12 (`[DECIDED]`: Docling is the structural parser, called directly as a Python library; adopting the JVM layer on benchmark ordering alone is ruled out) and §33.1 item 1 (Arabic gate ran; Azure AI Document Intelligence selected).
- **R3. Page triage routing (table borders, line ratio, scanned-page rule, `triage.json`)** — `TriageProcessor.java`, `TriageLogger.java`, `TriageProcessorTest.java`, `ScannedPageTriageIntegrationTest.java`, `TriageProcessorIntegrationTest.java`.
  - Proof: Eulen sends every born-digital PDF page to Docling (`branch.py`, `pipeline.py`), so table-border routing has no target; the scanned-page rule (image ratio ≥ 0.4 and ≤ 5 non-whitespace chunks) is covered by `branch.py:89-95` (image ratio 0.85) and `:65-74` (100-character floor): executed `chinese_scan.pdf` (sha256 `972b342f…ae3c`) → `born_digital=False`, 0 words. Eulen already publishes triage precision/recall (`quality.py` `TriageScore`, ARCH §10.3.3). `TriageProcessorIntegrationTest` needs `tests/benchmark/pdfs` (Git LFS), which is absent from the clone: not executed.
- **R4. `--sanitize` (regex replacement of emails, URLs, numbers)** — `FilterConfig.java:39-80`, `ContentSanitizer`, `SanitizationRule`.
  - Proof (executed): jar 2.5.13 `--sanitize` on `1901.03003.pdf` replaced the author email, `https://github.com/Canjie-Luo/MORAN_v2` (→ `https://example.com`) and grant identifiers `2016YFB1001405` / `201607010227` with synthetic values (output text lines 7, 16, 480); `skills/odl-pdf/references/option-interactions.md` B.7 states the fidelity cost. Eulen's quotation check (ARCH §10.12) verifies quotations against stored chunk text.
- **R5. Strikethrough / underline detection** — `TextDecorationProcessor.java`, `--detect-strikethrough`.
  - Proof (executed): jar 2.5.13 on `samples/pdf/strikethrough.pdf` (sha256 `3dbc2438…8593`) produced the heading text with no strikethrough marker; `verification/ci-verify.py:121-125,1213-1214` marks it a known issue. `ParsedBlock` has no strikethrough field (`eulen/knowledge/ingestion/parsers.py:69-96`).
- **R6. Tagged-PDF export and tagged-PDF ingest** — `AutoTagger`, `AutoTaggingProcessor.java`, `PDFWriter.java`, `TaggedDocumentProcessor.java`, `--use-struct-tree`, `ParentTreeOrderTest`, `CaptionPlacementTest`, `HybridReferenceTrailerTest`, `AutoTaggerTest`.
  - Proof: no requirement for tagged or PDF/UA output in `EULEN_UX_BLUEPRINT.md`, ARCH, README, OPERATIONS or `eulen/workspace/export`; Arabic result above (0/8 on the tagged path); the Eulen eval data contains no tagged-PDF measurement.
- **R7. Unicode sanitising of extracted text (`sanitize_unicode`)** — `hybrid_server.py:281-309,786-809`.
  - Proof (executed): docling-parse 7.16.0 maps ToUnicode U+0000 and lone surrogates to empty strings; no NUL or surrogate reaches Eulen chunks.
- **R8. `--replace-invalid-chars` (U+FFFD → space)** — `TextProcessor.java:47-54`.
  - Conflict: ARCH §10.3.3 / §32.37 "flag rather than delete"; replacement removes the signal `REPLACEMENT_CHARACTERS` uses. Executed `samples/pdf/invalid-chars.pdf` (sha256 `5e85cb65…da01`) through Eulen: 7 of 153 characters U+FFFD (4.49%), below the 0.3 gate, reaches the text layer.
- **R9. Password-protected PDFs (`--password`)** — `CLIMainTest.java`, `samples/pdf/password-protected.pdf` (sha256 `ca4b20fc…9127`).
  - Conflict: ARCH §7.6 (line 494): a PDF that needs a password is refused; "there is no password in the upload contract". Executed: Eulen `sanitise_pdf` rejects it ("needs a password to open"). Adding a password to the contract is a product decision.
- **R10. Failure-body content rule (error text must not quote input)** — `python/opendataloader-pdf/tests/test_hybrid_server_failure_response.py`.
  - Proof: already satisfied; `DocumentParseError` carries only `type(error).__name__` (`structural.py:193`, `plain.py:281,309`, `ocr.py:314`, `candidates.py:176,277,409`, `transcribe.py:193`). ODL issue #725 (non-ASCII Windows environment path, fixed in docling-parse 7.22.2) concerns Windows; Eulen deploys on Linux (`nixpacks.toml`, `Procfile`).
- **R11. Log-forging defences (`_safe_log_name`, `_pairs`, traceback continuation prefix)** — `test_hybrid_server_logging.py`.
  - Proof (executed): `eulen/observability/logging.py:110-149` (`JsonFormatter`) writes one `json.dumps` object per record; a record whose extra field held a newline, a forged log header and an ANSI escape produced 1 physical line, no raw newline, no raw escape, and the value round-tripped. Already satisfied.
- **R12. Model warm-up / prefetch at server start** — `hybrid_server.py:1173-1206`.
  - Not proven: Eulen has no warm-up or prefetch (`nixpacks.toml`, `Procfile`, no `initialize_pipeline`); the cost cannot be measured without the model downloads (blocked). Dropped under the proof rule.
- **R13. Picture description, prompt, area threshold, alt-text sanitising** — `hybrid_server.py`, `SemanticPicture.java`, `PictureDescriptionE2ETest`, `test_hybrid_server_picture_description.py`.
  - Not proven: requires a VLM and Docling models (blocked); ARCH names no picture-description feature for ingestion.
- **R14. Formula enrichment / LaTeX** — `SemanticFormula.java`, `DoclingSchemaTransformer.java`, `hybrid_server.py`. Not proven (models blocked); no Eulen formula field in `ParsedBlock`.
- **R15. Heading hierarchy and heading heuristics** — `hybrid_server.py:1064-1076`, `test_hybrid_server_ocr_options.py:500-537`, `DoclingSchemaTransformer.java:311-325`, `HeadingProcessor.java`, `TextNodeStatistics*`, `ModeWeightStatistics`.
  - Not proven: Docling's `section_header` carries a top-level `level` that is 1 unless the hierarchy stage runs (traced, `standard_pdf_pipeline.py:1047`); Eulen's `ParsedBlock` has no level field; the benefit needs a Docling run (blocked). The veraPDF font-size heuristics apply to veraPDF geometry, not Docling output.
- **R16. Cross-page table and list linking** — `TableBorderProcessor.checkNeighborTables` (`TableBorderProcessorTest.java:99-151`), `ListProcessor.checkNeighborLists`, `TableSerializer.java:51-56`. Applies to veraPDF border tables; Eulen's tables come from Docling and its chunks never span pages (`chunking.py`, ARCH §10.4).
- **R17. Header/footer detection and footnote handling** — `HeaderFooterProcessor.java`, `HeaderFooterProcessorTest.java`, `DoclingSchemaTransformer.java:263-266`.
  - Not proven: Eulen takes furniture from Docling labels (`structural._FURNITURE_LABELS`); a comparison needs a Docling run (blocked). Furniture discard is ARCH §10.3.1 `[DECIDED]`.
- **R18. OCR engine options (`--ocr-engine`, `--force-ocr`, `--psm`, `--ocr-lang`, `--no-ocr` warnings)** — `hybrid_server.py`, `test_hybrid_server_ocr_options.py`. Conflict: ARCH §32.12 outcome 2026-09-30, Azure AI Document Intelligence (`prebuilt-layout`) selected as the OCR engine after the §33.1 item 1 acceptance gate.
- **R19. Hybrid server as a component (`opendataloader-pdf-hybrid`, `/v1/convert/file`, health, chunking, retry)** — `hybrid_server.py`, `DoclingFastServerClient.java`, `HealthCheckTest`. Conflict: ARCH §32.12 (Docling called directly as a library; JVM layer ruled out); it wraps the same `DocumentConverter` Eulen already calls.
- **R20. ODL as a JVM / subprocess dependency (CLI, jar, Python and Node wrappers, MCP server, LangChain loader, examples)** — `python/opendataloader-pdf/*`, `node/opendataloader-pdf/*`, `python/opendataloader-pdf-mcp/*`, `examples/python/*`. Conflict: ARCH §32.12 `[DECIDED]` (Docling called directly; "every conversion spawns a JVM … no daemon mode"); §32.12 records ODL's published benchmark as rating Docling above its local mode (0.882 vs 0.831; tables 0.887 vs 0.489), a figure not re-measured here. The MCP server and LangChain loader are outside Eulen's ingestion scope.
- **R21. Benchmarks and quality thresholds** — `opendataloader-bench` / DP-Bench references (`.github/workflows/test-benchmark.yml`, `skills/odl-pdf/references/eval-metrics.md`). The benchmark repository is not among the sources and `tests/benchmark/` is absent from the clone: not executed. ARCH §33.1 item 1 (the Arabic acceptance gate) has run.
- **R22. Output renderers and options** — Markdown, HTML, text, JSON, annotated-PDF writers, image export / embedding, page separators, `--pages`, `--image-dir` (`MarkdownGenerator`, `HtmlGenerator`, `TextGenerator`, `PDFWriter`, serializers, `*IntegrationTest`s). No Eulen target: Eulen's contract is `ParsedDocument` / `corpus_chunks` (ARCH §10.4).
- **R23. veraPDF-geometry layout processors** — `ParagraphProcessor`, `ListProcessor`, `LevelProcessor`, `TextLineProcessor`, `SpecialTableProcessor` (Korean form rows), `TableStructureNormalizer`, `CaptionProcessor`, `ClusterTableProcessor`. Eulen's structure comes from the Docling layout model; no Eulen target.
- **R24. JVM resource handling** — `Issue408FileLockTest`, `Issue779ExtractionCloseTest`, `Issue783FailedExtractionCloseTest`, `AutoTaggingTemporaryFileTest`, `ImagesUtilsTest`, `StaticLayoutContainersTest`, `DocumentProcessorTempDirTest`. veraPDF temporary files, file handles and `BufferedImage` memory exist only in the JVM.
- **R25. Dependency pins** — `python/opendataloader-pdf/pyproject.toml`: `docling>=2.126.0`, `docling-parse>=7.22.2` (Eulen: `docling>=2.123`, `docling-parse>=7.16`; installed 2.123.1 and 7.16.0). The delta is recorded; no effect of it on Eulen was measured. Dropped under the proof rule.
- **R26. Commercial / enterprise material** — Hancom enterprise and open-core references in README and docs. No technical content to evaluate.
- **R27. Agent and release tooling** — `skills/*`, `.agents/skills/odl-fix`, `.github/workflows/*`, `scripts/*`, `build-scripts/*` (stale: reference paths absent from the tree), `verification/ci-verify.py`, issue/PR templates. ODL's own process; no Eulen target.

## 3. Coverage ledger

Classification: **F#** finding (section 1); **R#** rejected (section 2); **none** read, no Eulen target; **unverified** reason stated. Status "read" means read in full, line by line, in this evaluation. "Executed" means run in this environment.

### 3.1 ODL repository files (343 tracked files; the 26 under `samples/` are in 3.2)

Java: 101 files under `java/opendataloader-pdf-core/src/main`, 1 under `java/opendataloader-pdf-cli/src/main`, 71 test files (69 in core, 2 in cli; the support classes `ScannedPagePdf` and `TestSamples` included), all read.

| Path | Status | Classification |
|---|---|---|
| `.agents/skills/odl-fix/SKILL.md` | read (956 lines) | R1 (contradiction with executed default), R27 |
| `.editorconfig` | read | none |
| `.gitattributes` | read | none |
| `.github/CODEOWNERS` | read | R27 |
| `.github/ISSUE_TEMPLATE/bug_report.md` | read | R27 |
| `.github/ISSUE_TEMPLATE/config.yml` | read | R27 |
| `.github/ISSUE_TEMPLATE/feature_request.md` | read | R27 |
| `.github/ISSUE_TEMPLATE/question.md` | read | R27 |
| `.github/PULL_REQUEST_TEMPLATE.md` | read | R27 |
| `.github/SECURITY.md` | read | R27 |
| `.github/workflows/preflight.yml` | read | R27 |
| `.github/workflows/release.yml` | read | R27 |
| `.github/workflows/skill-drift-check.yml` | read | R27 |
| `.github/workflows/skill-smoke-test.yml` | read | R27 |
| `.github/workflows/snapshot.yml` | read | R27 |
| `.github/workflows/test-benchmark.yml` | read | R21, R27 |
| `.gitignore` | read | none |
| `AGENTS.md` | read | none |
| `CHANGELOG.md` | read | none |
| `CODE_OF_CONDUCT.md` | read | none |
| `CONTRIBUTING.md` | read | none |
| `LICENSE` | sha256 only (standard text) | licence facts (Basis) |
| `LICENSE_TEMPLATE/license.txt` | read | none |
| `NOTICE` | read | licence facts (Basis) |
| `README.md` | read | R1 (hidden-text claim), R20 |
| `SUPPORT.md` | read | none |
| `THIRD_PARTY/THIRD_PARTY_LICENSES.md` | read | licence facts (Basis) |
| `THIRD_PARTY/THIRD_PARTY_NOTICES.md` | read | licence facts (Basis) |
| `THIRD_PARTY/licenses/BSD-2-Clause.txt` | sha256 only (standard text) | unverified |
| `THIRD_PARTY/licenses/BSD-3-Clause.txt` | sha256 only (standard text) | unverified |
| `THIRD_PARTY/licenses/Blue-Oak-1.0.0.txt` | sha256 only (standard text) | unverified |
| `THIRD_PARTY/licenses/CDDL-1.1.txt` | sha256 only (standard text) | unverified |
| `THIRD_PARTY/licenses/EDL-1.0.txt` | sha256 only (standard text) | unverified |
| `THIRD_PARTY/licenses/EPL-1.0.txt` | sha256 only (standard text) | unverified |
| `THIRD_PARTY/licenses/EPL-2.0.txt` | sha256 only (standard text) | unverified |
| `THIRD_PARTY/licenses/ISC.txt` | sha256 only (standard text) | unverified |
| `THIRD_PARTY/licenses/LICENSE-JJ2000.txt` | sha256 only (standard text) | unverified |
| `THIRD_PARTY/licenses/MIT.txt` | sha256 only (standard text) | unverified |
| `THIRD_PARTY/licenses/MPL-2.0.txt` | sha256 only (standard text) | unverified |
| `THIRD_PARTY/licenses/PSF-2.0.txt` | sha256 only (standard text) | unverified |
| `THIRD_PARTY/licenses/Plexus Classworlds License.txt` | sha256 only (standard text) | unverified |
| `build-scripts/fetch_shaded_jar.py` | read | R27 |
| `build-scripts/set_version.py` | read | R27 |
| `docs/residual-review-findings/feat-configurable-hybrid-chunk-size.md` | read | none |
| `examples/python/batch/README.md` | read | R20 |
| `examples/python/batch/batch_processing.py` | read | R20 |
| `examples/python/batch/requirements.txt` | read | R20 |
| `examples/python/rag/README.md` | read | R20 |
| `examples/python/rag/basic_chunking.py` | read | R20 |
| `examples/python/rag/langchain_example.py` | read | R20 |
| `examples/python/rag/requirements.txt` | read | R20 |
| `java/.run/OpenDataLoaderCli.run.xml` | read | none |
| `java/checkstyle.xml` | read | none |
| `java/opendataloader-pdf-cli/pom.xml` | read | none |
| `java/opendataloader-pdf-cli/src/main/java/org/opendataloader/pdf/cli/CLIMain.java` | read | none (exit codes 0/1/2/3) |
| `java/opendataloader-pdf-cli/src/test/java/org/opendataloader/pdf/cli/CLIMainTest.java` | read | none; R9 |
| `java/opendataloader-pdf-cli/src/test/java/org/opendataloader/pdf/cli/FormatLogRegressionTest.java` | read | none |
| `java/opendataloader-pdf-core/pom.xml` | read | none |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/api/AutoTagger.java` | read | R6 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/api/Config.java` | read | none (option holder) |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/api/FilterConfig.java` | read | R1, R4 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/api/OpenDataLoaderPDF.java` | read | none (API entry) |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/api/OutputWriter.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/api/TaggingResult.java` | read | R6 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/api/cli/CLIOptions.java` | read | R1 (option surface), none |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/autotagging/ChunksWriter.java` | read | R6 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/autotagging/OperatorStreamKey.java` | read | R6 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/containers/StaticLayoutContainers.java` | read | F2 (per-page replacement ratio store), R24 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/entities/EnrichedImageChunk.java` | read | R13 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/entities/SemanticFootnote.java` | read | R17 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/entities/SemanticFormula.java` | read | R14 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/entities/SemanticPicture.java` | read | R13 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/exceptions/EncryptedTaggedPdfNotSupportedException.java` | read | R6 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/exceptions/InvalidPdfFileException.java` | read | none (Eulen sniff covers: empty.pdf, fake-jpg.pdf rejected) |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/exceptions/TempDirectoryNotWritableException.java` | read | R24 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/html/HtmlGenerator.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/html/HtmlGeneratorFactory.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/html/HtmlSyntax.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/hybrid/DoclingFastServerClient.java` | read | F1, R19 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/hybrid/DoclingSchemaTransformer.java` | read | R15, R17, F1 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/hybrid/ElementMetadata.java` | read | R19 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/hybrid/HybridClient.java` | read | F1, R19 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/hybrid/HybridClientFactory.java` | read | R19 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/hybrid/HybridConfig.java` | read | R19 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/hybrid/HybridSchemaTransformer.java` | read | R19 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/hybrid/TriageLogger.java` | read | R3 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/hybrid/TriageProcessor.java` | read | R3, F2 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/JsonName.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/JsonWriter.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/ObjectMapperHolder.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/CaptionSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/DoubleSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/FormulaSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/HeaderFooterSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/HeadingSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/ImageSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/LineChunkSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/ListItemSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/ListSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/ParagraphSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/PictureSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/SemanticTextNodeSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/SerializerUtil.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/TOCItemSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/TOCSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/TableCellSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/TableRowSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/TableSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/TextChunkSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/json/serializers/TextLineSerializer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/markdown/MarkdownGenerator.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/markdown/MarkdownGeneratorFactory.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/markdown/MarkdownHTMLGenerator.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/markdown/MarkdownSyntax.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/pdf/PDFLayer.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/pdf/PDFWriter.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/AbstractTableProcessor.java` | read | R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/AutoTaggingProcessor.java` | read | R6 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/CaptionProcessor.java` | read | R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/ClusterTableProcessor.java` | read | R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/ContentFilterProcessor.java` | read | R1, F2 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/DocumentProcessor.java` | read | R1 (hidden-text call site :413), F2, none |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/ExtractionResult.java` | read | R24 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/HeaderFooterProcessor.java` | read | R17 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/HeadingProcessor.java` | read | R15 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/HiddenTextProcessor.java` | read | R1 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/HybridDocumentProcessor.java` | read | F1 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/LevelProcessor.java` | read | R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/ListProcessor.java` | read | R16, R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/PDFStreamWriter.java` | read | R6 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/ParagraphProcessor.java` | read | R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/ProcessingResult.java` | read | none |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/SpecialTableProcessor.java` | read | R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/TableBorderProcessor.java` | read | R16, R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/TableOfContentsProcessor.java` | read | R23 (disabled at DocumentProcessor.java:450-459) |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/TableStructureNormalizer.java` | read | R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/TaggedDocumentProcessor.java` | read | R6 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/TextDecorationProcessor.java` | read | R5 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/TextLineProcessor.java` | read | R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/TextProcessor.java` | read | R1, R8, F2 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/processors/readingorder/XYCutPlusPlusSorter.java` | read | R2 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/text/TextGenerator.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/Base64ImageUtils.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/BulletedParagraphUtils.java` | read | R23 (label regexes: ASCII digits, Korean, Latin/CJK bullets; no Arabic-Indic digits) |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/ContentSanitizer.java` | read | R4 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/FileUtils.java` | read | none |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/GeneratorUtils.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/ImagesUtils.java` | read | R24, R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/ModeWeightStatistics.java` | read | R15 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/OutputType.java` | read | R22 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/SanitizationRule.java` | read | R4 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/TextNodeStatistics.java` | read | R15 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/TextNodeStatisticsConfig.java` | read | R15 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/TextNodeUtils.java` | read | R15 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/levels/LevelInfo.java` | read | R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/levels/LineArtBulletParagraphLevelInfo.java` | read | R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/levels/ListLevelInfo.java` | read | R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/levels/TableLevelInfo.java` | read | R23 |
| `java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/utils/levels/TextBulletParagraphLevelInfo.java` | read | R23 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/EmbedImagesIntegrationTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/HybridBackendFailureIntegrationTest.java` | read | F1 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/HybridScannedPageRoutingIntegrationTest.java` | read | R3 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/ImageDirIntegrationTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/IncludeHeaderFooterJsonIntegrationTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/IntegrationTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/PageSeparatorIntegrationTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/PagesOptionIntegrationTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/api/AutoTaggerTest.java` | read | R6 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/api/ConfigTest.java` | read | none |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/api/FilterConfigTest.java` | read | R1 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/api/cli/CLIOptionsContentSafetyTest.java` | read | R1, R4 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/api/cli/CLIOptionsTest.java` | read | none |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/containers/StaticLayoutContainersTest.java` | read | R24 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/entities/PictureDescriptionE2ETest.java` | read | R13 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/entities/SemanticPictureTest.java` | read | R13 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/html/HtmlGeneratorTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/hybrid/DoclingFastServerClientTest.java` | read | F1 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/hybrid/DoclingSchemaTransformerTest.java` | read | R15, R17 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/hybrid/ElementMetadataTest.java` | read | R19 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/hybrid/HealthCheckTest.java` | read | R19 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/hybrid/HybridClientFactoryTest.java` | read | R19 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/hybrid/HybridConfigTest.java` | read | R19 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/hybrid/ScannedPagePdf.java` | read | R3 (fixture generator) |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/hybrid/ScannedPageTriageIntegrationTest.java` | read | R3 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/hybrid/TriageLoggerTest.java` | read | R3 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/hybrid/TriageProcessorIntegrationTest.java` | read | R3 (not executed: tests/benchmark absent) |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/hybrid/TriageProcessorTest.java` | read | R3, F2 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/issues/Issue336UndersegmentedTableTest.java` | read | R23 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/issues/Issue408FileLockTest.java` | read | R24 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/issues/Issue779ExtractionCloseTest.java` | read | R24 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/issues/Issue783FailedExtractionCloseTest.java` | read | R24 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/json/serializers/ElementMetadataSerializerTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/json/serializers/ImageSerializerTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/json/serializers/LineArtSerializerTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/markdown/MarkdownGeneratorTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/markdown/MarkdownTableTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/AutoTaggingTemporaryFileTest.java` | read | R6 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/BackgroundFilterTest.java` | read | R1 context |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/CaptionPlacementTest.java` | read | R6 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/CaptionProcessorTest.java` | read | R23 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/CidFontDetectionTest.java` | read | F2 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/ContentFilterProcessorTest.java` | read | R1 context |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/DocumentProcessorBaseNameTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/DocumentProcessorMagicNumberTest.java` | read | none (Eulen sniff covers) |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/DocumentProcessorTempDirTest.java` | read | R24 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/HeaderFooterProcessorTest.java` | read | R17 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/HeadingProcessorTest.java` | read | R15 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/HybridDocumentProcessorTest.java` | read | F1 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/HybridReferenceTrailerTest.java` | read | R6 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/LevelProcessorTest.java` | read | R23 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/ListProcessorTest.java` | read | R16, R23 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/ParagraphProcessorTest.java` | read | R23 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/ParentTreeOrderTest.java` | read | R6 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/SpecialTableProcessorTest.java` | read | R23 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/StructTreeHybridPrecedenceTest.java` | read | R6 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/TableBorderProcessorTest.java` | read | R16, R23 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/TextDecorationProcessorTest.java` | read | R5 (executed) |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/TextLineProcessorTest.java` | read | R23 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/TextProcessorTest.java` | read | R1, F2 context |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/processors/readingorder/XYCutPlusPlusSorterTest.java` | read | R2 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/regression/ToUnicodeRegressionTest.java` | read | none (JVM) |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/testsupport/TestSamples.java` | read | R22 (test support) |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/utils/Base64ImageUtilsTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/utils/ContentSanitizerTest.java` | read | R4 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/utils/ImageFormatSupportTest.java` | read | R22 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/utils/ImagesUtilsTest.java` | read | R24 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/utils/ModeWeightStatisticsTest.java` | read | R15 |
| `java/opendataloader-pdf-core/src/test/java/org/opendataloader/pdf/utils/TextNodeStatisticsTest.java` | read | R15 |
| `java/pom.xml` | read | none (Java 11; verapdf 1.31.200) |
| `node/opendataloader-pdf/.gitignore` | read | R20 |
| `node/opendataloader-pdf/.npmrc` | read | R20 |
| `node/opendataloader-pdf/.prettierrc.json` | read | R20 |
| `node/opendataloader-pdf/eslint.config.js` | read | R20 |
| `node/opendataloader-pdf/package.json` | read | R20 |
| `node/opendataloader-pdf/pnpm-lock.yaml` | sha256 only (dd508ed3…c6) | unverified |
| `node/opendataloader-pdf/pnpm-workspace.yaml` | read | R20 |
| `node/opendataloader-pdf/scripts/setup.cjs` | read | R20 |
| `node/opendataloader-pdf/src/cli-options.generated.ts` | read | R20 |
| `node/opendataloader-pdf/src/cli.ts` | read | R20 |
| `node/opendataloader-pdf/src/convert-options.generated.ts` | read | R20 |
| `node/opendataloader-pdf/src/index.ts` | read | R20 |
| `node/opendataloader-pdf/test/convert-options.test.ts` | read | R20 |
| `node/opendataloader-pdf/test/convert.integration.test.ts` | read | R20 |
| `node/opendataloader-pdf/test/executeJar.unit.test.ts` | read | R20 |
| `node/opendataloader-pdf/test/run.integration.test.ts` | read | R20 |
| `node/opendataloader-pdf/test/streaming.integration.test.ts` | read | R20 |
| `node/opendataloader-pdf/tsconfig.json` | read | R20 |
| `node/opendataloader-pdf/tsup.config.ts` | read | R20 |
| `node/opendataloader-pdf/vitest.config.ts` | read | R20 |
| `options.json` | read | R1 (content-safety-off values), R22 |
| `package.json` | read | none |
| `python/opendataloader-pdf-mcp/README.md` | read | R20 |
| `python/opendataloader-pdf-mcp/pyproject.toml` | read | R20 |
| `python/opendataloader-pdf-mcp/src/opendataloader_pdf_mcp/__init__.py` | read | R20 |
| `python/opendataloader-pdf-mcp/src/opendataloader_pdf_mcp/server.py` | read | R20 |
| `python/opendataloader-pdf-mcp/tests/conftest.py` | read | none |
| `python/opendataloader-pdf-mcp/tests/test_convert_pdf.py` | read | R20 |
| `python/opendataloader-pdf-mcp/uv.lock` | sha256 only (710fd7ee…a4bc) | unverified |
| `python/opendataloader-pdf/.gitignore` | read | R20 |
| `python/opendataloader-pdf/hatch_build.py` | read | R20 |
| `python/opendataloader-pdf/pyproject.toml` | read | R25 |
| `python/opendataloader-pdf/src/opendataloader_pdf/__init__.py` | read | R20 |
| `python/opendataloader-pdf/src/opendataloader_pdf/__main__.py` | read | R20 |
| `python/opendataloader-pdf/src/opendataloader_pdf/cli_options_generated.py` | read | R20 |
| `python/opendataloader-pdf/src/opendataloader_pdf/convert_generated.py` | read | R20 |
| `python/opendataloader-pdf/src/opendataloader_pdf/hybrid_server.py` | read (1890 lines) | F1, F3, R7, R12–R15, R18, R19 |
| `python/opendataloader-pdf/src/opendataloader_pdf/runner.py` | read | R20 |
| `python/opendataloader-pdf/src/opendataloader_pdf/wrapper.py` | read | R20 |
| `python/opendataloader-pdf/tests/conftest.py` | read | none |
| `python/opendataloader-pdf/tests/test_cli_options.py` | read | none |
| `python/opendataloader-pdf/tests/test_convert_integration.py` | read | none |
| `python/opendataloader-pdf/tests/test_hybrid_server.py` | read | R19 |
| `python/opendataloader-pdf/tests/test_hybrid_server_failure_response.py` | read | R10 |
| `python/opendataloader-pdf/tests/test_hybrid_server_logging.py` | read | R11 (executed) |
| `python/opendataloader-pdf/tests/test_hybrid_server_nonblocking.py` | read | R19 |
| `python/opendataloader-pdf/tests/test_hybrid_server_ocr_options.py` | read | F3 (:478-497), R15, R18 |
| `python/opendataloader-pdf/tests/test_hybrid_server_partial_success.py` | read | F1 |
| `python/opendataloader-pdf/tests/test_hybrid_server_picture_description.py` | read | R13 |
| `python/opendataloader-pdf/tests/test_hybrid_server_unicode.py` | read | R7 |
| `python/opendataloader-pdf/tests/test_runner.py` | read | none |
| `python/opendataloader-pdf/uv.lock` | sha256 only (71edd0ea…a2c7b) | unverified |
| `schema.json` | read | R1 (`hidden text` field never emitted), R22 |
| `scripts/bench.sh` | read | R27 |
| `scripts/build-all.sh` | read | R27 |
| `scripts/build-java.sh` | read | R27 |
| `scripts/build-node.sh` | read | R27 |
| `scripts/build-python.sh` | read | R27 |
| `scripts/generate-options.mjs` | read | R27 |
| `scripts/generate-schema.mjs` | read | R27 |
| `scripts/open-version-bump-pr.sh` | read | R27 |
| `scripts/pin-maven.sh` | read | R27 |
| `scripts/preflight.sh` | read | R27 |
| `scripts/run-cli.sh` | read | R27 |
| `scripts/set-dev-version.sh` | read | R27 |
| `scripts/test-java.sh` | read | R27 |
| `scripts/test-node.sh` | read | R27 |
| `scripts/test-python.sh` | read | R27 |
| `scripts/utils.mjs` | read | R27 |
| `scripts/verify-python-sdist.sh` | read | R27 |
| `skills/README.md` | read | R27 |
| `skills/odl-pdf-maintenance/MAINTAINING.md` | read | R27 |
| `skills/odl-pdf-maintenance/README.md` | read | R27 |
| `skills/odl-pdf-maintenance/evals/evals.json` | read | R27 |
| `skills/odl-pdf-maintenance/sync-skill-refs.py` | read | R27 |
| `skills/odl-pdf/README.md` | read | R27 |
| `skills/odl-pdf/SKILL.md` | read | R27 |
| `skills/odl-pdf/references/eval-metrics.md` | read | R27 |
| `skills/odl-pdf/references/format-guide.md` | read | R27 |
| `skills/odl-pdf/references/hybrid-guide.md` | read | R27 |
| `skills/odl-pdf/references/installation-matrix.md` | read | R27 |
| `skills/odl-pdf/references/integration-examples.md` | read | R27 |
| `skills/odl-pdf/references/option-interactions.md` | read | R27 |
| `skills/odl-pdf/scripts/detect-env.sh` | read | R27 |
| `skills/odl-pdf/scripts/hybrid-health.sh` | read | R27 |
| `skills/odl-pdf/scripts/quick-eval.py` | read | R27 |
| `skills/odl-pdf/scripts/verify-json.py` | read | R27 |
| `verification/ci-verify.py` | read (1651 lines) | R1, R5, R27 |

### 3.2 Samples (26 files)

| File | sha256 | Status |
|---|---|---|
| `samples/pdf/safety-trigger.pdf` | `08cd3eaa2e4eaa0f1c7eb72b1e4f8f7e409e608e66b057cc7c94bd1279a8d1eb` | executed (jar default; Eulen text layer; contrast probe): R1 |
| `samples/pdf/invalid-chars.pdf` | `5e85cb65028fecf4b10d01a09ed25d9319bbcd8cf4a2848b8990d79d8bf2da01` | executed (Eulen): R8 |
| `samples/pdf/password-protected.pdf` | `ca4b20fc594c5bf01fb95515d89b3bdb35c141197a907ec76ada956b2d569127` | executed (Eulen): R9 |
| `samples/pdf/empty.pdf` | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` | executed (Eulen sniff rejects) |
| `samples/pdf/fake-jpg.pdf` | `d3f26c165daf3e599b5c6a6ebe899ae16c1420c7e9059a5a4fcc065b8e3906e0` | executed (Eulen sniff rejects) |
| `samples/pdf/chinese_scan.pdf` | `972b342ff5a87f3bf6e1a4df8a81168e56fb42f61128709f5eb9a5c04945ae3c` | executed (Eulen probe): R3 |
| `samples/pdf/strikethrough.pdf` | `3dbc24389ae42f0bef2f37dca8e26638a98c834252e97a57a99340be1b728593` | executed (jar; Eulen probe `born_digital=False`, 26 characters): R5 |
| `samples/pdf/1901.03003.pdf` | `691ad42cb91667e54639ddbb04f16a88b059d445c094d79d021ae6e450685558` | executed (`--sanitize`; contrast and prevalence probes; Type0 census): R1, R4, F2 |
| `samples/pdf/2408.02509v1.pdf` | `1f45f83e3eb33b441a63c483c3fa08ab4ec7296597dbb1a6a78859fb0ec01abe` | executed (contrast and prevalence probes; Type0 census) |
| `samples/pdf/pdfua-1-reference-suite-1-1/PDFUA-Ref-2-01_Magazine-danish.pdf` | `aef89af13c9c94fc4f4e1a8c5872450cc4c8fff7de544d8ada6a0912425aa434` | executed (31 contrast false positives) |
| `…/PDFUA-Ref-2-02_Invoice.pdf` | `fbae08464f192f532205833215505b78266e86df6283d9b0c439cb06927ce0b9` | executed (probes) |
| `…/PDFUA-Ref-2-03_AcademicAbstract.pdf` | `e61257d371261867926eb006f8895569a95fcfbcb93fca3be04b8b9187cb93a0` | executed (probes) |
| `…/PDFUA-Ref-2-04_Presentation.pdf` | `90acb829ca8bfa037796592539d15010e9099d1cd2622aac1fce7d9fd3ae7575` | executed (probes) |
| `…/PDFUA-Ref-2-05_BookChapter-german.pdf` | `fc525b8899da31779b6143c16053779cd560d4417018a901472de33c71252352` | executed (probes) |
| `…/PDFUA-Ref-2-06_Brochure.pdf` | `aefd5ab48a908b9996ffadcb14d8ff31a2c653657cbe011a46f4cf61396a589e` | executed (probes) |
| `…/PDFUA-Ref-2-08_BookChapter.pdf` | `2b958600daec79373736f413f2712fcd9c604de2c352cbc1ec9d67cc5d7932f1` | executed (254 contrast false positives) |
| `…/PDFUA-Ref-2-09_Scanned.pdf` | `bb46d5c723fe1427dd1bf92ccd8653f9a5cef4054f7d878168b99477fa3792ae` | executed (probes) |
| `…/PDFUA-Ref-2-10_Form.pdf` | `06d5cacd7c5ba9573a57c6d99d3f357ee14a24cff0c138036840fc44c6311806` | executed (probes) |
| `samples/pdf/lorem.pdf` | `082f9f8c800fda43b13d097ccf3a603e1f8048987fb497fd2be4cba6817001ee` | hash only; not executed |
| `samples/pdf/mixed/ok.pdf` | `b5854e09bcb1ca6a9dc24d4d449fd8fbaeebfcdbf02240c87bb1f47608414d2b` | hash only; not executed |
| `samples/pdf/sanitization-targets.pdf` | `d277ec083d8ab0e2af296aae4e65f61e8f77a9b510378f979d481dc5b677705f` | hash only; not executed |
| `samples/pdf/sanitize-target.pdf` | `b086b7c9bce08882eb576a492e17ebb0df62c78d82f6fbf1f1819826d91f75aa` | hash only; not executed |
| `samples/pdf/abcd.png`, `samples/pdf/mixed/note.png` | `4c4b6a3be1314ab86138bef4314dde022e600960d8689a2c8f8631802d20dab6` | hash only (same bytes); not executed |
| `samples/image/example_annotated_pdf.png` | `9222f9e23bdc5bddf384b13b3f81f19c5a9bf71d9f97c1f2618af379f1e82d17` | hash only; not executed |
| `samples/json/lorem.json` | `045420ac5cc4426593bb844d7575a2d5b6e1bc31c5d3d9c48eecfa55e27de658` | hash only; not executed |

### 3.3 Eulen units examined

| Unit | Status |
|---|---|
| `eulen/knowledge/ingestion/{structural,candidates,branch,quality,hardening,parsers,pipeline,chunking}.py`, `eulen/knowledge/geometry.py` | read |
| `eulen/knowledge/ingestion/{registry,runtime,sniff}.py` | read in the ranges cited in sections 1–2 (`registry.py:314-350`; `runtime.py:215-285`; `sniff.py:112-122`) and by search for the symbols cited |
| `eulen/knowledge/ingestion/{plain,ocr,transcribe,upload,batch}.py` | searched for the symbols cited (error-message construction, warnings consumers, empty-extraction handling); not read in full |
| `eulen/knowledge/external/{fetch,websearch,sanitize}.py` | searched for log fields and the hidden-content sanitiser; not read in full |
| `eulen/knowledge/ingestion/bakeoff.py` | read lines 949-964 |
| `eulen/observability/logging.py` | read lines 90-185; executed (R11) |
| `EULEN_BACKEND_ARCHITECTURE.md` §7.6, §7.7, §10.3.1–§10.3.4, §21.4, §21.6, §32.12, §32.81, §33 | read |
| `EULEN_BACKEND_ARCHITECTURE.md` §32.82 | read the decision's title and its effect as cited in §32.81 and §33.2 item 10 (web retrieval; no bearing on uploads) |
| `doc/repo-research/GROUP4_PDFCN_OPENDATALOADER.md` (2026-08-20 snapshot) | read |

### 3.4 Items not verified

| Item | Reason |
|---|---|
| `https://opendataloader.org/` content | unreachable (proxy 403 on CONNECT, ENOTFOUND) |
| Docling full `convert`, layout / table / OCR models, hybrid server runtime, picture description, formula enrichment, heading hierarchy, model warm-up cost | Hugging Face downloads blocked (403) |
| ODL benchmark data (`opendataloader-bench`, DP-Bench, `tests/benchmark/pdfs`) | not among the sources; `tests/benchmark/` absent from the clone |
| ODL 2.5.14-SNAPSHOT runtime behaviour | executed jar is 2.5.13 |
| Prevalence of undecodable CID fonts, render-mode-3 text and optional-content groups in Eulen uploads | no upload corpus available; measured only on the 11 sample documents |
| `pnpm-lock.yaml`, the two `uv.lock` files, licence texts, binary samples | not read line by line (hashes recorded) |

## 4. Disposition

Written after the findings were implemented on `fix/opendataloader-findings` (decisions taken with the evidence in each record; every behaviour below was reproduced on the real files first).

| Item | Outcome |
|---|---|
| F1 — failed Docling pages | Reproduced against the real pipeline (one stage made to raise; pages batched with the target are lost with it). Pages are named in `ParsedDocument.unread_pages`, read by OCR, or the file is refused with the pages named. §32.86 |
| F2 — CID font with no `/ToUnicode` | Reproduced with a Chrome-printed PDF, Latin and Arabic. A character in a Type0 font that maps to no Unicode counts toward the existing 0.3 replacement threshold. PDFium and `pypdf` decode it as wrongly as `docling-parse`. Correction to this document: the two OpenStax textbooks cited in `branch.py` carry `/ToUnicode` on all their composite fonts. §32.86 |
| F3 — 31 input formats | Reproduced; `allowed_formats` is PDF, DOCX, PPTX, and the ODT-in-DOCX package is refused. |
| R1 — hidden content | Founder decision: uploads keep it. All five kinds are in the layer handed to the parser and, since the text-layer reconciliation, in the chunks on every machine (the covered line reached them locally and not in CI because the layout model reads a filled shape as a picture); pinned by tests. §32.85, §32.91 |
| R12 — warm-up | Measured, no longer "not proven": 5.8 s first parse against 1.4 s, 59.9 s and 506 MB with an empty cache. Models fetched at build, loaded at worker start. §32.89 |
| R17 — footnotes | Footnotes were discarded by Eulen's own label set, not by §10.3.1. They are content. §32.87 |
| `bakeoff.py` truth | Reproduced: `pdfplumber` inverts an Arabic ranking. Arabic cases carry a transcription. §32.88 |
| `_page_geometry` | The premise holds: at all four rotations and with an inset `CropBox`, Docling's boxes land on PDFium's rendering within 0.002. Now pinned by a test, which fails if rotation is applied twice. |
| Found while closing it | Docling dropped every table cell (a `TableItem` has no `.text`) and, on a page with a filled shape behind its text, every line of the page; both are fixed and the second is the root cause of the covered-text inconsistency. An empty page had no record anywhere, so pages now have their own table. §32.91, §32.92 |
