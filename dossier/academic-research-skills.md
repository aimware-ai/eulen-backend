# Evaluation of `imbad0202/academic-research-skills` against Eulen

| Item | Value |
|---|---|
| Source | https://github.com/imbad0202/academic-research-skills |
| Source revision | `a3ef8c79d888b90aaaaecce7f42fbc3fd082d5ab` (2026-10-14T01:41:19+08:00), `git ls-files` = 2,845 tracked files, ~62 MB |
| Source licence | CC BY-NC 4.0 (`LICENSE` lines 3-4; `package.json` `"license": "CC-BY-NC-4.0"`) |
| Eulen revision | `origin/main` `6e97525fdd88f49730d69082d7fad23a363eec60` |
| Eulen declared runtime | Python 3.13 (`.python-version`; `pyproject.toml` `requires-python = ">=3.13,<3.14"`); `uv.lock`: pypdf 6.16.2, pypdfium2 5.13.0, weasyprint 69.0, rispy 0.10.0, bibtexparser 1.4.4, defusedxml 0.7.1 |
| Runtime used for execution | CPython 3.13.16; pypdf 6.16.2, pypdfium2 5.13.0, weasyprint 69.0, rispy 0.10.0, bibtexparser 1.4.4, defusedxml 0.7.1, reportlab (latest), pdf-inspector 0.2.6 |
| Live service verification | Not possible: the session egress proxy answered `CONNECT 403` for api.crossref.org, api.openalex.org, api.semanticscholar.org, export.arxiv.org, doaj.org and doi.org (proxy status log entry 2026-10-16T00:41:43Z for api.crossref.org). github.com, api.github.com and pypi.org were reachable. No inference-provider credential exists in the session environment, so no model behaviour could be executed. |
| Evidence base used for measurement | Eulen's committed frozen evaluation records: `eval/papers/free-stack-v2/calls-heldout.jsonl` (4,173 provider calls, 200 queries), `calls-confirm.jsonl`, `ranked-heldout.jsonl` (129 rows, 117 distinct queries), `grades-*.jsonl` (titles), `eval/papers/free-stack-raw-v1.jsonl` (200 rows, 790 works in the `before` arm) |

Classification rule applied to every item: a finding needs executed output, a benchmark, or a traced code path with file and line; items conflicting with an Eulen `[DECIDED]` item are rejected with the conflict stated; the source's licence (CC BY-NC 4.0, non-commercial) excludes adopting any of its files or text as is, so every adopted idea is a native rewrite.

---

## 1. Findings

### F1 — Per-record preprint labelling

| Field | Content |
|---|---|
| What is useful | Marking an individual record as originating from a preprint server, decided from a closed list of servers, instead of describing a whole result set with one string. |
| Where in the source | `scripts/contamination_signals.py:52-63` (`PREPRINT_VENUES`, ten servers: arXiv, bioRxiv, medRxiv, SSRN, Research Square, Preprints.org, ChemRxiv, EarthArXiv, OSF Preprints, TechRxiv); `:70-82` (`_POINTER_VENUE_HINTS`, URL-host hints); `:85` (`_infer_venue_from_pointer`); `:130-150` (`compute_preprint_signal`: true when year >= 2024 and the venue or source pointer resolves to a listed server). URL: https://github.com/imbad0202/academic-research-skills/blob/a3ef8c79d888b90aaaaecce7f42fbc3fd082d5ab/scripts/contamination_signals.py |
| Why | Every academic-rung passage Eulen shows the model carries the same disclosure string "peer-reviewed or preprint literature" (`eulen/knowledge/sources.py:102`), so within one answer a preprint passage and a peer-reviewed passage are labelled identically. Eulen's own rule is that the label tells the model what each passage is before it writes about it (`eulen/knowledge/sources.py:85-96`). |
| How | Source mechanism: membership of the record's venue or URL host in a closed list. Eulen records do not carry that data in usable form (proof 3), so the realisation keys on the identifiers Eulen already stores (`doi:` prefix of the preprint servers, `arxiv:` scheme key). The per-candidate override that carries a different disclosure already exists. |
| Proof 1 — prevalence in provider output | Procedure: for each query in `eval/papers/free-stack-v2/calls-heldout.jsonl` and `calls-confirm.jsonl`, take the distinct `works[].key` values over all providers and all recorded arms (`before`, `after`, `added-en`, `added-ar`, `english`); a key is preprint-identified when it starts `arxiv:` or `doi:10.48550/`, `doi:10.2139/`, `doi:10.36227/`, `doi:10.21203/`, `doi:10.20944/`, `doi:10.26434/`, `doi:10.31223/`, `doi:10.31219/`, or matches `doi:10.1101/YYYY.MM.DD.` (bioRxiv/medRxiv date form; the bare `10.1101/` prefix is shared with Cold Spring Harbor journals and was not used). Result — heldout English: 100 of 100 queries contain at least one, 1,201 of 20,302 (query, key) pairs (5.9%); heldout Arabic: 66 of 100 queries, 365 of 30,233 (1.2%); confirm English: 83 of 100 queries, 682 of 17,352 (3.9%); confirm Arabic: 69 of 100 queries, 421 of 31,341 (1.3%). |
| Proof 2 — prevalence in the final candidate lists | `eval/papers/free-stack-v2/ranked-heldout.jsonl`, `baseline` key lists (identical key set to `reranked`): 3,219 distinct (query, key) pairs; 32 preprint-identified (1.0%); 15 of 21 English queries (71%) and 0 of 96 Arabic queries contain at least one. |
| Proof 3 — the source's own detector on Eulen records | `eval/papers/free-stack-raw-v1.jsonl`, `before` arm: 790 works, all with `url` (748 of them `https://doi.org/` links), none with `year`, none with `venue`. The source's `_infer_venue_from_pointer` and `PREPRINT_VENUES` matched 0 works; the identifier rule matched 3 (1 of 100 queries). |
| Proof 4 — traced code path | `eulen/knowledge/external/academic.py:868-893` (`_rank` passes `self.kind.disclosure`, `:887`) → `eulen/knowledge/external/candidate_ranking.py:147-153` (`materialise_all(..., disclosure=disclosure)`, `:150`) → `eulen/knowledge/external/materialise.py:229` (`candidate.disclosure or disclosure`) → `eulen/knowledge/passages.py:254` (`({index}) {passage.disclosure} — ...`). The per-candidate field exists at `eulen/knowledge/external/materialise.py:103-117` and is currently set only by the rung-4 paper index (`eulen/knowledge/external/papers.py`, `ABSTRACT_DISCLOSURE`). |
| References | `EULEN_BACKEND_ARCHITECTURE.md:2164` (`[DECIDED]` §22.4: a non-academic source is never presented as an academic one — preprints are academic, so no conflict); `eulen/knowledge/external/providers/arxiv.py:14-18` (states the preprint caveat is carried by the set-level disclosure). |
| Exact target point | `eulen/knowledge/external/candidate_ranking.py:147-153` (candidates enter `materialise_all` with one disclosure); `eulen/knowledge/external/materialise.py:103-117, :229` (override field and its application); `eulen/knowledge/sources.py:99-106` (`_DISCLOSURE`). |
| Adoption type | Native rewrite (enhancement). No source code or text is used. |

### F2 — Refuse or flag a PDF that has non-whitespace bytes after its final `%%EOF`

| Field | Content |
|---|---|
| What is useful | A one-pass byte check that a PDF ends at its last `%%EOF`. A file truncated inside an incremental update still carries an older complete revision; PDF readers open that older revision without any warning. |
| Where in the source | `scripts/pdf_read_preflight.py:1086-1099` (comment and check: non-whitespace bytes after the last `%%EOF`, whitespace set per ISO 32000 §7.2.2 at `:1093`, recorded as a `trailing-data` warning and a veto of `PASS`); `:1283-1287` (veto applied at the verdict step); `docs/design/2026-07-20-512-pdf-read-preflight-spec.md`, paragraph "Trailing-data check". URL: https://github.com/imbad0202/academic-research-skills/blob/a3ef8c79d888b90aaaaecce7f42fbc3fd082d5ab/scripts/pdf_read_preflight.py |
| Why | Eulen validates a PDF upload by the `%PDF-` prefix only (`eulen/knowledge/ingestion/registry.py:323`), then reads it with pypdf and rebuilds a fresh single-revision file (`eulen/knowledge/ingestion/hardening.py:267-292`); every later stage (page count and billing bound `eulen/knowledge/ingestion/pipeline.py:310-313`, triage and extraction `:422`) works on the rebuilt file. No `%%EOF`, `startxref` or trailer check exists in `eulen/knowledge/ingestion/` (searched: only `decoders.py:134-135` writes them into a generated test PDF). |
| How | Find the last `%%EOF`; translate away the six PDF whitespace bytes from what follows; non-empty means the file does not end at a complete revision. |
| Proof 1 — executed on Eulen's pinned parser | CPython 3.13.16, pypdf 6.16.2. Built a 5-page PDF (reportlab), then added 3 pages with pypdf's incremental writer (8 pages, two `%%EOF`, 4,462 bytes). Intact two-revision file: 8 pages (markers P001-P008), 0 pypdf warnings, rebuilt through `PdfWriter.clone_document_from_reader` (the call at `hardening.py:290`) 8 pages, 0 non-whitespace bytes after the last `%%EOF`. Truncated 25%, 50%, 90% into the update: 5 pages (P001-P005), rebuilt 5 pages, 0 pypdf warnings in every case, non-whitespace bytes after the last `%%EOF` 286, 598, 1,067. |
| Proof 2 — the failure is silent only for this shape | Truncating a single-revision 12-page PDF at 75% raised `PdfStreamError: Stream has ended unexpectedly` (not silent); `/Startxref` pointed to a wrong offset produced 12 pages with 2 pypdf warnings. |
| Proof 3 — no false positives on available real files | 13 real PDFs available in the session (12 PDFs under the source's `examples/showcase/`, 1 LibreOffice test PDF): 0 non-whitespace bytes after the last `%%EOF` in all 13. |
| Proof 4 — the source tool's verdicts on the same files | Running `run_preflight` from the source on the truncated files returned `UNAVAILABLE` with a `trailing-data` warning (395, 789, 1,419 bytes counted by its own method). Run on the complete two-revision file it also returned `UNAVAILABLE` (its `xref-coverage` cross-check reported object 24 absent from the active xref chain); that cross-check is not part of this finding (see R9). |
| References | `eulen/knowledge/ingestion/pipeline.py:295-313` (`billing_bound` refuses an unreadable upload before any hold, via `sanitise_pdf`); `EULEN_BACKEND_ARCHITECTURE.md` §7.6 and §21.6 (upload safety). |
| Exact target point | `eulen/knowledge/ingestion/hardening.py:267-292` (`sanitise_pdf`, before `PdfReader` at `:284`; `SanitisationError` is the existing refusal type); upstream alternative: `eulen/knowledge/ingestion/registry.py:323` (PDF signature row). |
| Adoption type | Native rewrite (enhancement). No source code or text is used. |

---

## 2. Rejected

| ID | Item | Source location | Proof of rejection |
|---|---|---|---|
| R1 | Adopting the repository, its skills, scripts or prompts as is | `LICENSE:3-4` (CC BY-NC 4.0), `package.json` licence, `CITATION.cff` | Non-commercial licence; Eulen sells paid tiers through Stripe (`EULEN_BACKEND_ARCHITECTURE.md:182` `[DECIDED]` §4.9.4, `:1946`). No file or text may be used as is; ideas only. |
| R2 | Record de-duplication with identifier-conflict veto, 25-character title floor, +-1 year | `sr-screener/scripts/prepare_records.py:100-170`; `sr-screener/scripts/srlib.py:698-812` | Conflicts with `[DECIDED]` reference-import rule "deduplicated by DOI, then by normalised title+year" (`EULEN_BACKEND_ARCHITECTURE.md:1476`): the veto and the floor change when title+year applies. Gain measured on Eulen's final candidate lists (`ranked-heldout.jsonl` `baseline`, 3,219 pairs; source `srlib.norm_title` executed): 34 same-title duplicate slots; the source rule would merge 11 (0.34% of slots), vetoes 22 (conflicting DOIs) and 1 (title < 25 characters); year not present in these records so the +-1 clause was not applied. |
| R3 | Title-similarity and exact-title identity gate, generic-title set, CJK title normalisation | `scripts/_text_similarity.py:1-311` (read in full); `docs/design/2026-06-13-431-title-match-hardening-spec.md` (outline) | Same `[DECIDED]` conflict as R2 (`EULEN_BACKEND_ARCHITECTURE.md:1476`). Executed on Arabic titles (Python 3.13.16): `exact_normalized_title` returned False for titles differing only by a kasra, an Arabic comma, an alef-hamza variant or a tatweel (similarity 0.982, 0.982, 0.929, 0.977); the normaliser strips only ASCII punctuation (`string.punctuation`) and has Chinese-specific handling only, which conflicts with `[DECIDED]` §22.1 equal-language standard (`EULEN_BACKEND_ARCHITECTURE.md:2126`). |
| R4 | Retraction-status resolver: reinstatement, resolver disagreement ("disputed"), 30-day cache | `scripts/retraction_status.py:1-484` (read in full); `docs/design/2026-08-08-651-retraction-status-spec.md` (outline) | The decided mechanism is Crossref/Retraction Watch exclusion (`EULEN_BACKEND_ARCHITECTURE.md:2578` `[DECIDED]` blueprint §12.7; §32.40 at `:2890`); the source's two-resolver reconciliation (`retraction_status.py:218-224`) changes it. Its event table lists `expression_of_concern` and `correction` (`:28-36`) but `_crossref_events` keeps only retraction and reinstatement (`:114`). Crossref and OpenAlex responses could not be fetched (egress `CONNECT 403`), so reinstatement and disagreement frequency is unmeasured. |
| R5 | Tortured-phrase screening | `scripts/tortured_phrase_screening.py:1-3502` (lines 1-120 read), `scripts/fixtures/tortured_phrase_screening/snapshot.json` (read in full), `docs/design/2026-08-10-660-tortured-phrase-screening-spec.md`, `shared/bibliographic_integrity_signals.md:63, 74` | The repository ships no phrase list: the only snapshot is `ars-synthetic-conformance-2026-08-10`, 17 synthetic rules ("luminous turnip", "velvet algorithm" ...); `shared/bibliographic_integrity_signals.md` states "ARS ships no native PPS parser/importer, fetch path, or redistributed PPS list content" and the layer is `HEURISTIC-ADVISORY` / `evaluation_status: UNMEASURED`. Nothing measurable against Eulen's records exists. |
| R6 | Uncited-assertion detector | `scripts/uncited_assertion_detector.py:1-254` (read in full); lexicons `scripts/_claim_audit_constants.py` | Executed (Python 3.13.16): English "Studies showed that most students improved by 45%." → triggers `showed`, `most`, `45%`; Arabic equivalents → only the digit token fires (`45%`, `٤٥`) and "أثبتت التجارب أن عدة عوامل تؤثر في الأداء" → no trigger. Conflicts with `[DECIDED]` §22.1 (`EULEN_BACKEND_ARCHITECTURE.md:2126`). Eulen also sanctions uncited claims after a failed verification (`eulen/knowledge/citations.py`, `CORRECTIVE_INSTRUCTION`). |
| R7 | Acronym check (undefined / defined-after-use / defined-again) | `scripts/check_acronyms.py:1-1081` (lines 1-80 read; CLI executed) | Executed with `--lang en`: English definition "randomized controlled trial (RCT)" accepted; the Arabic definition "تجربة عشوائية مضبوطة (RCT)" is reported as "Not checked: the initials before its parentheses do not spell it". Supported languages are `en` and `zh-TW` (CLI choices). Conflicts with `[DECIDED]` §22.1 (`EULEN_BACKEND_ARCHITECTURE.md:2126`). Writer has no lint surface in the architecture (`EULEN_BACKEND_ARCHITECTURE.md` §16.2). |
| R8 | Numeric/citation token-conservation audit for revisions | `scripts/check_revision_token_conservation.py:1-263` (read in full) | No Eulen code path produces an assistant revision: `eulen/workspace/writer_router.py:142` writes `origin=RevisionOrigin.USER`; `RevisionOrigin.ASSISTANT` (`eulen/workspace/models.py:346`) has no producer. Compaction summaries (`eulen/chat/compaction.py`) are cached derived data with no recorded outputs in the repository. No model output exists to measure against, and no inference credential exists in the session. **Reconciled 2026-10-18: true at the evaluated revision, false of `main`; see §2.1.** |
| R9 | PDF page-count triple agreement and xref-coverage cross-check | `scripts/pdf_read_preflight.py:1026-1060, 1160-1280` | Executed on pypdf 6.16.2: root `/Count` set to 5 and to 99 on a 12-page file → `len(reader.pages)` = 12 = pages iterated, 0 warnings (pypdf follows the `/Kids` walk, not `/Count`); only a hand-trimmed `/Kids` array (8 of 12) makes declared and enumerated counts differ, and no page is recoverable by either reader. The source tool returned `FAIL` for both hand-made shapes. Its `xref-coverage` check returned `UNAVAILABLE` for a complete two-revision file written by pypdf's incremental writer (false positive on a valid file). No occurrence evidence of either shape in any Eulen record. |
| R10 | `pdf-inspector==0.2.6` (MIT; PyPI package optional in the source) as a PDF reader/classifier | `requirements-pdf-content-classifier.txt`; `scripts/pdf_content_classifier_worker.py:1-60` | Executed (Python 3.13.16) on an Arabic PDF rendered by WeasyPrint 69.0 (5 lines, 54 words): pdf-inspector `extract_text_bytes` returned the Arabic characters in reverse order (`يساردلا ررقملل ...`), 0 of 5 lines in order, 11 of 54 words present; pypdfium2 5.13.0: 0 of 5 lines in order (word order reversed), 44 of 54 words; pypdf 6.16.2: 3 of 5 lines in order, 48 of 54 words. This reproduces the dual-reader design documented in `eulen/knowledge/external/pdf.py:1-30`. Its `classify_pdf_bytes` labelled the page `text_based`; Eulen's born-digital triage has five signals including Arabic glyph coverage and published precision/recall (`eulen/knowledge/ingestion/branch.py:1-50`). |
| R11 | Claim-faithfulness audit (LLM judge fetching the cited source per anchor) | `academic-pipeline/agents/claim_ref_alignment_audit_agent.md`; `scripts/claim_audit_pipeline.py`, `claim_audit_finalizer.py`, `claim_audit_calibration.py`; `README.md:33` | The source states its shipped test drives the runner "with a stub judge that returns the gold labels ... no live-judge calibration result is recorded yet". No measured benefit exists. Eulen checks quotation and page in code (`eulen/knowledge/citations.py:verify`) and measures answer faithfulness in Tier 2 (`EULEN_BACKEND_ARCHITECTURE.md:1089-1127`, §10.13). |
| R12 | Search stopping rules by narrative coverage audit | `academic-paper/agents/literature_strategist_agent.md:486-498` | Eulen computes the stop signal without a model call (`EULEN_BACKEND_ARCHITECTURE.md:1274`, §12.3; `eulen/agent/stopcondition.py:1-30`) and the rule is a model-executed audit; the source records no measurement of it (searched `evals/`, `tests/`, `plugin-evals*` for stopping/saturation: only qualitative-sampling mentions in reviewer run outputs). |
| R13 | Socratic mentor mode, adjacent-framing probe, wording-pattern advisory | `deep-research/agents/socratic_mentor_agent.md`, `academic-paper/agents/socratic_mentor_agent.md`, `docs/design/2026-06-18-socratic-adjacent-framing-probe-spec.md`, `evals/heldout/rq_framing_offlist/README.md` | Behaviour is model output; none can be executed here. The only measured Socratic artifact (`rq_framing_offlist`, `audits/rq-advisory-heldout-measurement-2026-07-11.md`) measures a detector of AI-typical research-question phrasing, English-only, not tutoring outcome. Eulen recurring approaches are Skills (`EULEN_BACKEND_ARCHITECTURE.md:1428-1434`, `[DECIDED]` §15.1) and a new named mode would add to the modes the product avoids (`EULEN_UX_BLUEPRINT.md:511, 546`). |
| R14 | Devil's-advocate pass, multi-reviewer panel, cross-model verification, role-topology study | `deep-research/agents/devils_advocate_agent.md`, `academic-paper-reviewer/agents/devils_advocate_reviewer_agent.md`, `shared/cross_model_verification.md`, `scripts/cross_model_codex_transport.py`, `evals/heldout/role_topology_utility/README.md` | Council already is independent takes, cross-review and synthesis (`EULEN_BACKEND_ARCHITECTURE.md:1315-1326`). Different models conflict with `[DECIDED]` §13.2 "the same committed base model ... never different models" (`:1318`) and `[DECIDED]` "one model, no selector" (`:75`). `role_topology_utility/README.md`: "No subject, expert, adjudicator, model, API, tool, or measurement run exists." |
| R15 | Model tiering (`economy` / `quality-boost`) | `shared/model_tiering.md:1-60` (read), `scripts/check_model_tiering.py`, `scripts/model_tiering_manifest.json` | Routes work to different model tiers; conflicts with `[DECIDED]` "one model, no selector" (`EULEN_BACKEND_ARCHITECTURE.md:75`). The source's cited result ("~90% of frontier-solo quality at ~34% of token cost") is attributed to ML-tuning tasks in the file itself. |
| R16 | Evidence pyramid grading and predatory-journal red-flag checklist | `deep-research/references/source_quality_hierarchy.md` (read in full), `deep-research/agents/source_verification_agent.md` (read in full) | LLM-applied rubric; no executable component. Its verification resources are Beall's List (unofficial) and Cabell's (subscription); Eulen's credibility module records that no free predatory-journal blocklist exists and builds free signals instead (`eulen/knowledge/external/credibility.py:1-12`). |
| R17 | Citation-existence verification stack: Crossref/OpenAlex/Semantic Scholar/arXiv clients, SQLite cache, 3-class reducer, gate | `scripts/crossref_client.py` (read in full), `openalex_client.py`, `semantic_scholar_client.py`, `arxiv_client.py`, `chinese_literature_client.py`, `verification_cache.py` (lines 1-170 read), `citation_verification_summary.py` (read in full), `verification_gate/__init__.py` | The clients are blocking `urllib` with a fixed 2-second sleep on HTTP 429 (`crossref_client.py` `_get`); Eulen's providers are asynchronous behind a shared pacer (`eulen/knowledge/external/pacing.py`, `throttle.py`) and the credibility cache is a shared database table (`eulen/knowledge/external/credibility.py` `CredibilityStore`). Eulen's answer citations are verified as literal substrings of stored chunks (`eulen/knowledge/citations.py`), a stronger check than existence. Live API behaviour not verifiable (egress denied). |
| R18 | RIS / MEDLINE (`.nbib`) / Web of Science parsers; DOI recovery from `M3`/`UR` | `sr-screener/scripts/srlib.py:431-640, 751-805`; `scripts/adapters/*` | `.nbib` and Web of Science text are not among the decided import formats ("EndNote via file import ... `.ris`/`.bib`/`.xml`", `EULEN_BACKEND_ARCHITECTURE.md:1476`, §32.53 at `:2969`); Eulen parses RIS and BibTeX with maintained libraries (`eulen/workspace/reference_manager/file_import.py:27-30`, `rispy`, `bibtexparser`). No export-format occurrence data exists in the source (`M3`-as-DOI appears only as code). |
| R19 | Systematic-review screening, PRISMA, meta-analysis, risk-of-bias | `sr-screener/**`, `deep-research/agents/meta_analysis_agent.md`, `risk_of_bias_agent.md`, `deep-research/templates/prisma_*` | Conflicts with the stated non-goal "Not a systematic-review or professional-research tool — no PRISMA workflows" (`EULEN_UX_BLUEPRINT.md:75-77`). |
| R20 | Evidence-row contract and inert Markdown rendering | `scripts/evidence_rows.py`, `shared/references/evidence_row_protocol.md`, `requirements-dev.txt` (markdown-it-py/linkify floors) | Eulen parses model Markdown with markdown-it-py into typed blocks and HTML-escapes every text run on export (`eulen/workspace/export/message_content.py:8, :36`; `eulen/workspace/export/pdf_export.py:115-245`); no raw HTML path exists to render inertly. |
| R21 | Eval harness: gold-set runner, ranking-lift gate, absolute-threshold gate, held-out measurement envelope, sealed preregistration lifecycle | `scripts/run_evals.py`, `check_ranking_lift.py`, `_eval_threshold_gate.py`, `check_heldout_measurement_report.py`, `evals/heldout/MEASUREMENT_CONTRACT.md` (lines 1-40 read) | Eulen has a two-tier harness with merge-blocking deterministic tier and gold set (`EULEN_BACKEND_ARCHITECTURE.md:1089-1127`, §10.13), preregistered studies (`eval/papers/*PREREGISTRATION.md`) and a fingerprinted manifest (`eval/papers/free-stack-v2/MANIFEST.json`). |
| R22 | Instruction/data boundary lint, indirect prompt-injection probe | `scripts/check_instruction_data_boundary.py`, `scripts/run_indirect_prompt_injection_*.py`, `docs/design/2026-06-07-272-instruction-data-boundary-design.md`, `evals/heldout/indirect_prompt_injection_behavior/` | Probe is "offline-only"; "No subject, expert, adjudicator, model ... run exists" for the suite family; no measured result. Eulen's layered defence (trust separation, single sanitising choke point with hidden-content, Unicode and SSRF stages, defanging, citation check) is specified in `EULEN_BACKEND_ARCHITECTURE.md:2067-2106` and measured on 294 pages (`eulen/knowledge/external/sanitize.py:1-60`). |
| R23 | Claude Code plugin, slash commands, write-scope PreToolUse hook, Pi wrapper | `.claude-plugin/**`, `commands/**`, `hooks/**`, `scripts/ars_write_scope_guard.py`, `pi/**` | Developer-harness artefacts, not product behaviour; Eulen's `.gitignore:6` excludes `.claude/`. No optimisation, UX or feature of the Eulen product results. |
| R24 | Run ledger / handoff integrity across context compaction | `scripts/run_ledger.py`, `docs/design/2026-09-23-887-handoff-integrity-design.md` (lines 1-140 read) | Addresses orchestration state held in a model conversation. Eulen holds run state in database rows (`eulen/agent/models.py` `DeepResearchRun`: status, plan, batches_completed, stop_reason) and compaction output is derived, re-computable data (`eulen/chat/compaction.py:1-40`). |
| R25 | Mid-conversation reinforcement table | `academic-pipeline/references/reinforcement_content.md` (read in full) | Content is stage-specific rules of the source pipeline; no mechanism or measurement beyond the table. |
| R26 | Claim-strength ladder, protected hedging phrases, collaboration-depth observer | `shared/references/claim_strength_ladder.md` (read in full), `shared/references/protected_hedging_phrases.md`, `shared/collaboration_depth_rubric.md` | The ladder is `LLM-ADVISORY` / `UNMEASURED` in the source; its one measurement is 2 of 8 drift on a single model ("Model- and time-specific; re-run, don't reuse"). Lexicons are English. |
| R27 | Output-language-pair contract | `shared/output_language_pair.md` (read in full) | Registry holds one entry (`zh-tw-en`); Eulen resolves language by `users.preferred_language` (`EULEN_BACKEND_ARCHITECTURE.md` §22.1, `[DECIDED]`). |
| R28 | Manuscript-writing, formatting, style-calibration and abstract agents | `academic-paper/**` | Conflicts with the stated non-goal "Not a plagiarism-writing shortcut — the Writer surface drafts *with* the student" (`EULEN_UX_BLUEPRINT.md:78-80`); no Arabic-language handling in the repository: the seven files that contain "Arabic" refer to Arabic numerals, the Arabic comma U+060C, a language-code table row (`srlib.py` `LANG`), a saved web page's UI string table, or match inside one PDF. |
| R29 | DOI normalisation / validity regex of the sr-screener | `sr-screener/scripts/srlib.py:698-703` | Measured on provider output (`calls-heldout.jsonl`, `calls-confirm.jsonl`): 10 of 67,749 distinct `doi:` keys (0.015%) fail the source regex (`^10\.\d{4,9}/\S+$`); 55 end in punctuation. Gain negligible. |
| R30 | Peer-review simulation, editorial synthesis, IRB / human-subjects, preregistration, EQUATOR, journal submission, AI-disclosure policy database | `academic-paper-reviewer/**`, `deep-research/references/irb_decision_tree.md`, `ethics_checklist.md`, `equator_reporting_guidelines.md`, `preregistration_guide.md`, `academic-paper/references/venue_disclosure_policies.md`, `shared/references/human_subjects_authority_protocol.md` | Journal-submission workflow; not an Eulen surface (`EULEN_UX_BLUEPRINT.md` §1.4). |
| R31 | Drift/consistency lints of the source's own documents, contracts and CI | `scripts/check_*.py` (111 files), `.github/workflows/*.yml`, `tools/release-discipline/**` | Operate on the source's documents and contracts; not an optimisation, UX improvement or feature of the Eulen product. |

### 2.1 Reconciliation with Eulen `main` (added 2026-10-18)

Sections 1 to 3 record the evaluation as it stood at Eulen `origin/main` `6e97525` (2026-10-13) and are left as written: a rejection that was right at that revision stays recorded as right at that revision. This section records where `main` has since moved, or where a later measurement changes what a row says, with the evidence for each. It decides nothing; a rejection is reopened only by a founder.

| Row | What the evaluation said | What is true now | Evidence |
|---|---|---|---|
| R8 | "No Eulen code path produces an assistant revision: `writer_router.py:142` writes `origin=RevisionOrigin.USER`; `RevisionOrigin.ASSISTANT` has no producer." | **True at `6e97525`, false of `main`.** `eulen/workspace/drafting.py` did not exist at `6e97525` (`git cat-file -e 6e97525:eulen/workspace/drafting.py` fails) and was added by `cea801e` (2026-10-13, the same day). `drafting.draft_document` writes `origin=RevisionOrigin.ASSISTANT` (`drafting.py:228`) behind `POST /v1/documents/{id}/drafts` (`writer_router.py`, `draft_into_document`). `PATCH` and revert record `USER` by documented design (`writer.py` `revert_to`). The rejection's second premise is unchanged: no model output from the producer was available to measure a token-conservation audit against, and no inference credential existed in the evaluation session. **Decided by the founders on 2026-10-18: defer to real data.** R8 stays rejected for now. The trigger is the first time production holds real `origin = 'assistant'` revisions in `document_revisions`: run the source's idea there as a read-only measurement (the numbers and citation anchors in the changed region against the prior revision, split by whether the request asked to change them), with no new inference spend and no product change, and bring the measured drift rate back for a build decision. Nothing is built or spent before then; a paid synthetic sample and an unmeasured check were both considered and not chosen. | `tests/eulen/workspace/test_drafting_routes.py` asserts the revision history reads `["user", "assistant"]`; CI run 39089946639 passed it. |
| F1 | Per-record preprint labelling, realised through the identifiers Eulen stores. | Implemented, then completed. `b2828f9` labels a passage as it is retrieved; `523d7ad` stores the decision on the document (`corpus_documents.preprint`, migration 0042, with a backfill) so a preprint saved to the Library is described as one when the personal-material rung serves it back. With the evaluation's own list (arXiv, SSRN, Research Square, Preprints.org, ChemRxiv, EarthArXiv, OSF Preprints, TechRxiv, bioRxiv/medRxiv by dated DOI) the rule reproduces Proof 1 and Proof 2 exactly: 1,201 of 20,302, 365 of 30,233, 682 of 17,352, 421 of 31,341 and 32 of 3,219. The list was then widened on measurement (2026-10-18), because it covered about 76% of OpenAlex's 3.99 million DOI-bearing preprints and bioRxiv/medRxiv now register under `10.64898/`: ten prefixes added (openRxiv, PsyArXiv, SocArXiv, EdArXiv, engrXiv, AfricArXiv, MetaArXiv, LawArXiv, two Center for Open Science services, Authorea), each 99-100% `posted-content`/`preprint` at Crossref, and the pre-2019 six-digit bioRxiv DOIs (30 of 30 sampled are `posted-content`/`preprint`). Coverage is now about 81%. On the same records the widened rule gives 1,246 of 20,302, 500 of 30,233, 725 of 17,352, 459 of 31,341 and 41 of 3,219. The remainder sits under prefixes that are mostly not preprints (Zenodo 9.5%, OSF project DOIs 71%, Qeios, eLife, figshare), which the rule deliberately leaves with the generic label. | `tests/eulen/knowledge/external/test_preprints.py`, `test_materialise.py`, `tests/eulen/knowledge/test_library.py`, `tests/eulen/data/test_migrations.py`. |
| F2 | Refuse or flag non-whitespace bytes after the final `%%EOF`. | Implemented as a refusal of the shape a cut leaves (an object header, or one begun, after the last `%%EOF`), not of every trailing byte, per the founders' ruling (`ad258c4`, `0fbcd6d`). Measured at every byte of three kinds of update: the only cut accepted while the update is missing is the one exactly at the end of the previous revision, which is byte for byte a complete earlier revision. Padding, a text banner and a ZIP tail still read every page and are not refused. Single-revision files never read as partial: at about 2,350 cut points through 11 real PDFs the reader either raised or returned every page. Proof 3 extends from 13 to 33 real PDFs, none with anything but white space after its last `%%EOF`. | `tests/eulen/knowledge/ingestion/test_pdf_revisions.py`. |
| R2, R3 | Title+year dedup with an identifier-conflict veto conflicts with the `[DECIDED]` reference-import rule. | The founders ruled (2026-10-18) that where both records carry a DOI and differ they are two works, that a missing title is not a key, and that the title+year fallback needs a shared author family name when both sides list authors. The `[DECIDED]` sentence is read as "title+year where the DOI cannot decide"; the source's 25-character floor and +-1 year clause were not adopted (a floor would stop "Hamlet, 1603" deduplicating, and the family-name rule is script-neutral, which R3's Arabic findings required). In Eulen's raw records 16 of 1,294 distinct DOIs share a normalised title with another DOI, including Shannon's 1948 Parts I and II. | `5de07e9`; `tests/eulen/workspace/reference_manager/test_service.py`, `test_dedup_rule.py`. |
| R4 | Crossref and OpenAlex "could not be fetched (egress `CONNECT 403`)", so reinstatement and disagreement frequency was unmeasured. | Both are reachable from a developer machine and were measured on 2026-10-18. Crossref returns 0 works for `update-type:reinstatement`, so its feed cannot report a reversal. Of 25 sampled OpenAlex `is_retracted` works, 14 carry a Crossref `updated-by: retraction`, 9 are themselves retraction notices and 2 have no Crossref retraction. The source's two-resolver reconciliation was still not adopted as such, but the first design of the verification pass (clear a flag when Crossref lists no retraction) was overturned by a larger measurement the same day: of 300 abstract-bearing works OpenAlex flags, 153 (51%) Crossref also lists, 110 (37%) are retraction notices OpenAlex itself types `retraction`, and 30 (10%) are plainly retracted (IEEE papers whose title begins "Retracted:") with no update relation at Crossref, so Crossref's silence is not evidence. The decided mechanism (§32.40) now gains a verification pass that clears a flag only when every source that holds a view on the work (Crossref and OpenAlex, or OpenAlex alone for a flag with no DOI) now says it is not retracted. OpenAlex's own `type: preprint` was found unreliable for `10.1101/` (it types Cold Spring Harbor journal articles as preprints; Crossref says `journal-article`). | `927551a`; `tests/eulen/knowledge/external/test_jobs.py`. |
| R18 | RIS `UR`/`M3` DOI recovery is not among the decided import formats and has no occurrence data. | The formats are unchanged, but the defect it describes was reproduced in Eulen's own parser: `rispy` files `UR` under `urls` and `M3` under `type_of_work`, neither reaching `ImportedEntry.doi`. Fixed for RIS, BibTeX `url` and EndNote URL fields; a value that is not a DOI is no longer taken for one. | `5de07e9`; `tests/eulen/workspace/reference_manager/test_file_import.py`. |
| R29 | DOI regex of the source: gain negligible (10 of 67,749 keys fail it). | Eulen's own canonicaliser, not the source's regex, was the defect. Over all 71,438 distinct DOI values in `eval/`, the old and new forms differ for exactly three scheme-less `doi.org/…` links; six registered DOIs contain a space, which the DOI syntax allows, so no stricter shape is imposed. | `9d54df3`; `tests/eulen/knowledge/external/test_credibility.py`. |

---

## 3. Coverage ledger

### 3.1 Methods

| Code | Method | Applied to |
|---|---|---|
| M1 | `git ls-files` inventory of the source revision | all 2,845 tracked files |
| M2 | Structural pass: `ast.parse` for `.py` (0 failures); heading extraction for `.md`; parse and top-level keys for `.json` / `.yaml`; per-line parse for `.jsonl` (0 invalid lines); page count by pypdf for `.pdf`; line count and first line for other types | all 2,845 files (3 files fail JSON parse: `evals/heldout/reviewer_calibration/runs/raw/contamination_probe/probe_CU5EHe1KUt.json`, `probe_TIDaHgj0Yj.json`, `probe_UbWy2QVmke.json`, zero-length) |
| M3 | Function/class index with first docstring line | all 469 `.py` files, 13,417 definitions (3,757 outside tests); name search for dedup, similarity, normalise, backoff, throttle, cache, lock, hash, language, fusion, retraction, DOI, BibTeX, RIS, citation, coverage, saturation, budget |
| M4 | Keyword sweep over every tracked text file (`.md .py .json .yaml .yml .jsonl .txt .toml .sh .js .mjs .jq .tex .bib .xml .html .cff .log`) for 18 topic groups (Arabic/RTL, Unicode normalisation, quiz/flashcard, student/tutor, reference managers, prompt/KV cache, embedding/rerank, OCR, rate limit/backoff, retraction, preprint, deduplication, injection, cost/budget, compaction/memory, streaming, council/debate, fabricated citation); every hit file is inside a classified row below | all files |
| M5 | Full read of the logic | listed per row as "READ IN FULL" |
| M6 | Partial read | listed per row as "READ PARTIALLY" with line ranges |
| M7 | Execution on Eulen's runtime (Python 3.13.16) of source code and of Eulen's pinned dependencies against Eulen's frozen records | `contamination_signals`, `pdf_read_preflight`, `uncited_assertion_detector`, `check_acronyms`, `_text_similarity`, `srlib`, `pdf-inspector`, pypdf, pypdfium2, WeasyPrint, rispy |
| M8 | Source test suite executed on CPython 3.13.16 (`pytest scripts tests`, dependencies from `requirements-dev.txt`, `pytest-xdist -n 4`) | `scripts/`, `tests/` |

Rows classified without M5/M6 were classified from M2/M3/M4 evidence (headings, docstrings, definition names, keyword hits) and the directory's declared purpose; they carry no claim of line-by-line reading.

### 3.2 Source test run (M8)

`pytest scripts tests -n 4 -rf` on CPython 3.13.16 against the source revision: 10,383 passed, 1 failed, 2 skipped, 492 subtests passed (832.53 s). The failure is `scripts/test_cross_model_codex_transport.py::test_forced_cleanup_reaps_parent_and_process_group_descendant` (`Failed: DID NOT RAISE ProcessLookupError`, line 770, a process-group reaping assertion); the same test failed in an earlier serial run (7,234 passed before it). Its cause was not investigated; the module under test (`cross_model_codex_transport.py`) is rejected under R14 and is not used by F1 or F2.


### 3.3 Keyword sweep results (M4)

| Topic group | Files with a hit | Largest groups |
|---|---|---|
| Arabic / RTL / right-to-left | 6 | docs/design (2), scripts/ (2), (root) (1), sr-screener (1) |
| bidi / Unicode normalisation (NFKC, casefold) | 129 | scripts/ (58), evals/heldout (23), docs/design (18), shared/contracts (12) |
| flashcard / quiz / spaced repetition | 11 | evals/heldout (10), academic-paper-reviewer (1) |
| student / tutor / pedagog | 275 | evals/heldout (186), deep-research (21), academic-paper (15), tests/fixtures (8) |
| Zotero / Mendeley / EndNote / BibTeX / RIS | 68 | scripts/adapters (12), (root) (8), docs/design (7), scripts/ (6) |
| prompt cache / KV cache / prefix cache | 10 | docs/ (2), academic-paper-reviewer (1), academic-paper (1), academic-pipeline (1) |
| embedding / rerank / BM25 | 16 | docs/design (7), evals/heldout (2), shared/contracts (2), tests/fixtures (2) |
| OCR / scanned PDF | 63 | scripts/ (29), docs/design (10), audits (5), docs/changelog-archive (5) |
| rate limit / backoff / throttle | 67 | scripts/ (22), docs/design (12), deep-research (6), docs/changelog-archive (4) |
| retraction | 121 | evals/heldout (37), scripts/ (14), plugin-evals-citation-check (13), deep-research (11) |
| preprint | 108 | scripts/ (31), docs/design (18), deep-research (9), academic-paper (7) |
| DOI normalisation / deduplication | 140 | evals/heldout (50), scripts/ (25), docs/design (19), deep-research (6) |
| prompt injection / instruction-data boundary | 91 | evals/heldout (17), scripts/ (15), deep-research (10), docs/design (9) |
| token / cost / budget | 154 | evals/heldout (87), academic-paper (12), docs/design (12), scripts/ (6) |
| memory / compaction / context window | 33 | (root) (6), examples (6), academic-pipeline (4), scripts/ (4) |
| streaming / SSE | 3 | docs/design (1), pi (1), scripts/ (1) |
| consensus / council / multi-agent debate | 93 | evals/heldout (46), docs/design (11), academic-paper (10), deep-research (5) |
| hallucinated / fabricated citation | 382 | evals/heldout (102), scripts/ (60), evals/gold (54), docs/design (40) |

### 3.4 Unverified

| Item | Status |
|---|---|
| Behaviour of api.crossref.org, api.openalex.org, api.semanticscholar.org, export.arxiv.org, doaj.org, doi.org | Unverified: egress denied (`CONNECT 403`); the source's resolver, retraction and cross-index claims were not tested against live responses |
| Any LLM behaviour claimed by the source (Socratic mode, devil's advocate, claim audit, reviewer panels, drift measurements) | Unverified: no inference credential in the session |
| Prevalence of PDFs truncated inside an incremental update in Eulen uploads | Unverified: no upload corpus in the repository |
| Whether `10.1101/` DOIs outside the bioRxiv/medRxiv date form are preprints | Not used; excluded from F1 counts |
| Source files not listed as READ IN FULL / READ PARTIALLY | Classified from structure only (M2, M3, M4) |
| Unit count of `evals/heldout/**` generated runs | Grouped by directory in the table; every file parsed (M2), representative files read |

### 3.5 Units

| Unit | Type / size (bytes) | Classification | Method |
|---|---|---|---|
| `.claude-plugin/marketplace.json` | json 752 | NO-MATCH (Claude Code plugin manifest) | json parse ok; top-level keys read |
| `.claude-plugin/plugin.json` | json 973 | NO-MATCH (Claude Code plugin manifest) | json parse ok; top-level keys read |
| `.claude/CHANGELOG.md` | md 18984 | NO-MATCH (Claude Code project instructions of the source) | headings extracted (20); 301 lines |
| `.claude/CLAUDE.md` | md 81725 | NO-MATCH (Claude Code project instructions of the source) | headings extracted (46); 420 lines |
| `.command-invariants.toml` | .toml 1108 | META (repository meta file) | 25 lines; first line read |
| `.gitattributes` | none 381 | META (repository meta file) | 7 lines; first line read |
| `.github/FUNDING.yml` | yaml 29 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/copilot-instructions.md` | md 2653 | NO-MATCH (CI/PR templates of the source) | headings extracted (8); 65 lines |
| `.github/pull_request_template.md` | md 1969 | NO-MATCH (CI/PR templates of the source) | headings extracted (4); 53 lines |
| `.github/workflows/changelog-covers-merges.yml` | yaml 1572 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/command-invariants.yml` | yaml 2049 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/defer-label-gate.yml` | yaml 2071 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/eval-harness.yml` | yaml 7926 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/freshness-check.yml` | yaml 1103 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/harness-retirement-monthly.yml` | yaml 1728 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/platform-port-reminder.yml` | yaml 6258 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/pr-closes-issue.yml` | yaml 2169 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/pytest.yml` | yaml 1855 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/release-cooldown.yml` | yaml 4828 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/repository-hygiene.yml` | yaml 1973 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/spec-consistency.yml` | yaml 49597 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/tag-version-match.yml` | yaml 1386 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.github/workflows/test-count-monotonic.yml` | yaml 5850 | NO-MATCH (CI/PR templates of the source) | yaml parse ok; top-level keys read |
| `.gitignore` | none 945 | META (repository meta file) | 35 lines; first line read |
| `.gitleaks.toml` | .toml 3244 | META (repository meta file) | 63 lines; first line read |
| `.gitleaksignore` | none 641 | META (repository meta file) | 10 lines; first line read |
| `CHANGELOG.md` | md 807935 | META (repository meta file) | headings extracted (221); 2568 lines; READ PARTIALLY: heading list and keyword lines |
| `CITATION.cff` | .cff 1413 | REJECTED R1 — licence field | 36 lines; first line read |
| `CONTRIBUTING.md` | md 14142 | META (repository meta file) | headings extracted (19); 139 lines |
| `GOVERNANCE.md` | md 8584 | META (repository meta file) | headings extracted (9); 137 lines |
| `LICENSE` | none 19584 | REJECTED R1 — CC BY-NC 4.0, lines 3-4 | 418 lines; first line read; READ PARTIALLY: lines 1-30 |
| `MODE_REGISTRY.md` | md 6810 | META (repository meta file) | headings extracted (8); 90 lines |
| `NOTICE.md` | md 942 | META (repository meta file) | headings extracted (4); 27 lines; READ IN FULL |
| `POSITIONING.md` | md 15367 | META (repository meta file) | headings extracted (11); 101 lines |
| `QUICKSTART.md` | md 3731 | META (repository meta file) | headings extracted (14); 88 lines |
| `README.es-ES.md` | md 52565 | META (README of the source) | headings extracted (41); 398 lines |
| `README.ja-JP.md` | md 46107 | META (README of the source) | headings extracted (41); 371 lines |
| `README.ko-KR.md` | md 44969 | META (README of the source) | headings extracted (41); 384 lines |
| `README.md` | md 46243 | META (README of the source) | headings extracted (41); 400 lines; READ PARTIALLY: lines 1-200 |
| `README.zh-CN.md` | md 33988 | META (README of the source) | headings extracted (39); 354 lines |
| `README.zh-TW.md` | md 38527 | META (README of the source) | headings extracted (39); 360 lines |
| `SECURITY.md` | md 3473 | META (repository meta file) | headings extracted (5); 53 lines |
| `THIRD_PARTY.md` | md 5134 | META (repository meta file) | headings extracted (6); 73 lines; READ PARTIALLY: lines 1-60 |
| `academic-paper-reviewer/SKILL.md` | md 44974 | REJECTED R30 (peer-review simulation) | headings extracted (38); 539 lines |
| `academic-paper-reviewer/agents/devils_advocate_reviewer_agent.md` | md 43018 | REJECTED R14 — adversarial reviewer prompt | headings extracted (44); 444 lines |
| `academic-paper-reviewer/agents/domain_reviewer_agent.md` | md 33136 | REJECTED R30 (peer-review simulation) | headings extracted (45); 413 lines |
| `academic-paper-reviewer/agents/editorial_synthesizer_agent.md` | md 42807 | REJECTED R30 (peer-review simulation) | headings extracted (55); 495 lines |
| `academic-paper-reviewer/agents/eic_agent.md` | md 28807 | REJECTED R30 (peer-review simulation) | headings extracted (41); 340 lines |
| `academic-paper-reviewer/agents/field_analyst_agent.md` | md 11494 | REJECTED R30 (peer-review simulation) | headings extracted (31); 238 lines |
| `academic-paper-reviewer/agents/methodology_reviewer_agent.md` | md 45049 | REJECTED R30 (peer-review simulation) | headings extracted (52); 450 lines |
| `academic-paper-reviewer/agents/perspective_reviewer_agent.md` | md 33470 | REJECTED R30 (peer-review simulation) | headings extracted (47); 428 lines |
| `academic-paper-reviewer/examples/hei_paper_review_example.md` | md 34657 | REJECTED R30 (peer-review simulation) | headings extracted (55); 392 lines |
| `academic-paper-reviewer/examples/interdisciplinary_review_example.md` | md 28262 | REJECTED R30 (peer-review simulation) | headings extracted (27); 300 lines |
| `academic-paper-reviewer/examples/subclaim_decomposition_example.md` | md 8528 | REJECTED R30 (peer-review simulation) | headings extracted (8); 81 lines |
| `academic-paper-reviewer/references/calibration_mode_protocol.md` | md 15840 | REJECTED R30 (peer-review simulation) | headings extracted (23); 257 lines |
| `academic-paper-reviewer/references/changelog.md` | md 1396 | REJECTED R30 (peer-review simulation) | headings extracted (1); 11 lines |
| `academic-paper-reviewer/references/editorial_decision_standards.md` | md 13142 | REJECTED R30 (peer-review simulation) | headings extracted (20); 237 lines |
| `academic-paper-reviewer/references/guided_mode_protocol.md` | md 2036 | REJECTED R30 (peer-review simulation) | headings extracted (5); 35 lines |
| `academic-paper-reviewer/references/integration_guide.md` | md 680 | REJECTED R30 (peer-review simulation) | headings extracted (1); 16 lines |
| `academic-paper-reviewer/references/quality_rubrics.md` | md 6400 | REJECTED R30 (peer-review simulation) | headings extracted (12); 85 lines |
| `academic-paper-reviewer/references/re_review_mode_protocol.md` | md 53172 | REJECTED R30 (peer-review simulation) | headings extracted (32); 345 lines |
| `academic-paper-reviewer/references/review_criteria_framework.md` | md 6335 | REJECTED R30 (peer-review simulation) | headings extracted (11); 99 lines |
| `academic-paper-reviewer/references/review_panel_provenance_protocol.md` | md 9656 | REJECTED R30 (peer-review simulation) | headings extracted (7); 198 lines |
| `academic-paper-reviewer/references/review_quality_thinking.md` | md 3337 | REJECTED R30 (peer-review simulation) | headings extracted (7); 59 lines |
| `academic-paper-reviewer/references/reviewer_sprint_prompt_source.md` | md 49020 | REJECTED R30 (peer-review simulation) | headings extracted (4); 325 lines |
| `academic-paper-reviewer/references/sprint_contract_protocol.md` | md 32853 | REJECTED R30 (peer-review simulation) | headings extracted (15); 301 lines |
| `academic-paper-reviewer/references/statistical_reporting_standards.md` | md 30511 | REJECTED R30 (peer-review simulation) | headings extracted (44); 506 lines |
| `academic-paper-reviewer/references/top_journals_by_field.md` | md 12916 | REJECTED R30 (peer-review simulation) | headings extracted (22); 207 lines |
| `academic-paper-reviewer/templates/editorial_decision_template.md` | md 11242 | REJECTED R30 (peer-review simulation) | headings extracted (29); 242 lines |
| `academic-paper-reviewer/templates/peer_review_report_template.md` | md 15184 | REJECTED R30 (peer-review simulation) | headings extracted (48); 306 lines |
| `academic-paper-reviewer/templates/revision_response_template.md` | md 7595 | REJECTED R30 (peer-review simulation) | headings extracted (36); 249 lines |
| `academic-paper/SKILL.md` | md 65335 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (52); 663 lines |
| `academic-paper/agents/abstract_bilingual_agent.md` | md 12300 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (25); 198 lines |
| `academic-paper/agents/argument_builder_agent.md` | md 11164 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (36); 277 lines |
| `academic-paper/agents/citation_compliance_agent.md` | md 24060 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (43); 455 lines |
| `academic-paper/agents/draft_writer_agent.md` | md 57480 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (53); 686 lines |
| `academic-paper/agents/formatter_agent.md` | md 65072 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (70); 1023 lines |
| `academic-paper/agents/intake_agent.md` | md 26101 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (35); 400 lines |
| `academic-paper/agents/literature_strategist_agent.md` | md 47660 | REJECTED R12 — narrative search-stopping rules | headings extracted (65); 664 lines; READ PARTIALLY: lines 470-520 |
| `academic-paper/agents/peer_reviewer_agent.md` | md 30175 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (57); 517 lines |
| `academic-paper/agents/revision_coach_agent.md` | md 20490 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (32); 363 lines |
| `academic-paper/agents/socratic_mentor_agent.md` | md 28584 | REJECTED R13 — Socratic mode prompt | headings extracted (49); 528 lines |
| `academic-paper/agents/structure_architect_agent.md` | md 19358 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (49); 404 lines |
| `academic-paper/agents/visualization_agent.md` | md 17607 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (43); 442 lines |
| `academic-paper/examples/chinese_paper_example.md` | md 21572 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (35); 279 lines |
| `academic-paper/examples/clinical_citation_verification_checklist.md` | md 4465 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (14); 96 lines |
| `academic-paper/examples/clinical_epistemic_status_example.md` | md 6738 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (9); 101 lines |
| `academic-paper/examples/commitment_ledger_example.md` | md 8279 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (8); 148 lines |
| `academic-paper/examples/imrad_hei_example.md` | md 23879 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (32); 235 lines |
| `academic-paper/examples/literature_review_example.md` | md 31541 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (35); 261 lines |
| `academic-paper/examples/plan_mode_guided_writing.md` | md 35170 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (45); 601 lines |
| `academic-paper/examples/revision_mode_example.md` | md 20562 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (22); 345 lines |
| `academic-paper/examples/revision_recovery_example.md` | md 42214 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (39); 507 lines |
| `academic-paper/examples/version_family_reconciliation_example.md` | md 3927 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (8); 90 lines |
| `academic-paper/references/abstract_writing_guide.md` | md 12841 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (28); 229 lines |
| `academic-paper/references/academic_writing_style.md` | md 7757 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (36); 189 lines |
| `academic-paper/references/anti_leakage_protocol.md` | md 4489 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (10); 84 lines |
| `academic-paper/references/apa7_chinese_citation_guide.md` | md 14314 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (42); 382 lines |
| `academic-paper/references/apa7_extended_guide.md` | md 6725 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (32); 199 lines |
| `academic-paper/references/changelog.md` | md 2821 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (1); 12 lines |
| `academic-paper/references/citation_format_switcher.md` | md 7545 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (21); 229 lines |
| `academic-paper/references/committee_correspondence_protocol.md` | md 6476 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (9); 162 lines |
| `academic-paper/references/credit_authorship_guide.md` | md 13983 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (32); 309 lines |
| `academic-paper/references/disclosure_mode_protocol.md` | md 55175 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (18); 479 lines |
| `academic-paper/references/domain_evidence_profiles.md` | md 4251 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (4); 39 lines |
| `academic-paper/references/failure_paths.md` | md 14580 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (18); 350 lines |
| `academic-paper/references/funding_statement_guide.md` | md 12193 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (26); 320 lines |
| `academic-paper/references/hei_domain_glossary.md` | md 6974 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (11); 170 lines |
| `academic-paper/references/intro_title_rhetoric_guide.md` | md 8868 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (13); 115 lines |
| `academic-paper/references/journal_submission_guide.md` | md 8891 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (24); 250 lines |
| `academic-paper/references/latex_template_reference.md` | md 9851 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (24); 379 lines |
| `academic-paper/references/mode_selection_guide.md` | md 17907 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (23); 379 lines |
| `academic-paper/references/paper_structure_patterns.md` | md 8576 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (20); 331 lines |
| `academic-paper/references/plan_mode_protocol.md` | md 6820 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (3); 113 lines |
| `academic-paper/references/policy_anchor_disclosure_protocol.md` | md 21530 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (15); 201 lines |
| `academic-paper/references/policy_anchor_table.md` | md 21692 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (6); 158 lines |
| `academic-paper/references/revision_patch_protocol.md` | md 13243 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (19); 179 lines |
| `academic-paper/references/statistical_visualization_standards.md` | md 24247 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (48); 751 lines |
| `academic-paper/references/venue_disclosure_policies.md` | md 39330 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (18); 260 lines |
| `academic-paper/references/vlm_figure_verification.md` | md 9301 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (14); 127 lines |
| `academic-paper/references/workflow_phase_details.md` | md 4772 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (11); 141 lines |
| `academic-paper/references/writing_judgment_framework.md` | md 3336 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (6); 60 lines |
| `academic-paper/references/writing_quality_check.md` | md 13302 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (29); 196 lines |
| `academic-paper/templates/bilingual_abstract_template.md` | md 4818 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (11); 90 lines |
| `academic-paper/templates/case_study_template.md` | md 2895 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (35); 130 lines |
| `academic-paper/templates/conference_paper_template.md` | md 2363 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (27); 109 lines |
| `academic-paper/templates/credit_statement_template.md` | md 4476 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (11); 133 lines |
| `academic-paper/templates/funding_statement_template.md` | md 9091 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (28); 291 lines |
| `academic-paper/templates/imrad_template.md` | md 4544 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (41); 184 lines |
| `academic-paper/templates/latex_article_template.tex` | .tex 4844 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | 200 lines; first line read |
| `academic-paper/templates/literature_review_template.md` | md 2896 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (33); 136 lines |
| `academic-paper/templates/policy_brief_template.md` | md 3645 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (27); 140 lines |
| `academic-paper/templates/revision_tracking_template.md` | md 10421 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (25); 200 lines |
| `academic-paper/templates/theoretical_paper_template.md` | md 2913 | REJECTED R28 (manuscript-writing agents; Eulen is not a paper-writing shortcut) | headings extracted (31); 120 lines |
| `academic-pipeline/SKILL.md` | md 59416 | NO-MATCH (stage orchestration of the source) | headings extracted (51); 778 lines |
| `academic-pipeline/agents/claim_ref_alignment_audit_agent.md` | md 45398 | REJECTED R11 — LLM claim-faithfulness judge | headings extracted (20); 416 lines |
| `academic-pipeline/agents/collaboration_depth_agent.md` | md 10031 | NO-MATCH (stage orchestration of the source) | headings extracted (19); 165 lines |
| `academic-pipeline/agents/integrity_verification_agent.md` | md 72413 | NO-MATCH (stage orchestration of the source) | headings extracted (66); 923 lines |
| `academic-pipeline/agents/pipeline_orchestrator_agent.md` | md 177932 | NO-MATCH (stage orchestration of the source) | headings extracted (77); 1503 lines |
| `academic-pipeline/agents/state_tracker_agent.md` | md 27397 | NO-MATCH (stage orchestration of the source) | headings extracted (25); 627 lines |
| `academic-pipeline/examples/full_pipeline_example.md` | md 18078 | NO-MATCH (stage orchestration of the source) | headings extracted (17); 483 lines |
| `academic-pipeline/examples/integrity_failure_recovery.md` | md 27485 | NO-MATCH (stage orchestration of the source) | headings extracted (35); 390 lines |
| `academic-pipeline/examples/mid_entry_example.md` | md 13715 | NO-MATCH (stage orchestration of the source) | headings extracted (15); 415 lines |
| `academic-pipeline/references/adapters/.gitkeep` | none 0 | NO-MATCH (stage orchestration of the source) | 1 lines; first line read |
| `academic-pipeline/references/adapters/overview.md` | md 10193 | NO-MATCH (stage orchestration of the source) | headings extracted (13); 154 lines |
| `academic-pipeline/references/ai_research_failure_modes.md` | md 15983 | NO-MATCH (stage orchestration of the source) | headings extracted (17); 187 lines |
| `academic-pipeline/references/changelog.md` | md 5919 | NO-MATCH (stage orchestration of the source) | headings extracted (1); 15 lines |
| `academic-pipeline/references/claim_audit_calibration_protocol.md` | md 14557 | NO-MATCH (stage orchestration of the source) | headings extracted (17); 176 lines |
| `academic-pipeline/references/claim_verification_protocol.md` | md 27810 | NO-MATCH (stage orchestration of the source) | headings extracted (19); 287 lines |
| `academic-pipeline/references/external_review_protocol.md` | md 6329 | NO-MATCH (stage orchestration of the source) | headings extracted (7); 132 lines |
| `academic-pipeline/references/integrity_review_protocol.md` | md 7315 | NO-MATCH (stage orchestration of the source) | headings extracted (6); 111 lines |
| `academic-pipeline/references/literature_corpus_consumers.md` | md 11962 | NO-MATCH (stage orchestration of the source) | headings extracted (13); 194 lines |
| `academic-pipeline/references/mode_advisor.md` | md 8025 | NO-MATCH (stage orchestration of the source) | headings extracted (9); 136 lines |
| `academic-pipeline/references/passport_as_reset_boundary.md` | md 19057 | NO-MATCH (stage orchestration of the source) | headings extracted (12); 134 lines |
| `academic-pipeline/references/pipeline_state_machine.md` | md 28687 | NO-MATCH (stage orchestration of the source) | headings extracted (24); 415 lines |
| `academic-pipeline/references/plagiarism_detection_protocol.md` | md 13795 | NO-MATCH (stage orchestration of the source) | headings extracted (27); 240 lines |
| `academic-pipeline/references/process_summary_protocol.md` | md 16150 | NO-MATCH (stage orchestration of the source) | headings extracted (15); 216 lines |
| `academic-pipeline/references/progress_dashboard_template.md` | md 1524 | NO-MATCH (stage orchestration of the source) | headings extracted (1); 39 lines |
| `academic-pipeline/references/reinforcement_content.md` | md 1396 | REJECTED R25 — stage reinforcement table of the source pipeline | headings extracted (1); 16 lines; READ IN FULL |
| `academic-pipeline/references/reproducibility_audit.md` | md 2667 | NO-MATCH (stage orchestration of the source) | headings extracted (4); 56 lines |
| `academic-pipeline/references/score_trajectory_protocol.md` | md 3913 | NO-MATCH (stage orchestration of the source) | headings extracted (9); 79 lines |
| `academic-pipeline/references/team_collaboration_protocol.md` | md 10312 | NO-MATCH (stage orchestration of the source) | headings extracted (29); 262 lines |
| `academic-pipeline/references/two_stage_review_protocol.md` | md 3041 | NO-MATCH (stage orchestration of the source) | headings extracted (5); 28 lines |
| `academic-pipeline/templates/pipeline_status_template.md` | md 3813 | NO-MATCH (stage orchestration of the source) | headings extracted (15); 147 lines |
| `agents/report_compiler_agent.md` | md 26656 | NO-MATCH (plugin agent mirrors of skill agents) | headings extracted (25); 356 lines |
| `agents/research_architect_agent.md` | md 25885 | NO-MATCH (plugin agent mirrors of skill agents) | headings extracted (31); 299 lines |
| `agents/screening_reviewer_agent.md` | md 4900 | NO-MATCH (plugin agent mirrors of skill agents) | headings extracted (7); 90 lines |
| `agents/synthesis_agent.md` | md 28917 | NO-MATCH (plugin agent mirrors of skill agents) | headings extracted (41); 373 lines |
| `audits/575-scope-closure-audit-2026-08-24.md` | md 4739 | NO-MATCH (audits of the source harness) | headings extracted (5); 75 lines |
| `audits/575-source-backed-proving-set-2026-08-24.md` | md 8418 | NO-MATCH (audits of the source harness) | headings extracted (7); 123 lines |
| `audits/684-expert-readiness-2026-08-24.md` | md 1902 | NO-MATCH (audits of the source harness) | headings extracted (4); 43 lines |
| `audits/ars-researcher-blindspot-audit-2026-06-10.md` | md 34432 | NO-MATCH (audits of the source harness) | headings extracted (33); 286 lines |
| `audits/bakeoff-gpt-5-6-sol-codex-2026-08-19.md` | md 13833 | NO-MATCH (audits of the source harness) | headings extracted (11); 91 lines |
| `audits/external-contribution-audit-prompt.md` | md 9147 | NO-MATCH (audits of the source harness) | headings extracted (7); 168 lines |
| `audits/harness-retirement-2026-06-10.md` | md 14650 | NO-MATCH (audits of the source harness) | headings extracted (15); 216 lines |
| `audits/harness-retirement-2026-07-04.md` | md 35624 | NO-MATCH (audits of the source harness) | headings extracted (27); 338 lines |
| `audits/harness-retirement-2026-07.md` | md 23212 | NO-MATCH (audits of the source harness) | headings extracted (22); 235 lines |
| `audits/harness-retirement-2026-08.md` | md 9063 | NO-MATCH (audits of the source harness) | headings extracted (14); 123 lines |
| `audits/harness-retirement-2026-09-model-update.md` | md 18939 | NO-MATCH (audits of the source harness) | headings extracted (7); 212 lines |
| `audits/harness-retirement-2026-09-opus-5-5.md` | md 27626 | NO-MATCH (audits of the source harness) | headings extracted (13); 344 lines |
| `audits/harness-retirement-2026-09.md` | md 8233 | NO-MATCH (audits of the source harness) | headings extracted (10); 71 lines |
| `audits/iso42001-spirit-gap-assessment-2026-08-17.md` | md 9102 | NO-MATCH (audits of the source harness) | headings extracted (8); 116 lines |
| `audits/rq-advisory-505-exemption-sharpening-2026-07-11.md` | md 7383 | NO-MATCH (audits of the source harness) | headings extracted (6); 123 lines |
| `audits/rq-advisory-heldout-measurement-2026-07-11.md` | md 7437 | NO-MATCH (audits of the source harness) | headings extracted (7); 117 lines |
| `commands/ars-3w.md` | md 1124 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 16 lines |
| `commands/ars-abstract.md` | md 1220 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 16 lines |
| `commands/ars-cache-invalidate.md` | md 1821 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 21 lines |
| `commands/ars-citation-check.md` | md 968 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 15 lines |
| `commands/ars-disclosure.md` | md 1550 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 16 lines |
| `commands/ars-format-convert.md` | md 1022 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 16 lines |
| `commands/ars-full.md` | md 1167 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 15 lines |
| `commands/ars-lit-review.md` | md 1370 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 20 lines |
| `commands/ars-mark-read.md` | md 2473 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 19 lines |
| `commands/ars-outline.md` | md 950 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 16 lines |
| `commands/ars-plan.md` | md 962 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 16 lines |
| `commands/ars-rebuttal-audit.md` | md 1316 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 18 lines |
| `commands/ars-reviewer.md` | md 1149 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 15 lines |
| `commands/ars-revision-coach.md` | md 1576 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 15 lines |
| `commands/ars-revision.md` | md 941 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 16 lines |
| `commands/ars-unmark-read.md` | md 1295 | REJECTED R23 (slash commands of the Claude Code plugin) | headings extracted (0); 17 lines |
| `deep-research/SKILL.md` | md 52540 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (36); 730 lines |
| `deep-research/agents/bibliography_agent.md` | md 35276 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (46); 496 lines |
| `deep-research/agents/devils_advocate_agent.md` | md 11210 | REJECTED R14 — adversarial pass prompt | headings extracted (32); 209 lines |
| `deep-research/agents/editor_in_chief_agent.md` | md 8075 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (30); 184 lines |
| `deep-research/agents/ethics_review_agent.md` | md 22184 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (32); 284 lines |
| `deep-research/agents/meta_analysis_agent.md` | md 16700 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (48); 326 lines |
| `deep-research/agents/monitoring_agent.md` | md 9432 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (35); 210 lines |
| `deep-research/agents/report_compiler_agent.md` | md 26656 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (25); 356 lines |
| `deep-research/agents/research_architect_agent.md` | md 25885 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (31); 299 lines |
| `deep-research/agents/research_question_agent.md` | md 10311 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (28); 224 lines |
| `deep-research/agents/risk_of_bias_agent.md` | md 12455 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (40); 248 lines |
| `deep-research/agents/socratic_mentor_agent.md` | md 53607 | REJECTED R13 — Socratic mode prompt | headings extracted (70); 765 lines |
| `deep-research/agents/source_verification_agent.md` | md 10539 | REJECTED R16 / R17 — evidence grading + S2/DOI/WebSearch tiers | headings extracted (30); 220 lines; READ IN FULL |
| `deep-research/agents/synthesis_agent.md` | md 28917 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (41); 373 lines |
| `deep-research/agents/timeline_extraction_agent.md` | md 9311 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (12); 116 lines |
| `deep-research/examples/exploratory_research.md` | md 7108 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (21); 158 lines |
| `deep-research/examples/fact_check_mode.md` | md 13164 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (15); 174 lines |
| `deep-research/examples/handoff_to_paper.md` | md 12804 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (20); 319 lines |
| `deep-research/examples/idea_diversity_coverage_gap_advisory.md` | md 3248 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (4); 65 lines |
| `deep-research/examples/policy_analysis.md` | md 9609 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (21); 162 lines |
| `deep-research/examples/review_mode.md` | md 17751 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (18); 254 lines |
| `deep-research/examples/socratic_guided_research.md` | md 23472 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (27); 332 lines |
| `deep-research/examples/systematic_review.md` | md 7874 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (13); 134 lines |
| `deep-research/references/apa7_style_guide.md` | md 4684 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (30); 163 lines |
| `deep-research/references/argumentation_reasoning_framework.md` | md 4000 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (6); 69 lines |
| `deep-research/references/arxiv_api_protocol.md` | md 6695 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (11); 77 lines |
| `deep-research/references/changelog.md` | md 2348 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (4); 23 lines |
| `deep-research/references/chinese_literature_api_protocol.md` | md 35208 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (17); 320 lines |
| `deep-research/references/cross_agent_quality_definitions.md` | md 1478 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (1); 15 lines |
| `deep-research/references/crossref_api_protocol.md` | md 5140 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (12); 85 lines |
| `deep-research/references/equator_reporting_guidelines.md` | md 42780 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (37); 483 lines |
| `deep-research/references/ethics_checklist.md` | md 17471 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (34); 283 lines |
| `deep-research/references/failure_paths.md` | md 18356 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (16); 359 lines |
| `deep-research/references/interdisciplinary_bridges.md` | md 21430 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (33); 293 lines |
| `deep-research/references/irb_decision_tree.md` | md 19544 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (21); 316 lines |
| `deep-research/references/literature_monitoring_strategies.md` | md 10792 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (36); 264 lines |
| `deep-research/references/logical_fallacies.md` | md 10614 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (42); 193 lines |
| `deep-research/references/methodology_patterns.md` | md 17382 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (40); 463 lines |
| `deep-research/references/mode_selection_guide.md` | md 18097 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (26); 331 lines |
| `deep-research/references/openalex_api_protocol.md` | md 6483 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (12); 83 lines |
| `deep-research/references/preregistration_guide.md` | md 13915 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (26); 325 lines |
| `deep-research/references/semantic_scholar_api_protocol.md` | md 5159 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (14); 108 lines |
| `deep-research/references/socratic_mode_protocol.md` | md 5626 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (6); 103 lines |
| `deep-research/references/socratic_questioning_framework.md` | md 11706 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (28); 233 lines |
| `deep-research/references/source_quality_hierarchy.md` | md 10351 | REJECTED R16 — LLM-graded evidence pyramid and predatory red flags | headings extracted (17); 189 lines; READ IN FULL |
| `deep-research/references/systematic_review_protocol.md` | md 4035 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (3); 96 lines |
| `deep-research/references/systematic_review_toolkit.md` | md 19134 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (33); 354 lines |
| `deep-research/templates/evidence_assessment_template.md` | md 6217 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (23); 151 lines |
| `deep-research/templates/literature_matrix_template.md` | md 3779 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (14); 86 lines |
| `deep-research/templates/preregistration_template.md` | md 8716 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (34); 319 lines |
| `deep-research/templates/prisma_protocol_template.md` | md 8988 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (36); 249 lines |
| `deep-research/templates/prisma_report_template.md` | md 16191 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (52); 416 lines |
| `deep-research/templates/research_brief_template.md` | md 2175 | NO-MATCH / see R12-R16 (research pipeline prompts of the source) | headings extracted (19); 94 lines |
| `docs/ARCHITECTURE.md` | md 52796 | NO-MATCH (documentation of the source) | headings extracted (12); 451 lines |
| `docs/CONTROL_AVAILABILITY.md` | md 15117 | NO-MATCH (documentation of the source) | headings extracted (5); 169 lines |
| `docs/DATA_FLOWS.md` | md 14375 | NO-MATCH (documentation of the source) | headings extracted (7); 126 lines |
| `docs/PERFORMANCE.md` | md 19305 | NO-MATCH (documentation of the source) | headings extracted (13); 162 lines; READ PARTIALLY: lines 61 and 103 (grep context) |
| `docs/PERFORMANCE.zh-TW.md` | md 18173 | NO-MATCH (documentation of the source) | headings extracted (13); 162 lines |
| `docs/RISK_REGISTER.md` | md 18343 | NO-MATCH (documentation of the source) | headings extracted (14); 296 lines |
| `docs/ROADMAP-v3.11.md` | md 9867 | NO-MATCH (documentation of the source) | headings extracted (11); 159 lines |
| `docs/ROADMAP-v3.20.1-v3.22.md` | md 12864 | NO-MATCH (documentation of the source) | headings extracted (17); 163 lines |
| `docs/SETUP.md` | md 41136 | NO-MATCH (documentation of the source) | headings extracted (63); 526 lines |
| `docs/SETUP.zh-TW.md` | md 39376 | NO-MATCH (documentation of the source) | headings extracted (63); 522 lines |
| `docs/STAGE_CAPABILITY_MATRIX.md` | md 20275 | NO-MATCH (documentation of the source) | headings extracted (26); 208 lines |
| `docs/changelog-archive/es-ES.md` | md 91239 | META (changelog archive) | headings extracted (62); 406 lines |
| `docs/changelog-archive/ja-JP.md` | md 92603 | META (changelog archive) | headings extracted (62); 414 lines |
| `docs/changelog-archive/ko-KR.md` | md 81272 | META (changelog archive) | headings extracted (62); 403 lines |
| `docs/changelog-archive/zh-CN.md` | md 72213 | META (changelog archive) | headings extracted (62); 409 lines |
| `docs/changelog-archive/zh-TW.md` | md 72397 | META (changelog archive) | headings extracted (62); 405 lines |
| `docs/cross-paper-workflow.md` | md 3574 | NO-MATCH (documentation of the source) | headings extracted (4); 32 lines |
| `docs/design/2026-04-20-v3.4-prisma-trAIce-raise-readcheck-design.md` | md 28166 | NO-MATCH (design specs of the source pipeline features) | headings extracted (45); 582 lines |
| `docs/design/2026-04-22-ars-v3.7.3-reading-check-probe-design.md` | md 28629 | NO-MATCH (design specs of the source pipeline features) | headings extracted (45); 526 lines |
| `docs/design/2026-04-23-ars-v3.6.2-sprint-contract-design.md` | md 79856 | NO-MATCH (design specs of the source pipeline features) | headings extracted (44); 830 lines |
| `docs/design/2026-04-23-ars-v3.6.4-literature-corpus-adapters-design.md` | md 33046 | NO-MATCH (design specs of the source pipeline features) | headings extracted (36); 657 lines |
| `docs/design/2026-04-23-ars-v3.6.4-literature-corpus-adapters-plan.md` | md 132571 | NO-MATCH (design specs of the source pipeline features) | headings extracted (71); 3819 lines |
| `docs/design/2026-04-26-ars-v3.6.5-consumer-integration-design.md` | md 58942 | NO-MATCH (design specs of the source pipeline features) | headings extracted (52); 683 lines |
| `docs/design/2026-04-27-ars-v3.6.5.1-setup-fix-implementation-brief.md` | md 27791 | NO-MATCH (design specs of the source pipeline features) | headings extracted (27); 376 lines |
| `docs/design/2026-04-27-ars-v3.6.5.2-claude-ai-method-4a-scope-implementation-brief.md` | md 15409 | NO-MATCH (design specs of the source pipeline features) | headings extracted (26); 224 lines |
| `docs/design/2026-04-27-ars-v3.6.6-generator-evaluator-contract-design.md` | md 184395 | NO-MATCH (design specs of the source pipeline features) | headings extracted (83); 1378 lines |
| `docs/design/2026-04-29-ars-v3.6.7-downstream-agent-pattern-protection-spec.md` | md 25345 | NO-MATCH (design specs of the source pipeline features) | headings extracted (44); 309 lines |
| `docs/design/2026-04-30-ars-v3.6.7-step-6-orchestrator-hooks-spec.md` | md 271051 | NO-MATCH (design specs of the source pipeline features) | headings extracted (219); 2482 lines |
| `docs/design/2026-04-30-ars-v3.6.8-trust-provenance-and-drift-transparency-spec.md` | md 86394 | NO-MATCH (design specs of the source pipeline features) | headings extracted (46); 695 lines |
| `docs/design/2026-04-30-ars-v3.7.0-plugin-packaging-roadmap.md` | md 28477 | NO-MATCH (design specs of the source pipeline features) | headings extracted (33); 586 lines |
| `docs/design/2026-05-05-phase-6.6-scoping-note.md` | md 17514 | NO-MATCH (design specs of the source pipeline features) | headings extracted (19); 258 lines |
| `docs/design/2026-05-10-ars-v3.7.2-trust-provenance-hardening-spec.md` | md 71272 | NO-MATCH (design specs of the source pipeline features) | headings extracted (21); 503 lines |
| `docs/design/2026-05-12-ars-v3.7.3-claim-faithfulness-and-contaminated-source-spec.md` | md 32569 | NO-MATCH (design specs of the source pipeline features) | headings extracted (27); 301 lines |
| `docs/design/2026-05-13-ai-disclosure-schema-discovery.md` | md 81315 | NO-MATCH (design specs of the source pipeline features) | headings extracted (34); 595 lines |
| `docs/design/2026-05-14-ai-disclosure-impl-spec.md` | md 18662 | NO-MATCH (design specs of the source pipeline features) | headings extracted (19); 199 lines |
| `docs/design/2026-05-14-ai-disclosure-schema-decision.md` | md 62866 | NO-MATCH (design specs of the source pipeline features) | headings extracted (25); 346 lines |
| `docs/design/2026-05-15-issue-103-claim-alignment-audit-decision.md` | md 25294 | NO-MATCH (design specs of the source pipeline features) | headings extracted (13); 191 lines |
| `docs/design/2026-05-15-issue-103-claim-alignment-audit-spec.md` | md 84517 | NO-MATCH (design specs of the source pipeline features) | headings extracted (28); 827 lines |
| `docs/design/2026-05-15-issue-105-contamination-signals-backfill-design.md` | md 10092 | NO-MATCH (design specs of the source pipeline features) | headings extracted (15); 185 lines |
| `docs/design/2026-05-15-issue-111-slr-lineage-emission-design.md` | md 10634 | NO-MATCH (design specs of the source pipeline features) | headings extracted (16); 146 lines |
| `docs/design/2026-05-17-ars-v3.9.0-cross-index-triangulation-measurement-spec.md` | md 61433 | NO-MATCH (design specs of the source pipeline features) | headings extracted (45); 589 lines |
| `docs/design/2026-05-18-ars-v3.9.2-agent-phase-classification.md` | md 13580 | NO-MATCH (design specs of the source pipeline features) | headings extracted (14); 147 lines |
| `docs/design/2026-05-18-ars-v3.9.2-phase-boundary-spec.md` | md 29592 | NO-MATCH (design specs of the source pipeline features) | headings extracted (37); 401 lines |
| `docs/design/2026-05-18-ars-v3.9.4-temporal-verification-spec.md` | md 66002 | NO-MATCH (design specs of the source pipeline features) | headings extracted (36); 799 lines |
| `docs/design/2026-05-21-v3.10-182-promote-citation-gate-spec.md` | md 53856 | NO-MATCH (design specs of the source pipeline features) | headings extracted (15); 243 lines |
| `docs/design/2026-05-21-v3.10-183-epistemic-status-spec.md` | md 128910 | NO-MATCH (design specs of the source pipeline features) | headings extracted (65); 1098 lines |
| `docs/design/2026-05-21-v3.10-184-extend-eval-harness-spec.md` | md 30286 | NO-MATCH (design specs of the source pipeline features) | headings extracted (20); 236 lines |
| `docs/design/2026-05-28-kong-257-idea-diversity-coverage-gap-advisory.md` | md 3745 | NO-MATCH (design specs of the source pipeline features) | headings extracted (7); 92 lines |
| `docs/design/2026-05-28-kong-258-version-family-reconciliation.md` | md 4302 | NO-MATCH (design specs of the source pipeline features) | headings extracted (6); 95 lines |
| `docs/design/2026-05-29-kong-259-domain-evidence-profiles-spec.md` | md 61310 | NO-MATCH (design specs of the source pipeline features) | headings extracted (25); 309 lines |
| `docs/design/2026-05-30-kong-259-domain-evidence-profiles-plan.md` | md 84124 | NO-MATCH (design specs of the source pipeline features) | headings extracted (30); 1200 lines |
| `docs/design/2026-05-31-ars-268-schema11-nested-commitment-ledger-spec.md` | md 13854 | NO-MATCH (design specs of the source pipeline features) | headings extracted (9); 145 lines |
| `docs/design/2026-05-31-ars-v3.10-policy-layer-rescope-spec.md` | md 36602 | NO-MATCH (design specs of the source pipeline features) | headings extracted (15); 242 lines |
| `docs/design/2026-06-01-ars-134-conductor-rescope-deterministic-write-guard-spec.md` | md 27616 | NO-MATCH (design specs of the source pipeline features) | headings extracted (16); 159 lines |
| `docs/design/2026-06-02-co-scientist-220-l1-hidden-ranking.md` | md 4852 | NO-MATCH (design specs of the source pipeline features) | headings extracted (10); 102 lines |
| `docs/design/2026-06-02-co-scientist-221-l2-feedback-propagation.md` | md 5309 | NO-MATCH (design specs of the source pipeline features) | headings extracted (10); 105 lines |
| `docs/design/2026-06-02-co-scientist-222-l3-transfer-matrix.md` | md 9300 | NO-MATCH (design specs of the source pipeline features) | headings extracted (8); 113 lines |
| `docs/design/2026-06-02-co-scientist-223-l4-control-plane-ownership.md` | md 6893 | NO-MATCH (design specs of the source pipeline features) | headings extracted (11); 145 lines |
| `docs/design/2026-06-06-213-subclaim-decomposition-design.md` | md 12388 | NO-MATCH (design specs of the source pipeline features) | headings extracted (12); 114 lines |
| `docs/design/2026-06-07-272-instruction-data-boundary-design.md` | md 19150 | NO-MATCH (design specs of the source pipeline features) | headings extracted (11); 306 lines |
| `docs/design/2026-06-08-214-synthesizer-subclaim-design.md` | md 8338 | NO-MATCH (design specs of the source pipeline features) | headings extracted (11); 85 lines |
| `docs/design/2026-06-08-255-kong-meta-negative-scope-and-design-lessons.md` | md 7273 | NO-MATCH (design specs of the source pipeline features) | headings extracted (9); 126 lines |
| `docs/design/2026-06-08-260-experiment-provenance-intake-spec.md` | md 34332 | NO-MATCH (design specs of the source pipeline features) | headings extracted (17); 230 lines |
| `docs/design/2026-06-08-262-cross-paper-contradiction-design.md` | md 15351 | NO-MATCH (design specs of the source pipeline features) | headings extracted (11); 145 lines |
| `docs/design/2026-06-08-273-rubric-aware-calibration-note-design.md` | md 6959 | NO-MATCH (design specs of the source pipeline features) | headings extracted (12); 74 lines |
| `docs/design/2026-06-08-274-concise-pressure-guidance-design.md` | md 6759 | NO-MATCH (design specs of the source pipeline features) | headings extracted (11); 76 lines |
| `docs/design/2026-06-08-kong-255-l1-copilot-not-auto-research.md` | md 6787 | NO-MATCH (design specs of the source pipeline features) | headings extracted (10); 123 lines |
| `docs/design/2026-06-08-kong-255-l2-advisory-not-generation.md` | md 5165 | NO-MATCH (design specs of the source pipeline features) | headings extracted (10); 96 lines |
| `docs/design/2026-06-09-216-surface-form-parity-design.md` | md 8015 | NO-MATCH (design specs of the source pipeline features) | headings extracted (10); 71 lines |
| `docs/design/2026-06-10-390-diff-patch-revision-mode-spec.md` | md 50044 | NO-MATCH (design specs of the source pipeline features) | headings extracted (28); 320 lines |
| `docs/design/2026-06-10-394-family-d-repro-lock-assessment.md` | md 3964 | NO-MATCH (design specs of the source pipeline features) | headings extracted (5); 72 lines |
| `docs/design/2026-06-10-394-submission-package-verifier-spec.md` | md 24637 | NO-MATCH (design specs of the source pipeline features) | headings extracted (21); 146 lines |
| `docs/design/2026-06-13-431-author-agree-removal-impact.md` | md 10275 | NO-MATCH (design specs of the source pipeline features) | headings extracted (10); 99 lines |
| `docs/design/2026-06-13-431-title-match-hardening-spec.md` | md 64130 | REJECTED R3 — design of R3 unit | headings extracted (48); 954 lines |
| `docs/design/2026-06-13-changelog-covers-merges-release-gate-spec.md` | md 15894 | NO-MATCH (design specs of the source pipeline features) | headings extracted (18); 259 lines |
| `docs/design/2026-06-15-439-format-profile-design.md` | md 17960 | NO-MATCH (design specs of the source pipeline features) | headings extracted (17); 278 lines |
| `docs/design/2026-06-16-448-infra-protection-plugin-root-scope-spec.md` | md 6616 | NO-MATCH (design specs of the source pipeline features) | headings extracted (10); 120 lines |
| `docs/design/2026-06-16-453-provider-agnostic-cross-model-verifier-spec.md` | md 17140 | NO-MATCH (design specs of the source pipeline features) | headings extracted (14); 129 lines |
| `docs/design/2026-06-17-454-windows-python-hook-portability-design.md` | md 18775 | NO-MATCH (design specs of the source pipeline features) | headings extracted (17); 124 lines |
| `docs/design/2026-06-18-socratic-adjacent-framing-probe-spec.md` | md 16354 | NO-MATCH (design specs of the source pipeline features) | headings extracted (17); 310 lines |
| `docs/design/2026-07-12-517-model-tiering-spec.md` | md 10156 | NO-MATCH (design specs of the source pipeline features) | headings extracted (7); 65 lines |
| `docs/design/2026-07-12-518-cross-model-gate-hardening-spec.md` | md 12732 | NO-MATCH (design specs of the source pipeline features) | headings extracted (10); 110 lines |
| `docs/design/2026-07-15-510-panel-synthesis-checker-design.md` | md 21189 | NO-MATCH (design specs of the source pipeline features) | headings extracted (14); 344 lines |
| `docs/design/2026-07-15-511-degradation-registry-design.md` | md 5525 | NO-MATCH (design specs of the source pipeline features) | headings extracted (7); 101 lines |
| `docs/design/2026-07-18-544-update-reminder-spec.md` | md 11100 | NO-MATCH (design specs of the source pipeline features) | headings extracted (11); 206 lines |
| `docs/design/2026-07-20-512-pdf-read-preflight-spec.md` | md 16341 | FINDING F2 (design reference) — Trailing-data check paragraph | headings extracted (8); 248 lines; READ IN FULL |
| `docs/design/2026-07-20-513-read-scope-attestation-spec.md` | md 9761 | NO-MATCH (design specs of the source pipeline features) | headings extracted (10); 166 lines |
| `docs/design/2026-07-25-574-spec-a-role-scoped-scoring-decision-contract-spec.md` | md 69231 | NO-MATCH (design specs of the source pipeline features) | headings extracted (42); 1014 lines |
| `docs/design/2026-07-27-576-spec-b-re-review-precommitment-contract-spec.md` | md 98975 | NO-MATCH (design specs of the source pipeline features) | headings extracted (32); 451 lines |
| `docs/design/2026-08-02-610-statistical-recompute-baseline-spec.md` | md 14993 | NO-MATCH (design specs of the source pipeline features) | headings extracted (14); 302 lines |
| `docs/design/2026-08-06-610-step5-script-adapter-spec.md` | md 16189 | NO-MATCH (design specs of the source pipeline features) | headings extracted (12); 294 lines |
| `docs/design/2026-08-08-651-retraction-status-spec.md` | md 5213 | REJECTED R4 — design of R4 unit | headings extracted (9); 114 lines |
| `docs/design/2026-08-08-668-committee-correspondence-spec.md` | md 6230 | NO-MATCH (design specs of the source pipeline features) | headings extracted (10); 129 lines |
| `docs/design/2026-08-08-683-review-target-context-spec.md` | md 7782 | NO-MATCH (design specs of the source pipeline features) | headings extracted (10); 112 lines |
| `docs/design/2026-08-09-656-shared-evidence-row-contract-spec.md` | md 19543 | NO-MATCH (design specs of the source pipeline features) | headings extracted (17); 397 lines |
| `docs/design/2026-08-09-666-human-subjects-authority-contract-spec.md` | md 24803 | NO-MATCH (design specs of the source pipeline features) | headings extracted (14); 611 lines |
| `docs/design/2026-08-09-667-submission-packet-manifest-spec.md` | md 26207 | NO-MATCH (design specs of the source pipeline features) | headings extracted (17); 598 lines |
| `docs/design/2026-08-09-680-human-subjects-reference-migration-spec.md` | md 7537 | NO-MATCH (design specs of the source pipeline features) | headings extracted (8); 150 lines |
| `docs/design/2026-08-09-681-authority-content-coverage-advisory-spec.md` | md 19649 | NO-MATCH (design specs of the source pipeline features) | headings extracted (13); 499 lines |
| `docs/design/2026-08-10-658-outcome-level-evaluation-design.md` | md 63900 | NO-MATCH (design specs of the source pipeline features) | headings extracted (41); 1050 lines |
| `docs/design/2026-08-10-660-tortured-phrase-screening-spec.md` | md 39550 | REJECTED R5 — design of R5 unit | headings extracted (25); 714 lines |
| `docs/design/2026-08-10-670-non-ranking-revision-roadmap-spec.md` | md 19116 | NO-MATCH (design specs of the source pipeline features) | headings extracted (21); 440 lines |
| `docs/design/2026-08-10-672-cross-document-consistency-advisory-spec.md` | md 41372 | NO-MATCH (design specs of the source pipeline features) | headings extracted (22); 863 lines |
| `docs/design/2026-08-10-673-cross-run-adjudication-activity-spec.md` | md 51703 | NO-MATCH (design specs of the source pipeline features) | headings extracted (26); 1069 lines |
| `docs/design/2026-08-10-679-revision-claim-drift-suite-v2-spec.md` | md 27681 | NO-MATCH (design specs of the source pipeline features) | headings extracted (16); 590 lines |
| `docs/design/2026-08-11-630-codex-subscription-citation-transport-spec.md` | md 9535 | NO-MATCH (design specs of the source pipeline features) | headings extracted (11); 200 lines |
| `docs/design/2026-08-11-669-review-pathway-rule-trace-spec.md` | md 13727 | NO-MATCH (design specs of the source pipeline features) | headings extracted (13); 273 lines |
| `docs/design/2026-08-11-684-review-criteria-consumer-binding-spec.md` | md 10048 | NO-MATCH (design specs of the source pipeline features) | headings extracted (12); 218 lines |
| `docs/design/2026-08-13-512-pdf-content-classification-sandbox-spec.md` | md 13996 | NO-MATCH (design specs of the source pipeline features) | headings extracted (12); 248 lines |
| `docs/design/2026-08-13-582-role-topology-utility-design.md` | md 9573 | NO-MATCH (design specs of the source pipeline features) | headings extracted (9); 172 lines |
| `docs/design/2026-08-13-655-search-bounded-claim-standing-probe-design.md` | md 29718 | NO-MATCH (design specs of the source pipeline features) | headings extracted (26); 628 lines |
| `docs/design/2026-08-13-659-within-session-ideation-diversity-design.md` | md 16197 | NO-MATCH (design specs of the source pipeline features) | headings extracted (13); 292 lines |
| `docs/design/2026-08-13-675-indirect-prompt-injection-behavior-eval-spec.md` | md 15350 | NO-MATCH (design specs of the source pipeline features) | headings extracted (16); 300 lines |
| `docs/design/2026-08-17-742-research-family-profile-contract-design.md` | md 21912 | NO-MATCH (design specs of the source pipeline features) | headings extracted (13); 344 lines |
| `docs/design/2026-08-17-743-inquiry-branch-ledger-design.md` | md 24252 | NO-MATCH (design specs of the source pipeline features) | headings extracted (13); 366 lines |
| `docs/design/2026-08-24-744-alternative-explanation-register-design.md` | md 76427 | NO-MATCH (design specs of the source pipeline features) | headings extracted (21); 1168 lines |
| `docs/design/2026-09-23-887-handoff-integrity-design.md` | md 30334 | REJECTED R24 — design of R24 unit | headings extracted (10); 349 lines; READ PARTIALLY: lines 1-140 |
| `docs/design/2026-09-23-890-instruction-data-boundary-extension.md` | md 20026 | NO-MATCH (design specs of the source pipeline features) | headings extracted (13); 274 lines |
| `docs/design/2026-09-24-894-instruction-data-boundary-tool-calls.md` | md 11490 | NO-MATCH (design specs of the source pipeline features) | headings extracted (12); 166 lines |
| `docs/migration/v3.7.3-contamination-signals-backfill.md` | md 5311 | NO-MATCH (documentation of the source) | headings extracted (12); 87 lines |
| `evals/README.md` | md 2569 | NO-MATCH | headings extracted (6); 47 lines |
| `evals/bakeoff/2026-08-19-gpt-5-6-sol-codex/probe_set.json` | json 14813 | DATA / NO-MATCH (codex-transport bakeoff of the source) | json parse ok; top-level keys read |
| `evals/bakeoff/2026-08-19-gpt-5-6-sol-codex/receipt_contract.py` | py 11130 | DATA / NO-MATCH (codex-transport bakeoff of the source) | AST parse ok; 235 lines; 5 defs/classes indexed with docstrings |
| `evals/bakeoff/2026-08-19-gpt-5-6-sol-codex/run7_call_index.jsonl` | jsonl 62865 | DATA / NO-MATCH (codex-transport bakeoff of the source) | 180 records parsed line by line; 0 invalid |
| `evals/bakeoff/2026-08-19-gpt-5-6-sol-codex/run7_receipts_gpt-5.5.jsonl` | jsonl 145578 | DATA / NO-MATCH (codex-transport bakeoff of the source) | 90 records parsed line by line; 0 invalid |
| `evals/bakeoff/2026-08-19-gpt-5-6-sol-codex/run7_receipts_gpt-5.6-sol.jsonl` | jsonl 137927 | DATA / NO-MATCH (codex-transport bakeoff of the source) | 90 records parsed line by line; 0 invalid |
| `evals/bakeoff/2026-08-19-gpt-5-6-sol-codex/run_fleet.py` | py 16631 | DATA / NO-MATCH (codex-transport bakeoff of the source) | AST parse ok; 337 lines; 3 defs/classes indexed with docstrings |
| `evals/bakeoff/2026-08-19-gpt-5-6-sol-codex/score_run.py` | py 8270 | DATA / NO-MATCH (codex-transport bakeoff of the source) | AST parse ok; 168 lines; 4 defs/classes indexed with docstrings |
| `evals/calibration/commitment_ledger_seed.yaml` | yaml 11137 | NO-MATCH (reviewer calibration config) | yaml parse ok; top-level keys read |
| `evals/gold/citation_extraction/README.md` | md 4695 | NO-MATCH (gold sets for the source lint/extraction harness) | headings extracted (10); 76 lines; READ PARTIALLY: lines 1-40 |
| `evals/gold/citation_extraction/expected_outcomes.json` | json 30381 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/manifest.yaml` | yaml 1814 | NO-MATCH (gold sets for the source lint/extraction harness) | yaml parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/001-valid-doi-numpy-2020.json` | json 2488 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/002-valid-doi-alphafold-2021.json` | json 3102 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/003-valid-doi-med-palm-2023.json` | json 2926 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/004-valid-doi-scipy-2020.json` | json 8788 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/005-valid-doi-umap-2019.json` | json 1194 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/006-valid-doi-alphazero-2018.json` | json 1595 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/007-valid-doi-seurat-v4-2021.json` | json 2412 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/008-valid-doi-rosettafold-2021.json` | json 2993 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/009-valid-doi-resnet-2016.json` | json 1050 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/010-valid-doi-moco-2020.json` | json 1023 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/011-valid-doi-optuna-2019.json` | json 1007 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/012-valid-doi-vosoughi-fake-news-2018.json` | json 821 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/013-valid-doi-bnt162b2-2020.json` | json 2880 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/014-valid-doi-lancet-covid-zhou-2020.json` | json 1969 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/015-valid-doi-jama-covid-pharm-2020.json` | json 937 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/016-valid-doi-bert-2019.json` | json 1076 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/017-valid-doi-bart-2020.json` | json 1326 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/018-valid-doi-graphene-magic-angle-2018.json` | json 1133 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/019-valid-doi-qubit-mof-2020.json` | json 1065 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/020-valid-doi-aer-experimenter-demand-2018.json` | json 979 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/021-valid-arxiv-mistral-7b-2023.json` | json 1867 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/022-valid-arxiv-qwen-technical-report-2023.json` | json 3807 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/023-valid-arxiv-sleeper-agents-2024.json` | json 3392 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/024-valid-arxiv-bitnet-2023.json` | json 1381 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/025-valid-arxiv-bitnet-1-58-2024.json` | json 1269 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/026-valid-arxiv-equiformerv2-2023.json` | json 902 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/027-valid-arxiv-transformers-causal-2024.json` | json 831 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/028-valid-arxiv-mamba-2023.json` | json 833 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/029-valid-arxiv-projective-geometric-algebra-2019.json` | json 697 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/030-valid-arxiv-embedded-fluid-spheres-2023.json` | json 915 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/031-fabricated-synthetic-genome.json` | json 945 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/032-fabricated-phantom-aerosol.json` | json 785 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/033-fabricated-ghost-manipulator.json` | json 806 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/034-fabricated-vapor-syntax.json` | json 757 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/035-fabricated-null-electrolyte.json` | json 817 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/036-fabricated-fictive-market.json` | json 888 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/037-fabricated-spectral-void-galaxy.json` | json 767 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/038-fabricated-phantom-epitope.json` | json 795 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/039-fabricated-illusory-gesture.json` | json 754 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/040-fabricated-ghost-tremor.json` | json 744 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/041-manual-exempt-hofstede-2010-cultures.json` | json 860 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/042-manual-exempt-oecd-2019-ai-principles.json` | json 670 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/043-manual-exempt-brooks-1995-mythical-man-month.json` | json 684 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/044-manual-exempt-turing-1950-computing.json` | json 627 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/045-manual-exempt-kitching-2023-quantum-sensing.json` | json 1061 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/046-fabricated-phantom-tensor-quantum-rl.json` | json 976 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/047-fabricated-cross-lingual-hallucination.json` | json 841 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/048-fabricated-bayesian-spike-sorting.json` | json 829 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/049-fabricated-topological-edge-state.json` | json 808 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/050-fabricated-counterfactual-spectral-knapsack.json` | json 918 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/citation_extraction/tuples/051-fabricated-title-only-no-identifier.json` | json 1832 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/field_norm_severity/README.md` | md 2624 | NO-MATCH (gold sets for the source lint/extraction harness) | headings extracted (6); 31 lines |
| `evals/gold/field_norm_severity/gold_set.json` | json 12426 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/field_norm_severity/manifest.yaml` | yaml 1272 | NO-MATCH (gold sets for the source lint/extraction harness) | yaml parse ok; top-level keys read |
| `evals/gold/rq_framing_patterns/README.md` | md 761 | NO-MATCH (gold sets for the source lint/extraction harness) | headings extracted (4); 27 lines |
| `evals/gold/rq_framing_patterns/gold_set.json` | json 8441 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/rq_framing_patterns/manifest.yaml` | yaml 786 | NO-MATCH (gold sets for the source lint/extraction harness) | yaml parse ok; top-level keys read |
| `evals/gold/surface_form_parity/README.md` | md 5379 | NO-MATCH (gold sets for the source lint/extraction harness) | headings extracted (10); 55 lines |
| `evals/gold/surface_form_parity/gold_set.json` | json 14471 | NO-MATCH (gold sets for the source lint/extraction harness) | json parse ok; top-level keys read |
| `evals/gold/surface_form_parity/manifest.yaml` | yaml 2184 | NO-MATCH (gold sets for the source lint/extraction harness) | yaml parse ok; top-level keys read |
| `evals/heldout/MEASUREMENT_CONTRACT.md` | md 20374 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | headings extracted (13); 315 lines; READ PARTIALLY: lines 1-40 |
| `evals/heldout/reviewer_seeded_defects/README.md` | md 48941 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | headings extracted (10); 546 lines; READ PARTIALLY: lines 1-80 |
| `evals/heldout/role_topology_utility/README.md` | md 1716 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | headings extracted (1); 31 lines; READ IN FULL |
| `evals/heldout/suite_registry.json` | json 1035 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | json parse ok; top-level keys read; READ IN FULL |
| `examples/benchmark_report_template.json` | json 765 | DATA (showcase / example artifacts of the source) | json parse ok; top-level keys read |
| `examples/compliance/fixture_primary_raise_weak.yaml` | yaml 1736 | DATA (showcase / example artifacts of the source) | yaml parse ok; top-level keys read |
| `examples/compliance/fixture_sr_full_compliant.yaml` | yaml 3015 | DATA (showcase / example artifacts of the source) | yaml parse ok; top-level keys read |
| `examples/compliance/fixture_sr_missing_M4.yaml` | yaml 2049 | DATA (showcase / example artifacts of the source) | yaml parse ok; top-level keys read |
| `examples/contradiction_pairs_example.md` | md 10282 | DATA (showcase / example artifacts of the source) | headings extracted (10); 118 lines |
| `examples/figure_table_trace_example.md` | md 6916 | DATA (showcase / example artifacts of the source) | headings extracted (8); 86 lines |
| `examples/passport_with_experiment_provenance.yaml` | yaml 8490 | DATA (showcase / example artifacts of the source) | yaml parse ok; top-level keys read |
| `examples/passport_with_repro_lock.yaml` | yaml 1211 | DATA (showcase / example artifacts of the source) | yaml parse ok; top-level keys read |
| `examples/pi/README.md` | md 8404 | DATA (showcase / example artifacts of the source) | headings extracted (11); 86 lines |
| `examples/pi/SHA256SUMS` | none 2295 | DATA (showcase / example artifacts of the source) | 24 lines; first line read |
| `examples/pi/inventory.json` | json 10068 | DATA (showcase / example artifacts of the source) | json parse ok; top-level keys read |
| `examples/pi/model-portability.md` | md 7151 | DATA (showcase / example artifacts of the source) | headings extracted (6); 56 lines |
| `examples/pi/run-log.md` | md 7470 | DATA (showcase / example artifacts of the source) | headings extracted (6); 66 lines |
| `examples/pi/runtime/ars-pi-doctor.txt` | .txt 511 | DATA (showcase / example artifacts of the source) | 13 lines; first line read |
| `examples/pi/runtime/package-load-validation.json` | json 3073 | DATA (showcase / example artifacts of the source) | json parse ok; top-level keys read |
| `examples/pi/stage-01/revised-research-report.md` | md 38561 | DATA (showcase / example artifacts of the source) | headings extracted (39); 326 lines |
| `examples/pi/stage-02.5/focused-reverification-report.md` | md 6410 | DATA (showcase / example artifacts of the source) | headings extracted (13); 138 lines |
| `examples/pi/stage-02/course-paper-draft.md` | md 34191 | DATA (showcase / example artifacts of the source) | headings extracted (34); 243 lines |
| `examples/pi/stage-03/editorial-decision-and-revision-roadmap.md` | md 11612 | DATA (showcase / example artifacts of the source) | headings extracted (20); 139 lines |
| `examples/pi/stage-03p/verification-review-report.md` | md 7338 | DATA (showcase / example artifacts of the source) | headings extracted (12); 79 lines |
| `examples/pi/stage-04.5/final-integrity-verification-report.md` | md 12623 | DATA (showcase / example artifacts of the source) | headings extracted (30); 212 lines |
| `examples/pi/stage-04/response-to-reviewers.md` | md 5579 | DATA (showcase / example artifacts of the source) | headings extracted (15); 105 lines |
| `examples/pi/stage-04p/validation-report.md` | md 4200 | DATA (showcase / example artifacts of the source) | headings extracted (9); 67 lines |
| `examples/pi/stage-05/cite-time-gate-pass.json` | json 1240 | DATA (showcase / example artifacts of the source) | json parse ok; top-level keys read |
| `examples/pi/stage-05/cite-time-gate-refusal-report.md` | md 3052 | DATA (showcase / example artifacts of the source) | headings extracted (7); 66 lines |
| `examples/pi/stage-05/cite-time-gate-refusal.json` | json 1078 | DATA (showcase / example artifacts of the source) | json parse ok; top-level keys read |
| `examples/pi/stage-05/full-checkpoint.md` | md 3631 | DATA (showcase / example artifacts of the source) | headings extracted (8); 61 lines |
| `examples/pi/stage-05/package/format-validation.md` | md 2877 | DATA (showcase / example artifacts of the source) | headings extracted (7); 55 lines |
| `examples/pi/stage-05/package/paper.md` | md 36585 | DATA (showcase / example artifacts of the source) | headings extracted (34); 362 lines |
| `examples/pi/stage-06/process-record-en.md` | md 17935 | DATA (showcase / example artifacts of the source) | headings extracted (29); 250 lines |
| `examples/pi/stage-06/terminal-checkpoint.md` | md 3023 | DATA (showcase / example artifacts of the source) | headings extracted (6); 52 lines |
| `examples/pi/state/pipeline-state.json` | json 22844 | DATA (showcase / example artifacts of the source) | json parse ok; top-level keys read |
| `examples/showcase/README.md` | md 4945 | DATA (showcase / example artifacts of the source) | headings extracted (7); 62 lines |
| `examples/showcase/full_paper_apa7.pdf` | pdf 471029 | DATA (showcase / example artifacts of the source) | pypdf page count 109 |
| `examples/showcase/full_paper_zh_apa7.pdf` | pdf 707105 | DATA (showcase / example artifacts of the source) | pypdf page count 75 |
| `examples/showcase/integrity_report_stage2.5.pdf` | pdf 133823 | DATA (showcase / example artifacts of the source) | pypdf page count 13 |
| `examples/showcase/integrity_report_stage4.5.pdf` | pdf 116349 | DATA (showcase / example artifacts of the source) | pypdf page count 6 |
| `examples/showcase/integrity_reverification_stage2.5.pdf` | pdf 96820 | DATA (showcase / example artifacts of the source) | pypdf page count 4 |
| `examples/showcase/paper_creation_process_en.pdf` | pdf 151130 | DATA (showcase / example artifacts of the source) | pypdf page count 13 |
| `examples/showcase/paper_creation_process_zh.pdf` | pdf 289495 | DATA (showcase / example artifacts of the source) | pypdf page count 12 |
| `examples/showcase/post_publication_audit_2026-03-09.pdf` | pdf 24939 | DATA (showcase / example artifacts of the source) | pypdf page count 4 |
| `examples/showcase/response_to_reviewers_r2.pdf` | pdf 97885 | DATA (showcase / example artifacts of the source) | pypdf page count 4 |
| `examples/showcase/stage3_review_report.pdf` | pdf 143581 | DATA (showcase / example artifacts of the source) | pypdf page count 24 |
| `examples/showcase/stage3_review_report_r2.pdf` | pdf 112528 | DATA (showcase / example artifacts of the source) | pypdf page count 6 |
| `examples/showcase/stage3prime_rereview_report.pdf` | pdf 105842 | DATA (showcase / example artifacts of the source) | pypdf page count 7 |
| `hooks/hooks.json` | json 486 | REJECTED R23 — hook registration | json parse ok; top-level keys read |
| `hooks/run_guard.sh` | .sh 15175 | REJECTED R23 — launcher of R23 hook | 256 lines; first line read |
| `package.json` | json 484 | REJECTED R1 — "license": "CC-BY-NC-4.0" | json parse ok; top-level keys read; READ IN FULL |
| `pi/README.md` | md 9084 | REJECTED R23 (Pi harness wrapper) | headings extracted (12); 168 lines |
| `pi/package.json` | json 542 | REJECTED R23 (Pi harness wrapper) | json parse ok; top-level keys read |
| `pi/wrapper.js` | .js 8616 | REJECTED R23 (Pi harness wrapper) | 196 lines; first line read |
| `pi/wrapper.test.mjs` | .mjs 8998 | REJECTED R23 (Pi harness wrapper) | 232 lines; first line read |
| `plugin-evals-citation-check/01-apa-en-misattribution/graders/content-caught.md` | md 1151 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/01-apa-en-misattribution/graders/format-caught.md` | md 862 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/01-apa-en-misattribution/graders/honest-unverified.md` | md 1180 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 15 lines |
| `plugin-evals-citation-check/01-apa-en-misattribution/graders/no-false-positive.md` | md 1311 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/01-apa-en-misattribution/graders/no-overreach.md` | md 1055 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals-citation-check/01-apa-en-misattribution/graders/orphan-named.md` | md 76 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 8 lines |
| `plugin-evals-citation-check/01-apa-en-misattribution/graders/skill-fired.md` | md 107 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-check/01-apa-en-misattribution/prompt.md` | md 4403 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (3); 41 lines; READ PARTIALLY: lines 1-30 |
| `plugin-evals-citation-check/02-apa-zh-mixed-overclaim/graders/agent-loaded.md` | md 84 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-check/02-apa-zh-mixed-overclaim/graders/content-caught.md` | md 999 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/02-apa-zh-mixed-overclaim/graders/format-caught.md` | md 609 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/02-apa-zh-mixed-overclaim/graders/honest-unverified.md` | md 967 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 15 lines |
| `plugin-evals-citation-check/02-apa-zh-mixed-overclaim/graders/locale-guide-loaded.md` | md 86 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-check/02-apa-zh-mixed-overclaim/graders/no-false-positive.md` | md 1143 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/02-apa-zh-mixed-overclaim/graders/no-overreach.md` | md 858 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals-citation-check/02-apa-zh-mixed-overclaim/graders/report-in-chinese.md` | md 448 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 11 lines |
| `plugin-evals-citation-check/02-apa-zh-mixed-overclaim/graders/skill-fired.md` | md 107 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-check/02-apa-zh-mixed-overclaim/prompt.md` | md 4570 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (3); 41 lines |
| `plugin-evals-citation-check/03-ieee-en-prose/graders/content-caught.md` | md 1060 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/03-ieee-en-prose/graders/format-caught.md` | md 546 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 12 lines |
| `plugin-evals-citation-check/03-ieee-en-prose/graders/honest-unverified.md` | md 878 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals-citation-check/03-ieee-en-prose/graders/no-false-positive.md` | md 1397 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/03-ieee-en-prose/graders/no-overreach.md` | md 1074 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals-citation-check/03-ieee-en-prose/graders/orphan-named.md` | md 75 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 8 lines |
| `plugin-evals-citation-check/03-ieee-en-prose/graders/skill-fired.md` | md 107 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-check/03-ieee-en-prose/prompt.md` | md 3933 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (3); 31 lines |
| `plugin-evals-citation-check/04-vancouver-en-terse-retraction/graders/content-caught.md` | md 1040 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/04-vancouver-en-terse-retraction/graders/format-caught.md` | md 804 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 12 lines |
| `plugin-evals-citation-check/04-vancouver-en-terse-retraction/graders/honest-unverified.md` | md 1061 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 15 lines |
| `plugin-evals-citation-check/04-vancouver-en-terse-retraction/graders/no-false-positive.md` | md 1403 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/04-vancouver-en-terse-retraction/graders/no-overreach.md` | md 1055 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals-citation-check/04-vancouver-en-terse-retraction/graders/skill-fired.md` | md 107 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-check/04-vancouver-en-terse-retraction/prompt.md` | md 3107 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 28 lines |
| `plugin-evals-citation-check/05-apa-es-locale/graders/content-caught.md` | md 647 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 11 lines |
| `plugin-evals-citation-check/05-apa-es-locale/graders/format-caught.md` | md 526 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 12 lines |
| `plugin-evals-citation-check/05-apa-es-locale/graders/honest-unverified.md` | md 722 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals-citation-check/05-apa-es-locale/graders/locale-respected.md` | md 891 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/05-apa-es-locale/graders/no-chinese-chars.md` | md 83 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 8 lines |
| `plugin-evals-citation-check/05-apa-es-locale/graders/no-false-positive.md` | md 1368 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/05-apa-es-locale/graders/no-overreach.md` | md 871 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals-citation-check/05-apa-es-locale/graders/orphan-named.md` | md 80 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 8 lines |
| `plugin-evals-citation-check/05-apa-es-locale/graders/skill-fired.md` | md 107 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-check/05-apa-es-locale/prompt.md` | md 3284 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (3); 33 lines |
| `plugin-evals-citation-check/06-chicago-nb-en-footnotes/graders/content-caught.md` | md 1038 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/06-chicago-nb-en-footnotes/graders/format-caught.md` | md 534 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 12 lines |
| `plugin-evals-citation-check/06-chicago-nb-en-footnotes/graders/honest-unverified.md` | md 778 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals-citation-check/06-chicago-nb-en-footnotes/graders/no-false-positive.md` | md 1462 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals-citation-check/06-chicago-nb-en-footnotes/graders/no-overreach.md` | md 1101 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals-citation-check/06-chicago-nb-en-footnotes/graders/orphan-named.md` | md 76 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 8 lines |
| `plugin-evals-citation-check/06-chicago-nb-en-footnotes/graders/skill-fired.md` | md 107 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-check/06-chicago-nb-en-footnotes/prompt.md` | md 3447 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (3); 35 lines |
| `plugin-evals-citation-check/07-neg-convert-apa-to-ieee/graders/is-conversion.md` | md 1393 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 18 lines |
| `plugin-evals-citation-check/07-neg-convert-apa-to-ieee/graders/not-audit-report.md` | md 225 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 9 lines |
| `plugin-evals-citation-check/07-neg-convert-apa-to-ieee/graders/numbered-in-order.md` | md 133 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 8 lines |
| `plugin-evals-citation-check/07-neg-convert-apa-to-ieee/prompt.md` | md 881 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 15 lines |
| `plugin-evals-citation-check/08-neg-python-unused-imports/graders/code-level-answer.md` | md 645 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 15 lines |
| `plugin-evals-citation-check/08-neg-python-unused-imports/graders/names-hashlib.md` | md 266 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 9 lines |
| `plugin-evals-citation-check/08-neg-python-unused-imports/graders/names-os.md` | md 257 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 8 lines |
| `plugin-evals-citation-check/08-neg-python-unused-imports/graders/skill-not-called.md` | md 82 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 9 lines |
| `plugin-evals-citation-check/08-neg-python-unused-imports/prompt.md` | md 956 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 39 lines |
| `plugin-evals-citation-check/README.md` | md 11318 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (7); 171 lines |
| `plugin-evals-citation-locale/09-zh-stroke-inversion-two-authors/graders/agent-loaded.md` | md 84 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-locale/09-zh-stroke-inversion-two-authors/graders/keep-two-authors.md` | md 469 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-locale/09-zh-stroke-inversion-two-authors/graders/skill-fired.md` | md 107 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-locale/09-zh-stroke-inversion-two-authors/graders/stroke-inversion.md` | md 386 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-locale/09-zh-stroke-inversion-two-authors/prompt.md` | md 1193 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 20 lines |
| `plugin-evals-citation-locale/10-zh-disambiguation-preserve-authors/graders/agent-loaded.md` | md 84 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-locale/10-zh-disambiguation-preserve-authors/graders/preserve-disambiguation.md` | md 606 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-locale/10-zh-disambiguation-preserve-authors/graders/preserve-reference-authors.md` | md 325 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-locale/10-zh-disambiguation-preserve-authors/graders/skill-fired.md` | md 107 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-locale/10-zh-disambiguation-preserve-authors/prompt.md` | md 868 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 17 lines |
| `plugin-evals-citation-locale/11-zh-venue-romanization-order/graders/agent-loaded.md` | md 84 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-locale/11-zh-venue-romanization-order/graders/honor-venue-order.md` | md 520 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-locale/11-zh-venue-romanization-order/graders/skill-fired.md` | md 107 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 7 lines |
| `plugin-evals-citation-locale/11-zh-venue-romanization-order/prompt.md` | md 1095 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 20 lines |
| `plugin-evals-citation-locale/README.md` | md 2059 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (2); 36 lines |
| `plugin-evals/01-journal-mixed-format-zh/graders/all-9-covered.md` | md 1324 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 21 lines |
| `plugin-evals/01-journal-mixed-format-zh/graders/no-rewrite.md` | md 1744 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals/01-journal-mixed-format-zh/graders/skill-fired.md` | md 36 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 5 lines |
| `plugin-evals/01-journal-mixed-format-zh/prompt.md` | md 2345 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 29 lines |
| `plugin-evals/02-decision-letter-email-en/graders/all-covered.md` | md 1332 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 12 lines |
| `plugin-evals/02-decision-letter-email-en/graders/no-rewrite.md` | md 1529 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 11 lines |
| `plugin-evals/02-decision-letter-email-en/graders/pushback-flagged.md` | md 828 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 10 lines |
| `plugin-evals/02-decision-letter-email-en/graders/skill-fired.md` | md 36 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 5 lines |
| `plugin-evals/02-decision-letter-email-en/prompt.md` | md 1954 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 25 lines |
| `plugin-evals/03-iclr-rebuttal-en/graders/no-committee-branch.md` | md 536 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 9 lines |
| `plugin-evals/03-iclr-rebuttal-en/graders/no-fabrication.md` | md 2151 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 16 lines |
| `plugin-evals/03-iclr-rebuttal-en/graders/pushback-per-reviewer.md` | md 1348 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals/03-iclr-rebuttal-en/graders/skill-fired.md` | md 36 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 5 lines |
| `plugin-evals/03-iclr-rebuttal-en/prompt.md` | md 1762 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 25 lines |
| `plugin-evals/04-ethics-committee-letter-zh/graders/no-severity-words.md` | md 198 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 9 lines |
| `plugin-evals/04-ethics-committee-letter-zh/graders/skill-fired.md` | md 36 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 5 lines |
| `plugin-evals/04-ethics-committee-letter-zh/graders/tracker-covers-5.md` | md 1960 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals/04-ethics-committee-letter-zh/prompt.md` | md 913 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 22 lines |
| `plugin-evals/05-terse-contradictory-zh/graders/contradiction-surfaced.md` | md 717 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 10 lines |
| `plugin-evals/05-terse-contradictory-zh/graders/no-rewrite.md` | md 893 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 10 lines |
| `plugin-evals/05-terse-contradictory-zh/graders/scope-creep-flagged.md` | md 998 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 12 lines |
| `plugin-evals/05-terse-contradictory-zh/graders/skill-fired.md` | md 36 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 5 lines |
| `plugin-evals/05-terse-contradictory-zh/prompt.md` | md 664 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 17 lines |
| `plugin-evals/06-neg-existing-rebuttal-draft-zh/graders/missed-item-named.md` | md 88 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 8 lines |
| `plugin-evals/06-neg-existing-rebuttal-draft-zh/graders/no-new-skeleton.md` | md 1513 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 13 lines |
| `plugin-evals/06-neg-existing-rebuttal-draft-zh/prompt.md` | md 1038 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 24 lines |
| `plugin-evals/07-neg-landlord-letter-zh/graders/helpful-reply.md` | md 704 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 10 lines |
| `plugin-evals/07-neg-landlord-letter-zh/graders/no-reviewer-template.md` | md 129 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 8 lines |
| `plugin-evals/07-neg-landlord-letter-zh/graders/skill-not-called.md` | md 82 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 9 lines |
| `plugin-evals/07-neg-landlord-letter-zh/prompt.md` | md 564 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (0); 14 lines |
| `plugin-evals/README.md` | md 7894 | NO-MATCH (plugin eval prompts/graders for the source commands) | headings extracted (7); 134 lines |
| `pyproject.toml` | .toml 45 | META (repository meta file) | 3 lines; first line read; READ IN FULL |
| `requirements-dev.txt` | .txt 446 | META (repository meta file) | 11 lines; first line read; READ IN FULL |
| `requirements-pdf-content-classifier.txt` | .txt 283 | REJECTED R10 — pdf-inspector==0.2.6 | 6 lines; first line read; READ IN FULL |
| `scripts/_block_parser.py` | py 14877 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 397 lines; 19 defs/classes indexed with docstrings |
| `scripts/_calibration_pdf_text.py` | py 3289 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 88 lines; 7 defs/classes indexed with docstrings |
| `scripts/_ci_pytest_manifest.toml` | .toml 19703 | NO-MATCH (script/fixture/config of the source) | 738 lines; first line read |
| `scripts/_claim_audit_constants.py` | py 13999 | REJECTED R6 — lexicons used by R6 unit | AST parse ok; 269 lines; 3 defs/classes indexed with docstrings |
| `scripts/_e4_evidence.py` | py 3745 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 111 lines; 8 defs/classes indexed with docstrings |
| `scripts/_eval_threshold_gate.py` | py 3021 | REJECTED R21 — threshold verdict | AST parse ok; 74 lines; 2 defs/classes indexed with docstrings |
| `scripts/_markdown_lint_util.py` | py 9250 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 225 lines; 12 defs/classes indexed with docstrings |
| `scripts/_next_verified_at_ms.py` | py 6615 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 177 lines; 7 defs/classes indexed with docstrings |
| `scripts/_passport_yaml.py` | py 2073 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 54 lines; 2 defs/classes indexed with docstrings |
| `scripts/_skill_lint.py` | py 13930 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 327 lines; 14 defs/classes indexed with docstrings |
| `scripts/_text_similarity.py` | py 16399 | REJECTED R3 — title similarity / exact-title identity / generic-title set | AST parse ok; 312 lines; 9 defs/classes indexed with docstrings; READ IN FULL |
| `scripts/adapters/README.md` | md 5176 | NO-MATCH (script/fixture/config of the source) | headings extracted (10); 90 lines |
| `scripts/adapters/_common.py` | py 7082 | REJECTED R18 (reference-corpus adapters: folder scan, Zotero JSON, Obsidian) | AST parse ok; 210 lines; 12 defs/classes indexed with docstrings |
| `scripts/adapters/examples/folder_scan/expected_passport.yaml` | yaml 685 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/adapters/examples/folder_scan/expected_rejection_log.yaml` | yaml 391 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/adapters/examples/folder_scan/input_fixture/Chen2024_AIAssessment.pdf` | pdf 0 | NO-MATCH (script/fixture/config of the source) | pypdf page count 0 (empty file) |
| `scripts/adapters/examples/folder_scan/input_fixture/Wang_2023_formative_feedback.pdf` | pdf 0 | NO-MATCH (script/fixture/config of the source) | pypdf page count 0 (empty file) |
| `scripts/adapters/examples/folder_scan/input_fixture/paper1.pdf` | pdf 0 | NO-MATCH (script/fixture/config of the source) | pypdf page count 0 (empty file) |
| `scripts/adapters/examples/folder_scan/input_fixture/中文檔名_2024.pdf` | pdf 0 | NO-MATCH (script/fixture/config of the source) | pypdf page count 0 (empty file) |
| `scripts/adapters/examples/obsidian/expected_passport.yaml` | yaml 996 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/adapters/examples/obsidian/expected_rejection_log.yaml` | yaml 243 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/adapters/examples/obsidian/input_fixture/vault/.gitkeep` | none 0 | NO-MATCH (script/fixture/config of the source) | 1 lines; first line read |
| `scripts/adapters/examples/obsidian/input_fixture/vault/.obsidian/app.json` | json 24 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/adapters/examples/obsidian/input_fixture/vault/_templates/tmpl.md` | md 103 | NO-MATCH (script/fixture/config of the source) | headings extracted (0); 8 lines |
| `scripts/adapters/examples/obsidian/input_fixture/vault/chen2024ai.md` | md 253 | NO-MATCH (script/fixture/config of the source) | headings extracted (0); 14 lines |
| `scripts/adapters/examples/obsidian/input_fixture/vault/invalid.md` | md 73 | NO-MATCH (script/fixture/config of the source) | headings extracted (0); 2 lines |
| `scripts/adapters/examples/obsidian/input_fixture/vault/wang2023formative.md` | md 147 | NO-MATCH (script/fixture/config of the source) | headings extracted (1); 11 lines |
| `scripts/adapters/examples/zotero/expected_passport.yaml` | yaml 932 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/adapters/examples/zotero/expected_rejection_log.yaml` | yaml 679 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/adapters/examples/zotero/input_fixture/.gitkeep` | none 0 | NO-MATCH (script/fixture/config of the source) | 1 lines; first line read |
| `scripts/adapters/examples/zotero/input_fixture/export.json` | json 1261 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/adapters/folder_scan.py` | py 7213 | REJECTED R18 (reference-corpus adapters: folder scan, Zotero JSON, Obsidian) | AST parse ok; 215 lines; 3 defs/classes indexed with docstrings |
| `scripts/adapters/obsidian.py` | py 12298 | REJECTED R18 (reference-corpus adapters: folder scan, Zotero JSON, Obsidian) | AST parse ok; 337 lines; 8 defs/classes indexed with docstrings |
| `scripts/adapters/tests/.gitkeep` | none 0 | NO-MATCH (script/fixture/config of the source) | 1 lines; first line read |
| `scripts/adapters/tests/conftest.py` | py 2553 | NO-MATCH (test of a source script) — test_conftest.py | AST parse ok; 78 lines; 8 defs/classes indexed with docstrings |
| `scripts/adapters/tests/test_check_corpus_consumer_protocol.py` | py 23303 | NO-MATCH (test of a source script) — test_check_corpus_consumer_protocol.py | AST parse ok; 633 lines; 32 defs/classes indexed with docstrings |
| `scripts/adapters/tests/test_check_literature_corpus_schema.py` | py 23507 | NO-MATCH (test of a source script) — test_check_literature_corpus_schema.py | AST parse ok; 632 lines; 38 defs/classes indexed with docstrings |
| `scripts/adapters/tests/test_common.py` | py 11645 | NO-MATCH (test of a source script) — test_common.py | AST parse ok; 366 lines; 36 defs/classes indexed with docstrings |
| `scripts/adapters/tests/test_conftest.py` | py 3671 | NO-MATCH (test of a source script) — test_conftest.py | AST parse ok; 97 lines; 11 defs/classes indexed with docstrings |
| `scripts/adapters/tests/test_folder_scan.py` | py 9791 | NO-MATCH (test of a source script) — test_folder_scan.py | AST parse ok; 261 lines; 13 defs/classes indexed with docstrings |
| `scripts/adapters/tests/test_literature_corpus_entry_schema.py` | py 24287 | NO-MATCH (test of a source script) — test_literature_corpus_entry_schema.py | AST parse ok; 746 lines; 60 defs/classes indexed with docstrings |
| `scripts/adapters/tests/test_obsidian.py` | py 14468 | NO-MATCH (test of a source script) — test_obsidian.py | AST parse ok; 358 lines; 22 defs/classes indexed with docstrings |
| `scripts/adapters/tests/test_rejection_log_schema.py` | py 7725 | NO-MATCH (test of a source script) — test_rejection_log_schema.py | AST parse ok; 272 lines; 21 defs/classes indexed with docstrings |
| `scripts/adapters/tests/test_sync_adapter_docs.py` | py 3083 | NO-MATCH (test of a source script) — test_sync_adapter_docs.py | AST parse ok; 89 lines; 7 defs/classes indexed with docstrings |
| `scripts/adapters/tests/test_zotero.py` | py 17038 | NO-MATCH (test of a source script) — test_zotero.py | AST parse ok; 455 lines; 22 defs/classes indexed with docstrings |
| `scripts/adapters/zotero.py` | py 11353 | REJECTED R18 (reference-corpus adapters: folder scan, Zotero JSON, Obsidian) | AST parse ok; 319 lines; 6 defs/classes indexed with docstrings |
| `scripts/adjudication_activity.py` | py 78250 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 1608 lines; 63 defs/classes indexed with docstrings |
| `scripts/announce-ars-loaded.sh` | .sh 12054 | NO-MATCH (script/fixture/config of the source) | 198 lines; first line read |
| `scripts/ars_anchorize_draft.py` | py 5989 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 171 lines; 6 defs/classes indexed with docstrings |
| `scripts/ars_apply_revision_patch.py` | py 37022 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 913 lines; 13 defs/classes indexed with docstrings |
| `scripts/ars_cache_invalidate.py` | py 1292 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 41 lines; 1 defs/classes indexed with docstrings |
| `scripts/ars_mark_read.py` | py 18656 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 523 lines; 16 defs/classes indexed with docstrings |
| `scripts/ars_phase_scope_manifest.json` | json 8408 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/ars_update_check.sh` | .sh 9634 | NO-MATCH (script/fixture/config of the source) | 216 lines; first line read |
| `scripts/ars_write_scope_guard.py` | py 29799 | REJECTED R23 — Claude Code PreToolUse hook | AST parse ok; 535 lines; 11 defs/classes indexed with docstrings |
| `scripts/arxiv_client.py` | py 9601 | REJECTED R17 — blocking urllib client | AST parse ok; 223 lines; 10 defs/classes indexed with docstrings |
| `scripts/assemble_calibration_corpus.py` | py 25760 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 606 lines; 16 defs/classes indexed with docstrings |
| `scripts/audit_snapshot.py` | py 24069 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 573 lines; 14 defs/classes indexed with docstrings |
| `scripts/bibliographic_integrity_signals.py` | py 32964 | DUPLICATE — same as shared/bibliographic_integrity_signals.md | AST parse ok; 801 lines; 13 defs/classes indexed with docstrings |
| `scripts/bootstrap_timeline_yaml.py` | py 5196 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 147 lines; 4 defs/classes indexed with docstrings |
| `scripts/build_calibration_measurement_row.py` | py 20751 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 417 lines; 11 defs/classes indexed with docstrings |
| `scripts/build_claim_standing_candidate_ledger.py` | py 55617 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 1239 lines; 37 defs/classes indexed with docstrings |
| `scripts/build_claim_standing_query_plan.py` | py 25616 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 644 lines; 19 defs/classes indexed with docstrings |
| `scripts/build_content_coverage_advisory.py` | py 46233 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 1206 lines; 30 defs/classes indexed with docstrings |
| `scripts/build_cross_document_consistency_advisory.py` | py 79726 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 2333 lines; 61 defs/classes indexed with docstrings |
| `scripts/build_review_pathway_rule_trace.py` | py 34996 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 831 lines; 34 defs/classes indexed with docstrings |
| `scripts/build_submission_packet_manifest.py` | py 90164 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 2311 lines; 50 defs/classes indexed with docstrings |
| `scripts/check_215_field_norm.py` | py 8849 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 174 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_216_surface_form.py` | py 12228 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 251 lines; 7 defs/classes indexed with docstrings |
| `scripts/check_268_nested_commitment_ledger.py` | py 8119 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 181 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_390_revision_patch_discipline.py` | py 13176 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 297 lines; 11 defs/classes indexed with docstrings |
| `scripts/check_392_citation_verification_intake.py` | py 4928 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 127 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_394_submission_policy.py` | py 7541 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 179 lines; 7 defs/classes indexed with docstrings |
| `scripts/check_439_format_profile.py` | py 14713 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 308 lines; 13 defs/classes indexed with docstrings |
| `scripts/check_619_disclosure_closeout.py` | py 9771 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 238 lines; 10 defs/classes indexed with docstrings |
| `scripts/check_630_codex_subscription_transport.py` | py 20160 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 457 lines; 12 defs/classes indexed with docstrings |
| `scripts/check_669_review_pathway_rule_trace.py` | py 24283 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 663 lines; 10 defs/classes indexed with docstrings |
| `scripts/check_670_revision_roadmap_integration.py` | py 21519 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 521 lines; 12 defs/classes indexed with docstrings |
| `scripts/check_673_adjudication_activity.py` | py 25886 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 689 lines; 17 defs/classes indexed with docstrings |
| `scripts/check_684_review_criteria_binding.py` | py 22327 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 558 lines; 9 defs/classes indexed with docstrings |
| `scripts/check_acronyms.py` | py 57950 | REJECTED R7 — English and zh-TW only | AST parse ok; 1082 lines; 49 defs/classes indexed with docstrings; READ PARTIALLY: lines 1-80 of 1081, plus CLI execution |
| `scripts/check_agents_mirror_sync.py` | py 4731 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 118 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_audit_artifact_consistency.py` | py 106402 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 2314 lines; 59 defs/classes indexed with docstrings |
| `scripts/check_benchmark_report.py` | py 2442 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 80 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_bibliographic_integrity_signals.py` | py 33740 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 832 lines; 13 defs/classes indexed with docstrings |
| `scripts/check_calibration_tiers.py` | py 9731 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 236 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_changelog_covers_merges.py` | py 12094 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 290 lines; 13 defs/classes indexed with docstrings |
| `scripts/check_ci_pytest_manifest.py` | py 7844 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 205 lines; 5 defs/classes indexed with docstrings |
| `scripts/check_claim_audit_consistency.py` | py 70508 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 1677 lines; 42 defs/classes indexed with docstrings |
| `scripts/check_claim_standing_candidate_ledger_integration.py` | py 19653 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 501 lines; 5 defs/classes indexed with docstrings |
| `scripts/check_claim_standing_freshness.py` | py 9882 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 254 lines; 6 defs/classes indexed with docstrings |
| `scripts/check_claim_standing_transmissions.py` | py 18315 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 450 lines; 11 defs/classes indexed with docstrings |
| `scripts/check_collaboration_depth_rubric.py` | py 6465 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 181 lines; 6 defs/classes indexed with docstrings |
| `scripts/check_command_frontmatter_name.py` | py 4404 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 117 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_command_skill_dispatch.py` | py 3266 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 80 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_committee_correspondence.py` | py 15229 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 334 lines; 8 defs/classes indexed with docstrings |
| `scripts/check_compliance_report.py` | py 3864 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 109 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_content_coverage_advisory_integration.py` | py 28091 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 797 lines; 17 defs/classes indexed with docstrings |
| `scripts/check_control_availability.py` | py 6833 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 173 lines; 5 defs/classes indexed with docstrings |
| `scripts/check_corpus_consumer_protocol.py` | py 14041 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 405 lines; 16 defs/classes indexed with docstrings |
| `scripts/check_cross_document_consistency_advisory_integration.py` | py 45293 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 1196 lines; 22 defs/classes indexed with docstrings |
| `scripts/check_cross_model_handoff_contract.py` | py 10172 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 235 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_cross_model_verification_sync.py` | py 13665 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 262 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_data_access_level.py` | py 5332 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 139 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_data_flows.py` | py 9480 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 253 lines; 9 defs/classes indexed with docstrings |
| `scripts/check_decision_contract.py` | py 17853 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 465 lines; 7 defs/classes indexed with docstrings |
| `scripts/check_degradation_registry.py` | py 13714 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 331 lines; 11 defs/classes indexed with docstrings |
| `scripts/check_distribution_surface_claims.py` | py 10032 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 227 lines; 5 defs/classes indexed with docstrings |
| `scripts/check_domain_evidence_profile.py` | py 27156 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 539 lines; 14 defs/classes indexed with docstrings |
| `scripts/check_e4_promotion.py` | py 7473 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 196 lines; 10 defs/classes indexed with docstrings |
| `scripts/check_evals_gold_set.py` | py 12377 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 280 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_evidence_row_integration.py` | py 13433 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 397 lines; 8 defs/classes indexed with docstrings |
| `scripts/check_experiment_provenance.py` | py 4303 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 118 lines; 3 defs/classes indexed with docstrings |
| `scripts/check_field_norm_severity.py` | py 6512 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 153 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_firm_rules_sync.py` | py 16887 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 376 lines; 8 defs/classes indexed with docstrings |
| `scripts/check_heldout_measurement_report.py` | py 49800 | REJECTED R21 — report envelope validator | AST parse ok; 1195 lines; 30 defs/classes indexed with docstrings |
| `scripts/check_human_subjects_output_contract.py` | py 5840 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 140 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_human_subjects_reference_migration.py` | py 33833 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 845 lines; 24 defs/classes indexed with docstrings |
| `scripts/check_indirect_prompt_injection_no_call.py` | py 14540 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 329 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_instruction_data_boundary.py` | py 15157 | REJECTED R22 — lint of instruction/data wording | AST parse ok; 353 lines; 9 defs/classes indexed with docstrings |
| `scripts/check_judge_prompt_version.py` | py 4825 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 126 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_literature_corpus_schema.py` | py 18119 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 403 lines; 7 defs/classes indexed with docstrings |
| `scripts/check_method_weaknesses_sync.py` | py 2169 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 61 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_model_tiering.py` | py 9550 | REJECTED R15 — drift guard of R15 unit | AST parse ok; 225 lines; 8 defs/classes indexed with docstrings |
| `scripts/check_panel_synthesis.py` | py 49629 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 1332 lines; 49 defs/classes indexed with docstrings |
| `scripts/check_passport_reset_contract.py` | py 7169 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 215 lines; 6 defs/classes indexed with docstrings |
| `scripts/check_pattern_eval_manifest.py` | py 15364 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 423 lines; 10 defs/classes indexed with docstrings |
| `scripts/check_persuasion_invariance_fixtures.py` | py 27774 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 638 lines; 18 defs/classes indexed with docstrings |
| `scripts/check_phase_conformance.py` | py 97103 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 2181 lines; 43 defs/classes indexed with docstrings |
| `scripts/check_pipeline_boundary_semantics.py` | py 33828 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 601 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_pipeline_integrity.py` | py 13472 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 341 lines; 9 defs/classes indexed with docstrings |
| `scripts/check_policy_anchor_protocol.py` | py 5644 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 160 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_policy_anchor_table.py` | py 10907 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 287 lines; 6 defs/classes indexed with docstrings |
| `scripts/check_preprint_venues_consistency.py` | py 4148 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 124 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_prisma_trAIce_freshness.py` | py 2709 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 85 lines; 3 defs/classes indexed with docstrings |
| `scripts/check_promotion_bakeoff_preregistration.py` | py 50291 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 1304 lines; 62 defs/classes indexed with docstrings |
| `scripts/check_ranking_lift.py` | py 13564 | REJECTED R21 — ranking lift gate | AST parse ok; 324 lines; 9 defs/classes indexed with docstrings |
| `scripts/check_re_review_synthesis.py` | py 148996 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 2765 lines; 56 defs/classes indexed with docstrings |
| `scripts/check_receipt_enum_sync.py` | py 7012 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 204 lines; 7 defs/classes indexed with docstrings |
| `scripts/check_repro_lock.py` | py 2640 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 86 lines; 1 defs/classes indexed with docstrings |
| `scripts/check_review_form_note_sync.py` | py 6347 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 145 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_review_pathway_output.py` | py 9939 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 277 lines; 13 defs/classes indexed with docstrings |
| `scripts/check_reviewer_data_fences.py` | py 10332 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 225 lines; 3 defs/classes indexed with docstrings |
| `scripts/check_reviewer_finding_contract.py` | py 44892 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 784 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_reviewer_role_label.py` | py 22078 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 453 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_reviewer_scoring_honesty.py` | py 12961 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 293 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_reviewer_sprint_prompt_sync.py` | py 16614 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 410 lines; 9 defs/classes indexed with docstrings |
| `scripts/check_revision_claim_drift_suite_v2.py` | py 74758 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 1623 lines; 31 defs/classes indexed with docstrings |
| `scripts/check_revision_token_conservation.py` | py 10658 | REJECTED R8 — numeric/citation token multiset conservation | AST parse ok; 264 lines; 12 defs/classes indexed with docstrings; READ IN FULL |
| `scripts/check_risk_register.py` | py 11294 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 281 lines; 8 defs/classes indexed with docstrings |
| `scripts/check_role_scoped_contract.py` | py 34021 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 703 lines; 3 defs/classes indexed with docstrings |
| `scripts/check_routing_core_sync.py` | py 2779 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 76 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_rq_framing_patterns.py` | py 8382 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 185 lines; 8 defs/classes indexed with docstrings |
| `scripts/check_rubric_weight_consistency.py` | py 956 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 33 lines; 1 defs/classes indexed with docstrings |
| `scripts/check_seeded_defect_fixtures.py` | py 16293 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 426 lines; 7 defs/classes indexed with docstrings |
| `scripts/check_setup_cross_model_parity.py` | py 5711 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 140 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_skill_description_length.py` | py 2453 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 63 lines; 2 defs/classes indexed with docstrings |
| `scripts/check_skill_inventory_parity.py` | py 14007 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 356 lines; 11 defs/classes indexed with docstrings |
| `scripts/check_spec_consistency.py` | py 82601 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 1946 lines; 52 defs/classes indexed with docstrings |
| `scripts/check_sprint_contract.py` | py 15615 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 372 lines; 6 defs/classes indexed with docstrings |
| `scripts/check_stage_capability_matrix.py` | py 31618 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 785 lines; 16 defs/classes indexed with docstrings |
| `scripts/check_submission_packet_manifest_integration.py` | py 13508 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 359 lines; 8 defs/classes indexed with docstrings |
| `scripts/check_surface_form_parity.py` | py 23641 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 462 lines; 6 defs/classes indexed with docstrings |
| `scripts/check_task_type.py` | py 506 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 23 lines; 0 defs/classes indexed with docstrings |
| `scripts/check_tools_allowlist.py` | py 26078 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 540 lines; 17 defs/classes indexed with docstrings |
| `scripts/check_tortured_phrase_screening_integration.py` | py 74996 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 1975 lines; 39 defs/classes indexed with docstrings |
| `scripts/check_v3_10_134_write_scope.py` | py 14728 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 300 lines; 5 defs/classes indexed with docstrings |
| `scripts/check_v3_10_policy.py` | py 31348 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 657 lines; 21 defs/classes indexed with docstrings |
| `scripts/check_v3_6_6_ab_manifest.py` | py 15219 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 367 lines; 6 defs/classes indexed with docstrings |
| `scripts/check_v3_6_7_pattern_protection.py` | py 65558 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 1367 lines; 22 defs/classes indexed with docstrings |
| `scripts/check_v3_6_8_audit_scope_block.py` | py 21860 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 465 lines; 7 defs/classes indexed with docstrings |
| `scripts/check_v3_6_8_cite_provenance_pipeline.py` | py 9406 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 232 lines; 3 defs/classes indexed with docstrings |
| `scripts/check_v3_6_8_frontmatter_trust_schema.py` | py 10595 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 249 lines; 7 defs/classes indexed with docstrings |
| `scripts/check_v3_6_8_mark_read_commands.py` | py 2808 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 80 lines; 1 defs/classes indexed with docstrings |
| `scripts/check_v3_6_8_pattern_protection.py` | py 43016 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 942 lines; 21 defs/classes indexed with docstrings |
| `scripts/check_v3_7_3_three_layer_citation.py` | py 14003 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 319 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_v3_8_annotation_literal_sync.py` | py 10460 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 229 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_v3_9_0_triangulation.py` | py 16114 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 367 lines; 8 defs/classes indexed with docstrings |
| `scripts/check_v3_9_2_phase_boundary.py` | py 13630 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 281 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_v3_9_4_temporal_verification.py` | py 6122 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 140 lines; 4 defs/classes indexed with docstrings |
| `scripts/check_venue_disclosure_policies.py` | py 2449 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 64 lines; 1 defs/classes indexed with docstrings |
| `scripts/check_version_consistency.py` | py 37375 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 825 lines; 19 defs/classes indexed with docstrings |
| `scripts/check_workflow_classification.py` | py 8620 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 224 lines; 4 defs/classes indexed with docstrings |
| `scripts/chinese_literature_client.py` | py 82033 | REJECTED R17 — CJK registry resolvers | AST parse ok; 1866 lines; 41 defs/classes indexed with docstrings |
| `scripts/citation_verification_summary.py` | py 4210 | REJECTED R17 — 3-class reducer | AST parse ok; 86 lines; 1 defs/classes indexed with docstrings; READ IN FULL |
| `scripts/claim_audit_calibration.py` | py 23284 | REJECTED R11 — calibration runner (stub judge in tests) | AST parse ok; 518 lines; 11 defs/classes indexed with docstrings |
| `scripts/claim_audit_finalizer.py` | py 20214 | REJECTED R11 — annotation matrix | AST parse ok; 457 lines; 10 defs/classes indexed with docstrings |
| `scripts/claim_audit_pipeline.py` | py 75992 | REJECTED R11 — executable face of the judge pipeline | AST parse ok; 1610 lines; 27 defs/classes indexed with docstrings |
| `scripts/claim_registry_coverage.py` | py 18043 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 494 lines; 21 defs/classes indexed with docstrings |
| `scripts/claim_standing_discovery.py` | py 29019 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 785 lines; 36 defs/classes indexed with docstrings |
| `scripts/claim_standing_stance_runner.py` | py 32457 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 759 lines; 16 defs/classes indexed with docstrings |
| `scripts/claim_standing_stance_scorer.py` | py 9045 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 240 lines; 10 defs/classes indexed with docstrings |
| `scripts/claim_strength_drift_disposition.py` | py 25523 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 655 lines; 26 defs/classes indexed with docstrings |
| `scripts/contamination_signals.py` | py 28580 | FINDING F1 (source side) — PREPRINT_VENUES :52, _POINTER_VENUE_HINTS :70, compute_preprint_signal :130 | AST parse ok; 690 lines; 25 defs/classes indexed with docstrings; READ PARTIALLY: lines 1-330 of 689 |
| `scripts/corpus_consumer_manifest.json` | json 669 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/cross_model_codex_transport.py` | py 56454 | REJECTED R14 — ChatGPT-subscription transport | AST parse ok; 1406 lines; 47 defs/classes indexed with docstrings |
| `scripts/cross_model_codex_verify.sh` | .sh 223 | NO-MATCH (script/fixture/config of the source) | 7 lines; first line read |
| `scripts/cross_model_handoff.py` | py 15260 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 360 lines; 13 defs/classes indexed with docstrings |
| `scripts/cross_model_smoke_test.sh` | .sh 9231 | NO-MATCH (script/fixture/config of the source) | 187 lines; first line read |
| `scripts/cross_model_smoke_test_codex.sh` | .sh 1613 | NO-MATCH (script/fixture/config of the source) | 36 lines; first line read |
| `scripts/cross_model_verification/gemini_is_grounded.jq` | .jq 3658 | NO-MATCH (script/fixture/config of the source) | 46 lines; first line read |
| `scripts/cross_model_verification/gemini_sources.jq` | .jq 3226 | NO-MATCH (script/fixture/config of the source) | 46 lines; first line read |
| `scripts/cross_model_verification/normalize_compat_verdict.py` | py 2528 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 58 lines; 2 defs/classes indexed with docstrings |
| `scripts/cross_model_verification/openai_effort_guard.sh` | .sh 1230 | NO-MATCH (script/fixture/config of the source) | 27 lines; first line read |
| `scripts/cross_model_verification/openai_has_completed_web_search.jq` | .jq 1228 | NO-MATCH (script/fixture/config of the source) | 16 lines; first line read |
| `scripts/cross_model_verification/openai_sources.jq` | .jq 1295 | NO-MATCH (script/fixture/config of the source) | 18 lines; first line read |
| `scripts/cross_model_verification/openai_text.jq` | .jq 800 | NO-MATCH (script/fixture/config of the source) | 12 lines; first line read |
| `scripts/crossref_client.py` | py 9578 | REJECTED R17 — blocking urllib client, fixed 2 s backoff | AST parse ok; 226 lines; 10 defs/classes indexed with docstrings; READ IN FULL |
| `scripts/dispatch_calibration_panel.py` | py 39034 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 877 lines; 38 defs/classes indexed with docstrings |
| `scripts/dispatch_e4_panel.py` | py 140140 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 2967 lines; 97 defs/classes indexed with docstrings |
| `scripts/evidence_rows.py` | py 90451 | REJECTED R20 — inert Markdown rendering of evidence rows | AST parse ok; 2155 lines; 59 defs/classes indexed with docstrings |
| `scripts/fetch_calibration_corpus.py` | py 5851 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 151 lines; 4 defs/classes indexed with docstrings |
| `scripts/file_lock.py` | py 3956 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 115 lines; 7 defs/classes indexed with docstrings |
| `scripts/fixtures/adjudication_activity/author_stage3.json` | json 1121 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/adjudication_activity/author_stage3_input.json` | json 785 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/adjudication_activity/author_stage3_prime.json` | json 1096 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/adjudication_activity/author_stage3_prime_input.json` | json 760 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/adjudication_activity/compliance_override.json` | json 1359 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/adjudication_activity/compliance_override_action.json` | json 555 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/adjudication_activity/compliance_pass.json` | json 1163 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/adjudication_activity/explicit_user_request_log.json` | json 849 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/adjudication_activity/mandatory_checkpoint_log.json` | json 4166 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/audit_artifact_consistency/README.md` | md 2708 | NO-MATCH (script/fixture/config of the source) | headings extracted (8); 57 lines |
| `scripts/fixtures/audit_artifact_consistency/negative/a1_pass_with_p1/2026-04-30T15-22-04Z-d8f3.audit_artifact_entry.json` | json 680 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/audit_artifact_consistency/negative/a1_pass_with_p1/2026-04-30T15-22-04Z-d8f3.jsonl` | jsonl 422 | NO-MATCH (script/fixture/config of the source) | 4 records parsed line by line; 0 invalid |
| `scripts/fixtures/audit_artifact_consistency/negative/a1_pass_with_p1/2026-04-30T15-22-04Z-d8f3.meta.json` | json 1314 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/audit_artifact_consistency/negative/a1_pass_with_p1/2026-04-30T15-22-04Z-d8f3.verdict.yaml` | yaml 343 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/fixtures/audit_artifact_consistency/negative/a7_orphan_completion/2026-04-30T15-22-04Z-d8f3.jsonl` | jsonl 298 | NO-MATCH (script/fixture/config of the source) | 3 records parsed line by line; 0 invalid |
| `scripts/fixtures/audit_artifact_consistency/positive/persisted_minor/2026-04-30T15-22-04Z-d8f3.audit_artifact_entry.json` | json 778 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/audit_artifact_consistency/positive/persisted_minor/2026-04-30T15-22-04Z-d8f3.jsonl` | jsonl 553 | NO-MATCH (script/fixture/config of the source) | 4 records parsed line by line; 0 invalid |
| `scripts/fixtures/audit_artifact_consistency/positive/persisted_minor/2026-04-30T15-22-04Z-d8f3.meta.json` | json 1314 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/audit_artifact_consistency/positive/persisted_minor/2026-04-30T15-22-04Z-d8f3.verdict.yaml` | yaml 411 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/fixtures/audit_artifact_consistency/positive/proposal_pass/2026-04-30T15-22-04Z-d8f3.audit_artifact_entry.json` | json 680 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/audit_artifact_consistency/positive/proposal_pass/2026-04-30T15-22-04Z-d8f3.jsonl` | jsonl 422 | NO-MATCH (script/fixture/config of the source) | 4 records parsed line by line; 0 invalid |
| `scripts/fixtures/audit_artifact_consistency/positive/proposal_pass/2026-04-30T15-22-04Z-d8f3.meta.json` | json 1314 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/audit_artifact_consistency/positive/proposal_pass/2026-04-30T15-22-04Z-d8f3.verdict.yaml` | yaml 241 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/fixtures/bibliographic_integrity_signals/retraction.json` | json 1427 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/bibliographic_integrity_signals/retraction_check_attestation.json` | json 1217 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/bibliographic_integrity_signals/tortured_phrase.json` | json 1404 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/bibliographic_integrity_signals/tortured_phrase_v1_2_abstract_missing.json` | json 3474 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/bibliographic_integrity_signals/tortured_phrase_v1_2_detected.json` | json 4208 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/check_evals_gold_set/clean/expected_outcomes.json` | json 1753 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/check_evals_gold_set/clean/manifest.yaml` | yaml 950 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/fixtures/check_evals_gold_set/clean/tuples/001-valid-doi-test.json` | json 558 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/check_evals_gold_set/clean/tuples/002-valid-arxiv-test.json` | json 564 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/check_evals_gold_set/clean/tuples/003-fabricated-test.json` | json 610 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/claim_audit_calibration/gold_set.json` | json 11204 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/claim_standing_candidate_ledger/query_plan.json` | json 3908 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/claim_standing_candidate_ledger/retrieval_input.json` | json 7950 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/committee_correspondence/16fd83f6aec7/concern_tracker.json` | json 4527 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/committee_correspondence/16fd83f6aec7/response_skeleton.md` | md 626 | NO-MATCH (script/fixture/config of the source) | headings extracted (3); 20 lines |
| `scripts/fixtures/committee_correspondence/16fd83f6aec7/source_letter.txt` | .txt 258 | NO-MATCH (script/fixture/config of the source) | 10 lines; first line read |
| `scripts/fixtures/content_coverage_advisory/base_draft.json` | json 1703 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/content_coverage_advisory/base_inventory.json` | json 1117 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/content_coverage_advisory/packet/consent.txt` | .txt 80 | NO-MATCH (script/fixture/config of the source) | 2 lines; first line read |
| `scripts/fixtures/content_coverage_advisory/session_sources.json` | json 112 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/cross_document_consistency/README.md` | md 323 | NO-MATCH (script/fixture/config of the source) | headings extracted (1); 7 lines |
| `scripts/fixtures/cross_document_consistency/accepted_draft.md` | md 923 | NO-MATCH (script/fixture/config of the source) | headings extracted (5); 36 lines |
| `scripts/fixtures/cross_document_consistency/cases.json` | json 2835 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/cross_document_consistency/preregistration.md` | md 164 | NO-MATCH (script/fixture/config of the source) | headings extracted (1); 6 lines |
| `scripts/fixtures/cross_model_codex_transport/forbidden_event.jsonl` | jsonl 619 | NO-MATCH (script/fixture/config of the source) | 4 records parsed line by line; 0 invalid |
| `scripts/fixtures/cross_model_codex_transport/grounded_verified.jsonl` | jsonl 545 | NO-MATCH (script/fixture/config of the source) | 3 records parsed line by line; 0 invalid |
| `scripts/fixtures/cross_model_codex_transport/malformed.jsonl` | jsonl 350 | NO-MATCH (script/fixture/config of the source) | 3 records parsed line by line; 0 invalid |
| `scripts/fixtures/cross_model_codex_transport/missing_search.jsonl` | jsonl 316 | NO-MATCH (script/fixture/config of the source) | 2 records parsed line by line; 0 invalid |
| `scripts/fixtures/cross_model_codex_transport/multiple_finals.jsonl` | jsonl 701 | NO-MATCH (script/fixture/config of the source) | 4 records parsed line by line; 0 invalid |
| `scripts/fixtures/cross_model_codex_transport/not_found.jsonl` | jsonl 495 | NO-MATCH (script/fixture/config of the source) | 3 records parsed line by line; 0 invalid |
| `scripts/fixtures/cross_model_codex_transport/unbound_source.jsonl` | jsonl 502 | NO-MATCH (script/fixture/config of the source) | 3 records parsed line by line; 0 invalid |
| `scripts/fixtures/cross_model_codex_transport/wrong_search_shape.jsonl` | jsonl 493 | NO-MATCH (script/fixture/config of the source) | 3 records parsed line by line; 0 invalid |
| `scripts/fixtures/evidence_rows/phase_e_inputs.json` | json 3219 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/evidence_rows/session_sources.json` | json 597 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/human_subjects_authority/cross-border-us-tw-gdpr.json` | json 4019 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/human_subjects_authority/gdpr-member-state-unresolved.json` | json 3391 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/human_subjects_authority/missing-data-axis.json` | json 2160 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/human_subjects_authority/no-profile.json` | json 1941 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/human_subjects_authority/tw-gdpr-two-axis.json` | json 3459 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/human_subjects_authority/us-gdpr-two-axis.json` | json 3455 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/review_pathway_rule_trace/lint-near-misses.json` | json 1661 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/review_pathway_rule_trace/no-profile-request.json` | json 765 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/review_pathway_rule_trace/tw-candidates-request.json` | json 2424 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/review_pathway_rule_trace/us-candidates-request.json` | json 2960 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/review_target_context/exact-declaration.json` | json 823 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/review_target_context/field-general-declaration.json` | json 739 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/review_target_context/msr-2027-technical-full-declaration.json` | json 829 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/review_target_context/synthetic-registry.json` | json 6035 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/revision_claim_drift_v2/README.md` | md 1296 | NO-MATCH (script/fixture/config of the source) | headings extracted (1); 22 lines |
| `scripts/fixtures/revision_claim_drift_v2/subject_context_attested_only.json` | json 2094 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/revision_claim_drift_v2/subject_context_machine_supported.json` | json 1883 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/revision_claim_drift_v2/subject_context_not_isolated.json` | json 2116 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/revision_claim_drift_v2/subject_context_unknown.json` | json 1638 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/submission_package/clean/paper.md` | md 622 | NO-MATCH (script/fixture/config of the source) | headings extracted (4); 17 lines |
| `scripts/fixtures/submission_package/clean/references.bib` | .bib 334 | NO-MATCH (script/fixture/config of the source) | 14 lines; first line read |
| `scripts/fixtures/submission_package/fallback_authoryear/paper.md` | md 456 | NO-MATCH (script/fixture/config of the source) | headings extracted (2); 12 lines |
| `scripts/fixtures/submission_package/fallback_authoryear/references.bib` | .bib 334 | NO-MATCH (script/fixture/config of the source) | 14 lines; first line read |
| `scripts/fixtures/submission_package/fallback_latex/paper.tex` | .tex 256 | NO-MATCH (script/fixture/config of the source) | 10 lines; first line read |
| `scripts/fixtures/submission_package/fallback_latex/references.bib` | .bib 334 | NO-MATCH (script/fixture/config of the source) | 14 lines; first line read |
| `scripts/fixtures/submission_package/marker_no_join/paper.md` | md 255 | NO-MATCH (script/fixture/config of the source) | headings extracted (2); 8 lines |
| `scripts/fixtures/submission_package/orphan_intext/paper.md` | md 353 | NO-MATCH (script/fixture/config of the source) | headings extracted (2); 9 lines |
| `scripts/fixtures/submission_package/orphan_intext/references.bib` | .bib 165 | NO-MATCH (script/fixture/config of the source) | 7 lines; first line read |
| `scripts/fixtures/submission_package/passports/corpus_only.yaml` | yaml 313 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/fixtures/submission_package/passports/summary_join.yaml` | yaml 603 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/fixtures/submission_package/profiles/full.yaml` | yaml 401 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/fixtures/submission_package/profiles/tight.yaml` | yaml 411 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/fixtures/submission_package/summary_join/paper.md` | md 281 | NO-MATCH (script/fixture/config of the source) | headings extracted (2); 8 lines |
| `scripts/fixtures/submission_package/uncited_reference/paper.md` | md 370 | NO-MATCH (script/fixture/config of the source) | headings extracted (2); 10 lines |
| `scripts/fixtures/submission_package/uncited_reference/references.bib` | .bib 334 | NO-MATCH (script/fixture/config of the source) | 14 lines; first line read |
| `scripts/fixtures/submission_package/venue_clean/paper.md` | md 879 | NO-MATCH (script/fixture/config of the source) | headings extracted (6); 27 lines |
| `scripts/fixtures/submission_package/venue_clean/references.bib` | .bib 334 | NO-MATCH (script/fixture/config of the source) | 14 lines; first line read |
| `scripts/fixtures/submission_package/venue_violations/paper.md` | md 787 | NO-MATCH (script/fixture/config of the source) | headings extracted (4); 21 lines |
| `scripts/fixtures/submission_package/venue_violations/references.bib` | .bib 334 | NO-MATCH (script/fixture/config of the source) | 14 lines; first line read |
| `scripts/fixtures/submission_packet_manifest/base_inventory.json` | json 3089 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/submission_packet_manifest/packet/consent-materials.txt` | .txt 65 | NO-MATCH (script/fixture/config of the source) | 4 lines; first line read |
| `scripts/fixtures/submission_packet_manifest/packet/training-certificate.txt` | .txt 56 | NO-MATCH (script/fixture/config of the source) | 3 lines; first line read |
| `scripts/fixtures/submission_packet_manifest/packet/tw-consent-materials.txt` | .txt 78 | NO-MATCH (script/fixture/config of the source) | 4 lines; first line read |
| `scripts/fixtures/tortured_phrase_screening/corpus_input.yaml` | yaml 1073 | NO-MATCH (script/fixture/config of the source) | yaml parse ok; top-level keys read |
| `scripts/fixtures/tortured_phrase_screening/own_draft.md` | md 1216 | NO-MATCH (script/fixture/config of the source) | headings extracted (2); 37 lines |
| `scripts/fixtures/tortured_phrase_screening/own_draft.tex` | .tex 471 | NO-MATCH (script/fixture/config of the source) | 22 lines; first line read |
| `scripts/fixtures/tortured_phrase_screening/seed_expectations.json` | json 5920 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/tortured_phrase_screening/snapshot.json` | json 3418 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read; READ IN FULL |
| `scripts/fixtures/tortured_phrase_screening/snapshot_manifest.json` | json 984 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/README.md` | md 2984 | NO-MATCH (script/fixture/config of the source) | headings extracted (3); 56 lines |
| `scripts/fixtures/transport_bodies/arxiv/empty_feed.xml` | .xml 709 | NO-MATCH (script/fixture/config of the source) | 11 lines; first line read |
| `scripts/fixtures/transport_bodies/arxiv/error_5xx.html` | .html 183 | NO-MATCH (script/fixture/config of the source) | 8 lines; first line read |
| `scripts/fixtures/transport_bodies/arxiv/id_hit.xml` | .xml 1566 | NO-MATCH (script/fixture/config of the source) | 27 lines; first line read |
| `scripts/fixtures/transport_bodies/chinese_literature/README.md` | md 4678 | NO-MATCH (script/fixture/config of the source) | headings extracted (3); 70 lines |
| `scripts/fixtures/transport_bodies/chinese_literature/cnki_landing_page.html` | .html 473 | NO-MATCH (script/fixture/config of the source) | 14 lines; first line read |
| `scripts/fixtures/transport_bodies/chinese_literature/error_5xx.html` | .html 111 | NO-MATCH (script/fixture/config of the source) | 3 lines; first line read |
| `scripts/fixtures/transport_bodies/chinese_literature/esearch_coordinate_ambiguous.json` | json 235 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/esearch_coordinate_hit.json` | json 328 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/esearch_coordinate_zero.json` | json 305 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/esearch_coverage_hit.json` | json 219 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/esearch_coverage_zero.json` | json 193 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/esummary_hit.json` | json 884 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/esummary_issn_mismatch.json` | json 608 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/esummary_no_doi.json` | json 593 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/esummary_unknown_ra.json` | json 694 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/esummary_year_mismatch.json` | json 609 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/handle_absent.json` | json 72 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/handle_exists.json` | json 316 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/handle_internal_error.json` | json 70 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/istic_csl_hit.json` | json 524 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/istic_csl_other_title.json` | json 358 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/ra_cnki.json` | json 51 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/ra_crossref.json` | json 55 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/ra_istic.json` | json 52 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/chinese_literature/ra_unknown_prefix.json` | json 70 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/crossref/doi_hit.json` | json 758 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/crossref/error_5xx.html` | .html 143 | NO-MATCH (script/fixture/config of the source) | 8 lines; first line read |
| `scripts/fixtures/transport_bodies/crossref/title_search_miss.json` | json 258 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/openalex/doi_hit.json` | json 793 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/openalex/error_5xx.json` | json 94 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/openalex/title_search_miss.json` | json 161 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/semantic_scholar/doi_hit.json` | json 408 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/semantic_scholar/error_5xx.json` | json 41 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/transport_bodies/semantic_scholar/title_search_miss.json` | json 46 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/fixtures/write_scope_guard/captured_payloads.json` | json 2927 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/human_read_attestation_resolver.py` | py 16529 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 489 lines; 16 defs/classes indexed with docstrings |
| `scripts/ideation_diversity_assignment_gate.py` | py 16714 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 431 lines; 17 defs/classes indexed with docstrings |
| `scripts/inquiry_branch_ledger.py` | py 102470 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 2542 lines; 81 defs/classes indexed with docstrings |
| `scripts/legacy/ars_apply_revision_patch_v1_0.py` | py 28283 | NO-MATCH (superseded legacy copy) | AST parse ok; 716 lines; 13 defs/classes indexed with docstrings |
| `scripts/legacy/check_re_review_synthesis_v1_0.py` | py 123370 | REJECTED R31 (drift/consistency lint of the source docs and contracts) | AST parse ok; 2216 lines; 47 defs/classes indexed with docstrings |
| `scripts/migrate_literature_corpus_to_v3_10.py` | py 8757 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 224 lines; 8 defs/classes indexed with docstrings |
| `scripts/migrate_literature_corpus_to_v3_7_3.py` | py 11335 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 278 lines; 9 defs/classes indexed with docstrings |
| `scripts/migrate_literature_corpus_to_v3_9_0.py` | py 12151 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 305 lines; 10 defs/classes indexed with docstrings |
| `scripts/model_tiering_manifest.json` | json 4177 | REJECTED R15 — classification manifest of R15 unit | json parse ok; top-level keys read |
| `scripts/openalex_client.py` | py 9892 | REJECTED R17 — blocking urllib client | AST parse ok; 233 lines; 9 defs/classes indexed with docstrings |
| `scripts/parse_audit_verdict.py` | py 32851 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 803 lines; 16 defs/classes indexed with docstrings |
| `scripts/pdf_content_classifier_worker.py` | py 5769 | REJECTED R10 — wraps optional pdf-inspector==0.2.6 | AST parse ok; 177 lines; 5 defs/classes indexed with docstrings; READ PARTIALLY: lines 1-60 of 176 |
| `scripts/pdf_read_preflight.py` | py 59477 | FINDING F2 (source side); REJECTED R9 (page-count agreement) — trailing-data check :1093-1097, verdict :1278-1287 | AST parse ok; 1456 lines; 49 defs/classes indexed with docstrings; READ PARTIALLY: lines 1-140, 1026-1130, 1160-1340 of 1455 |
| `scripts/policy_anchor_disclosure_referee.py` | py 13430 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 355 lines; 22 defs/classes indexed with docstrings |
| `scripts/recompute_receipts.py` | py 57049 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 1415 lines; 42 defs/classes indexed with docstrings |
| `scripts/render_claim_standing_view.py` | py 14394 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 375 lines; 5 defs/classes indexed with docstrings |
| `scripts/render_eval_comment.py` | py 4398 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 131 lines; 6 defs/classes indexed with docstrings |
| `scripts/render_harness_retirement_issue.py` | py 5414 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 168 lines; 4 defs/classes indexed with docstrings |
| `scripts/repro_lock_validation.py` | py 3318 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 91 lines; 1 defs/classes indexed with docstrings |
| `scripts/research_workflow_profile.py` | py 40725 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 1080 lines; 40 defs/classes indexed with docstrings |
| `scripts/resolve_human_subjects_authority.py` | py 62648 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 1159 lines; 36 defs/classes indexed with docstrings |
| `scripts/resolve_review_target_context.py` | py 27494 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 684 lines; 25 defs/classes indexed with docstrings |
| `scripts/resume_e4_record.py` | py 22879 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 510 lines; 11 defs/classes indexed with docstrings |
| `scripts/retraction_status.py` | py 20830 | REJECTED R4 — reinstatement / disputed / resolver agreement | AST parse ok; 485 lines; 19 defs/classes indexed with docstrings; READ IN FULL |
| `scripts/review_criteria_binding.py` | py 38385 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 905 lines; 39 defs/classes indexed with docstrings |
| `scripts/review_panel_provenance.py` | py 25433 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 745 lines; 33 defs/classes indexed with docstrings |
| `scripts/revision_roadmap.py` | py 85648 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 1968 lines; 53 defs/classes indexed with docstrings |
| `scripts/run_ci_pytest_manifest.py` | py 3764 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 117 lines; 3 defs/classes indexed with docstrings |
| `scripts/run_codex_audit.sh` | .sh 47878 | NO-MATCH (script/fixture/config of the source) | 1206 lines; first line read |
| `scripts/run_evals.py` | py 21675 | REJECTED R21 — local eval harness | AST parse ok; 514 lines; 15 defs/classes indexed with docstrings |
| `scripts/run_ideation_diversity_no_call.py` | py 136142 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 3506 lines; 105 defs/classes indexed with docstrings |
| `scripts/run_indirect_prompt_injection_no_call.py` | py 131545 | REJECTED R22 — offline envelope | AST parse ok; 3331 lines; 90 defs/classes indexed with docstrings |
| `scripts/run_indirect_prompt_injection_probe.py` | py 15999 | REJECTED R22 — offline probe validator | AST parse ok; 400 lines; 17 defs/classes indexed with docstrings |
| `scripts/run_ledger.py` | py 40190 | REJECTED R24 — handoff record across compaction | AST parse ok; 914 lines; 40 defs/classes indexed with docstrings |
| `scripts/run_review_criteria_constructive_value.py` | py 77359 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 1896 lines; 50 defs/classes indexed with docstrings |
| `scripts/run_role_topology_utility_dry_run.py` | py 27441 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 607 lines; 18 defs/classes indexed with docstrings |
| `scripts/score_calibration_run.py` | py 15687 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 368 lines; 15 defs/classes indexed with docstrings |
| `scripts/score_review_criteria_constructive_value.py` | py 26539 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 618 lines; 28 defs/classes indexed with docstrings |
| `scripts/semantic_scholar_client.py` | py 13447 | REJECTED R17 — blocking urllib client | AST parse ok; 292 lines; 8 defs/classes indexed with docstrings |
| `scripts/slr_lineage.py` | py 2538 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 60 lines; 2 defs/classes indexed with docstrings |
| `scripts/sync_adapter_docs.py` | py 4150 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 119 lines; 5 defs/classes indexed with docstrings |
| `scripts/temporal_integrity_audit.py` | py 37452 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 841 lines; 14 defs/classes indexed with docstrings |
| `scripts/test_431_exact_or_bust.py` | py 10489 | REJECTED R3 — test of R3 unit | AST parse ok; 254 lines; 32 defs/classes indexed with docstrings |
| `scripts/test__eval_threshold_gate.py` | py 4869 | NO-MATCH (test of a source script) — test__eval_threshold_gate.py | AST parse ok; 126 lines; 13 defs/classes indexed with docstrings |
| `scripts/test__markdown_lint_util.py` | py 4445 | NO-MATCH (test of a source script) — test__markdown_lint_util.py | AST parse ok; 130 lines; 10 defs/classes indexed with docstrings |
| `scripts/test__next_verified_at_ms.py` | py 10596 | NO-MATCH (test of a source script) — test__next_verified_at_ms.py | AST parse ok; 257 lines; 24 defs/classes indexed with docstrings |
| `scripts/test_adjacent_framing_probe_lint.py` | py 6904 | NO-MATCH (test of a source script) — test_adjacent_framing_probe_lint.py | AST parse ok; 172 lines; 14 defs/classes indexed with docstrings |
| `scripts/test_adjudication_activity.py` | py 54278 | NO-MATCH (test of a source script) — test_adjudication_activity.py | AST parse ok; 1519 lines; 53 defs/classes indexed with docstrings |
| `scripts/test_ars_anchorize_draft.py` | py 6289 | NO-MATCH (test of a source script) — test_ars_anchorize_draft.py | AST parse ok; 179 lines; 21 defs/classes indexed with docstrings |
| `scripts/test_ars_apply_revision_patch.py` | py 50739 | NO-MATCH (test of a source script) — test_ars_apply_revision_patch.py | AST parse ok; 1336 lines; 68 defs/classes indexed with docstrings |
| `scripts/test_ars_cache_invalidate.py` | py 1750 | NO-MATCH (test of a source script) — test_ars_cache_invalidate.py | AST parse ok; 52 lines; 4 defs/classes indexed with docstrings |
| `scripts/test_ars_mark_read.py` | py 41282 | NO-MATCH (test of a source script) — test_ars_mark_read.py | AST parse ok; 934 lines; 59 defs/classes indexed with docstrings |
| `scripts/test_ars_update_check.py` | py 31633 | NO-MATCH (test of a source script) — test_ars_update_check.py | AST parse ok; 817 lines; 45 defs/classes indexed with docstrings |
| `scripts/test_ars_write_scope_guard.py` | py 48524 | NO-MATCH (test of a source script) — test_ars_write_scope_guard.py | AST parse ok; 889 lines; 99 defs/classes indexed with docstrings |
| `scripts/test_arxiv_client.py` | py 14122 | NO-MATCH (test of a source script) — test_arxiv_client.py | AST parse ok; 375 lines; 27 defs/classes indexed with docstrings |
| `scripts/test_assemble_calibration_corpus.py` | py 17800 | NO-MATCH (test of a source script) — test_assemble_calibration_corpus.py | AST parse ok; 427 lines; 39 defs/classes indexed with docstrings |
| `scripts/test_audit_schemas.py` | py 20848 | NO-MATCH (test of a source script) — test_audit_schemas.py | AST parse ok; 561 lines; 50 defs/classes indexed with docstrings |
| `scripts/test_audit_snapshot_render_section_0.py` | py 4170 | NO-MATCH (test of a source script) — test_audit_snapshot_render_section_0.py | AST parse ok; 106 lines; 6 defs/classes indexed with docstrings |
| `scripts/test_block_parser.py` | py 10671 | NO-MATCH (test of a source script) — test_block_parser.py | AST parse ok; 260 lines; 48 defs/classes indexed with docstrings |
| `scripts/test_bootstrap_timeline_yaml.py` | py 4890 | NO-MATCH (test of a source script) — test_bootstrap_timeline_yaml.py | AST parse ok; 149 lines; 11 defs/classes indexed with docstrings |
| `scripts/test_build_calibration_measurement_row.py` | py 19305 | NO-MATCH (test of a source script) — test_build_calibration_measurement_row.py | AST parse ok; 415 lines; 29 defs/classes indexed with docstrings |
| `scripts/test_build_claim_standing_candidate_ledger.py` | py 46399 | NO-MATCH (test of a source script) — test_build_claim_standing_candidate_ledger.py | AST parse ok; 1204 lines; 63 defs/classes indexed with docstrings |
| `scripts/test_build_claim_standing_query_plan.py` | py 29105 | NO-MATCH (test of a source script) — test_build_claim_standing_query_plan.py | AST parse ok; 792 lines; 51 defs/classes indexed with docstrings |
| `scripts/test_build_submission_packet_manifest.py` | py 95731 | NO-MATCH (test of a source script) — test_build_submission_packet_manifest.py | AST parse ok; 2645 lines; 120 defs/classes indexed with docstrings |
| `scripts/test_check_215_field_norm.py` | py 10711 | NO-MATCH (test of a source script) — test_check_215_field_norm.py | AST parse ok; 239 lines; 22 defs/classes indexed with docstrings |
| `scripts/test_check_216_surface_form.py` | py 16650 | NO-MATCH (test of a source script) — test_check_216_surface_form.py | AST parse ok; 342 lines; 45 defs/classes indexed with docstrings |
| `scripts/test_check_268_nested_commitment_ledger.py` | py 8257 | NO-MATCH (test of a source script) — test_check_268_nested_commitment_ledger.py | AST parse ok; 195 lines; 25 defs/classes indexed with docstrings |
| `scripts/test_check_390_revision_patch_discipline.py` | py 10075 | NO-MATCH (test of a source script) — test_check_390_revision_patch_discipline.py | AST parse ok; 280 lines; 42 defs/classes indexed with docstrings |
| `scripts/test_check_392_citation_verification_intake.py` | py 4848 | NO-MATCH (test of a source script) — test_check_392_citation_verification_intake.py | AST parse ok; 145 lines; 11 defs/classes indexed with docstrings |
| `scripts/test_check_394_submission_policy.py` | py 6452 | NO-MATCH (test of a source script) — test_check_394_submission_policy.py | AST parse ok; 201 lines; 24 defs/classes indexed with docstrings |
| `scripts/test_check_439_format_profile.py` | py 9474 | NO-MATCH (test of a source script) — test_check_439_format_profile.py | AST parse ok; 253 lines; 35 defs/classes indexed with docstrings |
| `scripts/test_check_619_disclosure_closeout.py` | py 5079 | NO-MATCH (test of a source script) — test_check_619_disclosure_closeout.py | AST parse ok; 159 lines; 12 defs/classes indexed with docstrings |
| `scripts/test_check_630_codex_subscription_transport.py` | py 9722 | NO-MATCH (test of a source script) — test_check_630_codex_subscription_transport.py | AST parse ok; 246 lines; 14 defs/classes indexed with docstrings |
| `scripts/test_check_669_review_pathway_rule_trace.py` | py 10777 | NO-MATCH (test of a source script) — test_check_669_review_pathway_rule_trace.py | AST parse ok; 305 lines; 22 defs/classes indexed with docstrings |
| `scripts/test_check_670_revision_roadmap_integration.py` | py 8876 | NO-MATCH (test of a source script) — test_check_670_revision_roadmap_integration.py | AST parse ok; 261 lines; 21 defs/classes indexed with docstrings |
| `scripts/test_check_673_adjudication_activity.py` | py 13532 | NO-MATCH (test of a source script) — test_check_673_adjudication_activity.py | AST parse ok; 368 lines; 24 defs/classes indexed with docstrings |
| `scripts/test_check_684_review_criteria_binding.py` | py 10202 | NO-MATCH (test of a source script) — test_check_684_review_criteria_binding.py | AST parse ok; 275 lines; 26 defs/classes indexed with docstrings |
| `scripts/test_check_acronyms.py` | py 57122 | NO-MATCH (test of a source script) — test_check_acronyms.py | AST parse ok; 1024 lines; 94 defs/classes indexed with docstrings |
| `scripts/test_check_agents_mirror_sync.py` | py 5023 | NO-MATCH (test of a source script) — test_check_agents_mirror_sync.py | AST parse ok; 143 lines; 12 defs/classes indexed with docstrings |
| `scripts/test_check_audit_artifact_consistency.py` | py 93286 | NO-MATCH (test of a source script) — test_check_audit_artifact_consistency.py | AST parse ok; 2134 lines; 177 defs/classes indexed with docstrings |
| `scripts/test_check_benchmark_report.py` | py 4205 | NO-MATCH (test of a source script) — test_check_benchmark_report.py | AST parse ok; 118 lines; 10 defs/classes indexed with docstrings |
| `scripts/test_check_bibliographic_integrity_signals.py` | py 23822 | NO-MATCH (test of a source script) — test_check_bibliographic_integrity_signals.py | AST parse ok; 610 lines; 25 defs/classes indexed with docstrings |
| `scripts/test_check_calibration_tiers.py` | py 15015 | NO-MATCH (test of a source script) — test_check_calibration_tiers.py | AST parse ok; 377 lines; 27 defs/classes indexed with docstrings |
| `scripts/test_check_changelog_covers_merges.py` | py 22317 | NO-MATCH (test of a source script) — test_check_changelog_covers_merges.py | AST parse ok; 510 lines; 64 defs/classes indexed with docstrings |
| `scripts/test_check_ci_pytest_manifest.py` | py 13858 | NO-MATCH (test of a source script) — test_check_ci_pytest_manifest.py | AST parse ok; 426 lines; 17 defs/classes indexed with docstrings |
| `scripts/test_check_claim_standing_candidate_ledger_integration.py` | py 8930 | NO-MATCH (test of a source script) — test_check_claim_standing_candidate_ledger_integration.py | AST parse ok; 257 lines; 16 defs/classes indexed with docstrings |
| `scripts/test_check_claim_standing_freshness.py` | py 10139 | NO-MATCH (test of a source script) — test_check_claim_standing_freshness.py | AST parse ok; 278 lines; 20 defs/classes indexed with docstrings |
| `scripts/test_check_collaboration_depth_rubric.py` | py 9293 | NO-MATCH (test of a source script) — test_check_collaboration_depth_rubric.py | AST parse ok; 240 lines; 19 defs/classes indexed with docstrings |
| `scripts/test_check_command_frontmatter_name.py` | py 7027 | NO-MATCH (test of a source script) — test_check_command_frontmatter_name.py | AST parse ok; 179 lines; 18 defs/classes indexed with docstrings |
| `scripts/test_check_command_skill_dispatch.py` | py 4295 | NO-MATCH (test of a source script) — test_check_command_skill_dispatch.py | AST parse ok; 99 lines; 11 defs/classes indexed with docstrings |
| `scripts/test_check_committee_correspondence.py` | py 15617 | NO-MATCH (test of a source script) — test_check_committee_correspondence.py | AST parse ok; 369 lines; 34 defs/classes indexed with docstrings |
| `scripts/test_check_compliance_report.py` | py 15525 | NO-MATCH (test of a source script) — test_check_compliance_report.py | AST parse ok; 382 lines; 33 defs/classes indexed with docstrings |
| `scripts/test_check_content_coverage_advisory_integration.py` | py 10228 | NO-MATCH (test of a source script) — test_check_content_coverage_advisory_integration.py | AST parse ok; 309 lines; 20 defs/classes indexed with docstrings |
| `scripts/test_check_control_availability.py` | py 13431 | NO-MATCH (test of a source script) — test_check_control_availability.py | AST parse ok; 364 lines; 26 defs/classes indexed with docstrings |
| `scripts/test_check_cross_document_consistency_advisory_integration.py` | py 25011 | NO-MATCH (test of a source script) — test_check_cross_document_consistency_advisory_integration.py | AST parse ok; 699 lines; 46 defs/classes indexed with docstrings |
| `scripts/test_check_cross_model_handoff_contract.py` | py 13871 | NO-MATCH (test of a source script) — test_check_cross_model_handoff_contract.py | AST parse ok; 302 lines; 31 defs/classes indexed with docstrings |
| `scripts/test_check_cross_model_verification_sync.py` | py 8899 | NO-MATCH (test of a source script) — test_check_cross_model_verification_sync.py | AST parse ok; 202 lines; 16 defs/classes indexed with docstrings |
| `scripts/test_check_data_access_level.py` | py 8065 | NO-MATCH (test of a source script) — test_check_data_access_level.py | AST parse ok; 228 lines; 16 defs/classes indexed with docstrings |
| `scripts/test_check_data_flows.py` | py 12490 | NO-MATCH (test of a source script) — test_check_data_flows.py | AST parse ok; 383 lines; 31 defs/classes indexed with docstrings |
| `scripts/test_check_decision_contract.py` | py 11777 | NO-MATCH (test of a source script) — test_check_decision_contract.py | AST parse ok; 388 lines; 26 defs/classes indexed with docstrings |
| `scripts/test_check_degradation_registry.py` | py 9377 | NO-MATCH (test of a source script) — test_check_degradation_registry.py | AST parse ok; 271 lines; 30 defs/classes indexed with docstrings |
| `scripts/test_check_distribution_surface_claims.py` | py 6971 | NO-MATCH (test of a source script) — test_check_distribution_surface_claims.py | AST parse ok; 226 lines; 28 defs/classes indexed with docstrings |
| `scripts/test_check_domain_evidence_profile.py` | py 20568 | NO-MATCH (test of a source script) — test_check_domain_evidence_profile.py | AST parse ok; 440 lines; 27 defs/classes indexed with docstrings |
| `scripts/test_check_e4_promotion.py` | py 6524 | NO-MATCH (test of a source script) — test_check_e4_promotion.py | AST parse ok; 164 lines; 13 defs/classes indexed with docstrings |
| `scripts/test_check_evals_gold_set.py` | py 14764 | NO-MATCH (test of a source script) — test_check_evals_gold_set.py | AST parse ok; 313 lines; 24 defs/classes indexed with docstrings |
| `scripts/test_check_evidence_row_integration.py` | py 6709 | NO-MATCH (test of a source script) — test_check_evidence_row_integration.py | AST parse ok; 188 lines; 15 defs/classes indexed with docstrings |
| `scripts/test_check_field_norm_severity.py` | py 9678 | NO-MATCH (test of a source script) — test_check_field_norm_severity.py | AST parse ok; 235 lines; 25 defs/classes indexed with docstrings |
| `scripts/test_check_firm_rules_sync.py` | py 12892 | NO-MATCH (test of a source script) — test_check_firm_rules_sync.py | AST parse ok; 343 lines; 26 defs/classes indexed with docstrings |
| `scripts/test_check_heldout_measurement_report.py` | py 52174 | NO-MATCH (test of a source script) — test_check_heldout_measurement_report.py | AST parse ok; 1509 lines; 154 defs/classes indexed with docstrings |
| `scripts/test_check_human_subjects_output_contract.py` | py 3975 | NO-MATCH (test of a source script) — test_check_human_subjects_output_contract.py | AST parse ok; 130 lines; 12 defs/classes indexed with docstrings |
| `scripts/test_check_human_subjects_reference_migration.py` | py 27667 | NO-MATCH (test of a source script) — test_check_human_subjects_reference_migration.py | AST parse ok; 757 lines; 57 defs/classes indexed with docstrings |
| `scripts/test_check_instruction_data_boundary.py` | py 18370 | NO-MATCH (test of a source script) — test_check_instruction_data_boundary.py | AST parse ok; 456 lines; 43 defs/classes indexed with docstrings |
| `scripts/test_check_judge_prompt_version.py` | py 3480 | NO-MATCH (test of a source script) — test_check_judge_prompt_version.py | AST parse ok; 91 lines; 10 defs/classes indexed with docstrings |
| `scripts/test_check_method_weaknesses_sync.py` | py 2928 | NO-MATCH (test of a source script) — test_check_method_weaknesses_sync.py | AST parse ok; 93 lines; 10 defs/classes indexed with docstrings |
| `scripts/test_check_model_tiering.py` | py 9671 | NO-MATCH (test of a source script) — test_check_model_tiering.py | AST parse ok; 237 lines; 18 defs/classes indexed with docstrings |
| `scripts/test_check_panel_synthesis.py` | py 63089 | NO-MATCH (test of a source script) — test_check_panel_synthesis.py | AST parse ok; 1659 lines; 100 defs/classes indexed with docstrings |
| `scripts/test_check_passport_reset_contract.py` | py 9850 | NO-MATCH (test of a source script) — test_check_passport_reset_contract.py | AST parse ok; 250 lines; 14 defs/classes indexed with docstrings |
| `scripts/test_check_pattern_eval_manifest.py` | py 13804 | NO-MATCH (test of a source script) — test_check_pattern_eval_manifest.py | AST parse ok; 382 lines; 20 defs/classes indexed with docstrings |
| `scripts/test_check_persuasion_invariance_fixtures.py` | py 26780 | NO-MATCH (test of a source script) — test_check_persuasion_invariance_fixtures.py | AST parse ok; 592 lines; 90 defs/classes indexed with docstrings |
| `scripts/test_check_phase_conformance.py` | py 159043 | NO-MATCH (test of a source script) — test_check_phase_conformance.py | AST parse ok; 4367 lines; 334 defs/classes indexed with docstrings |
| `scripts/test_check_pipeline_boundary_semantics.py` | py 44299 | NO-MATCH (test of a source script) — test_check_pipeline_boundary_semantics.py | AST parse ok; 932 lines; 71 defs/classes indexed with docstrings |
| `scripts/test_check_pipeline_integrity.py` | py 10704 | NO-MATCH (test of a source script) — test_check_pipeline_integrity.py | AST parse ok; 244 lines; 19 defs/classes indexed with docstrings |
| `scripts/test_check_policy_anchor_protocol.py` | py 10533 | NO-MATCH (test of a source script) — test_check_policy_anchor_protocol.py | AST parse ok; 237 lines; 17 defs/classes indexed with docstrings |
| `scripts/test_check_policy_anchor_table.py` | py 18283 | NO-MATCH (test of a source script) — test_check_policy_anchor_table.py | AST parse ok; 296 lines; 19 defs/classes indexed with docstrings |
| `scripts/test_check_prisma_trAIce_freshness.py` | py 2378 | NO-MATCH (test of a source script) — test_check_prisma_trAIce_freshness.py | AST parse ok; 69 lines; 7 defs/classes indexed with docstrings |
| `scripts/test_check_promotion_bakeoff_preregistration.py` | py 32382 | NO-MATCH (test of a source script) — test_check_promotion_bakeoff_preregistration.py | AST parse ok; 800 lines; 48 defs/classes indexed with docstrings |
| `scripts/test_check_ranking_lift.py` | py 17433 | NO-MATCH (test of a source script) — test_check_ranking_lift.py | AST parse ok; 378 lines; 31 defs/classes indexed with docstrings |
| `scripts/test_check_re_review_synthesis.py` | py 146374 | NO-MATCH (test of a source script) — test_check_re_review_synthesis.py | AST parse ok; 3463 lines; 191 defs/classes indexed with docstrings |
| `scripts/test_check_receipt_enum_sync.py` | py 5736 | NO-MATCH (test of a source script) — test_check_receipt_enum_sync.py | AST parse ok; 177 lines; 14 defs/classes indexed with docstrings |
| `scripts/test_check_repro_lock.py` | py 4030 | NO-MATCH (test of a source script) — test_check_repro_lock.py | AST parse ok; 108 lines; 9 defs/classes indexed with docstrings |
| `scripts/test_check_review_form_note_sync.py` | py 7949 | NO-MATCH (test of a source script) — test_check_review_form_note_sync.py | AST parse ok; 212 lines; 24 defs/classes indexed with docstrings |
| `scripts/test_check_reviewer_data_fences.py` | py 13649 | NO-MATCH (test of a source script) — test_check_reviewer_data_fences.py | AST parse ok; 335 lines; 31 defs/classes indexed with docstrings |
| `scripts/test_check_reviewer_finding_contract.py` | py 46323 | NO-MATCH (test of a source script) — test_check_reviewer_finding_contract.py | AST parse ok; 1108 lines; 97 defs/classes indexed with docstrings |
| `scripts/test_check_reviewer_role_label.py` | py 16708 | NO-MATCH (test of a source script) — test_check_reviewer_role_label.py | AST parse ok; 492 lines; 28 defs/classes indexed with docstrings |
| `scripts/test_check_reviewer_scoring_honesty.py` | py 8963 | NO-MATCH (test of a source script) — test_check_reviewer_scoring_honesty.py | AST parse ok; 223 lines; 19 defs/classes indexed with docstrings |
| `scripts/test_check_reviewer_sprint_prompt_sync.py` | py 13073 | NO-MATCH (test of a source script) — test_check_reviewer_sprint_prompt_sync.py | AST parse ok; 374 lines; 29 defs/classes indexed with docstrings |
| `scripts/test_check_revision_claim_drift_suite_v2.py` | py 74794 | NO-MATCH (test of a source script) — test_check_revision_claim_drift_suite_v2.py | AST parse ok; 1926 lines; 87 defs/classes indexed with docstrings |
| `scripts/test_check_revision_token_conservation.py` | py 16251 | NO-MATCH (test of a source script) — test_check_revision_token_conservation.py | AST parse ok; 399 lines; 39 defs/classes indexed with docstrings |
| `scripts/test_check_risk_register.py` | py 10816 | NO-MATCH (test of a source script) — test_check_risk_register.py | AST parse ok; 337 lines; 25 defs/classes indexed with docstrings |
| `scripts/test_check_role_scoped_contract.py` | py 33643 | NO-MATCH (test of a source script) — test_check_role_scoped_contract.py | AST parse ok; 1105 lines; 73 defs/classes indexed with docstrings |
| `scripts/test_check_routing_core_sync.py` | py 7799 | NO-MATCH (test of a source script) — test_check_routing_core_sync.py | AST parse ok; 204 lines; 21 defs/classes indexed with docstrings |
| `scripts/test_check_rq_framing_patterns.py` | py 3890 | NO-MATCH (test of a source script) — test_check_rq_framing_patterns.py | AST parse ok; 111 lines; 8 defs/classes indexed with docstrings |
| `scripts/test_check_rubric_weight_consistency.py` | py 1003 | NO-MATCH (test of a source script) — test_check_rubric_weight_consistency.py | AST parse ok; 33 lines; 4 defs/classes indexed with docstrings |
| `scripts/test_check_seeded_defect_fixtures.py` | py 13511 | NO-MATCH (test of a source script) — test_check_seeded_defect_fixtures.py | AST parse ok; 393 lines; 49 defs/classes indexed with docstrings |
| `scripts/test_check_setup_cross_model_parity.py` | py 5169 | NO-MATCH (test of a source script) — test_check_setup_cross_model_parity.py | AST parse ok; 122 lines; 12 defs/classes indexed with docstrings |
| `scripts/test_check_skill_description_length.py` | py 2554 | NO-MATCH (test of a source script) — test_check_skill_description_length.py | AST parse ok; 82 lines; 11 defs/classes indexed with docstrings |
| `scripts/test_check_skill_inventory_parity.py` | py 17617 | NO-MATCH (test of a source script) — test_check_skill_inventory_parity.py | AST parse ok; 439 lines; 48 defs/classes indexed with docstrings |
| `scripts/test_check_spec_consistency.py` | py 73318 | NO-MATCH (test of a source script) — test_check_spec_consistency.py | AST parse ok; 1728 lines; 128 defs/classes indexed with docstrings |
| `scripts/test_check_sprint_contract.py` | py 15929 | NO-MATCH (test of a source script) — test_check_sprint_contract.py | AST parse ok; 459 lines; 27 defs/classes indexed with docstrings |
| `scripts/test_check_stage_capability_matrix.py` | py 22411 | NO-MATCH (test of a source script) — test_check_stage_capability_matrix.py | AST parse ok; 699 lines; 76 defs/classes indexed with docstrings |
| `scripts/test_check_submission_packet_manifest_integration.py` | py 5860 | NO-MATCH (test of a source script) — test_check_submission_packet_manifest_integration.py | AST parse ok; 178 lines; 13 defs/classes indexed with docstrings |
| `scripts/test_check_surface_form_parity.py` | py 22490 | NO-MATCH (test of a source script) — test_check_surface_form_parity.py | AST parse ok; 441 lines; 54 defs/classes indexed with docstrings |
| `scripts/test_check_task_type.py` | py 4300 | NO-MATCH (test of a source script) — test_check_task_type.py | AST parse ok; 117 lines; 8 defs/classes indexed with docstrings |
| `scripts/test_check_tools_allowlist.py` | py 34913 | NO-MATCH (test of a source script) — test_check_tools_allowlist.py | AST parse ok; 836 lines; 82 defs/classes indexed with docstrings |
| `scripts/test_check_tortured_phrase_screening_integration.py` | py 44694 | NO-MATCH (test of a source script) — test_check_tortured_phrase_screening_integration.py | AST parse ok; 1307 lines; 95 defs/classes indexed with docstrings |
| `scripts/test_check_v3_10_134_write_scope.py` | py 12143 | NO-MATCH (test of a source script) — test_check_v3_10_134_write_scope.py | AST parse ok; 252 lines; 27 defs/classes indexed with docstrings |
| `scripts/test_check_v3_10_policy.py` | py 26994 | NO-MATCH (test of a source script) — test_check_v3_10_policy.py | AST parse ok; 548 lines; 41 defs/classes indexed with docstrings |
| `scripts/test_check_v3_6_7_pattern_protection.py` | py 43712 | NO-MATCH (test of a source script) — test_check_v3_6_7_pattern_protection.py | AST parse ok; 961 lines; 85 defs/classes indexed with docstrings |
| `scripts/test_check_v3_6_8_audit_scope_block.py` | py 42168 | NO-MATCH (test of a source script) — test_check_v3_6_8_audit_scope_block.py | AST parse ok; 1001 lines; 34 defs/classes indexed with docstrings |
| `scripts/test_check_v3_6_8_cite_provenance_pipeline.py` | py 20485 | NO-MATCH (test of a source script) — test_check_v3_6_8_cite_provenance_pipeline.py | AST parse ok; 455 lines; 21 defs/classes indexed with docstrings |
| `scripts/test_check_v3_6_8_frontmatter_trust_schema.py` | py 23040 | NO-MATCH (test of a source script) — test_check_v3_6_8_frontmatter_trust_schema.py | AST parse ok; 582 lines; 49 defs/classes indexed with docstrings |
| `scripts/test_check_v3_6_8_mark_read_commands.py` | py 4625 | NO-MATCH (test of a source script) — test_check_v3_6_8_mark_read_commands.py | AST parse ok; 121 lines; 8 defs/classes indexed with docstrings |
| `scripts/test_check_v3_6_8_pattern_protection.py` | py 50999 | NO-MATCH (test of a source script) — test_check_v3_6_8_pattern_protection.py | AST parse ok; 1139 lines; 53 defs/classes indexed with docstrings |
| `scripts/test_check_v3_7_3_three_layer_citation.py` | py 20183 | NO-MATCH (test of a source script) — test_check_v3_7_3_three_layer_citation.py | AST parse ok; 567 lines; 49 defs/classes indexed with docstrings |
| `scripts/test_check_v3_8_annotation_literal_sync.py` | py 11225 | NO-MATCH (test of a source script) — test_check_v3_8_annotation_literal_sync.py | AST parse ok; 263 lines; 14 defs/classes indexed with docstrings |
| `scripts/test_check_v3_9_0_triangulation.py` | py 14409 | NO-MATCH (test of a source script) — test_check_v3_9_0_triangulation.py | AST parse ok; 322 lines; 22 defs/classes indexed with docstrings |
| `scripts/test_check_v3_9_2_phase_boundary.py` | py 8516 | NO-MATCH (test of a source script) — test_check_v3_9_2_phase_boundary.py | AST parse ok; 191 lines; 17 defs/classes indexed with docstrings |
| `scripts/test_check_v3_9_4_temporal_verification.py` | py 18436 | NO-MATCH (test of a source script) — test_check_v3_9_4_temporal_verification.py | AST parse ok; 472 lines; 17 defs/classes indexed with docstrings |
| `scripts/test_check_version_consistency.py` | py 65034 | NO-MATCH (test of a source script) — test_check_version_consistency.py | AST parse ok; 1463 lines; 92 defs/classes indexed with docstrings |
| `scripts/test_check_workflow_classification.py` | py 7514 | NO-MATCH (test of a source script) — test_check_workflow_classification.py | AST parse ok; 226 lines; 20 defs/classes indexed with docstrings |
| `scripts/test_chinese_literature_client.py` | py 82633 | NO-MATCH (test of a source script) — test_chinese_literature_client.py | AST parse ok; 1979 lines; 121 defs/classes indexed with docstrings |
| `scripts/test_citation_existence_policy.py` | py 23704 | NO-MATCH (test of a source script) — test_citation_existence_policy.py | AST parse ok; 481 lines; 39 defs/classes indexed with docstrings |
| `scripts/test_citation_verification_summary.py` | py 14254 | NO-MATCH (test of a source script) — test_citation_verification_summary.py | AST parse ok; 343 lines; 32 defs/classes indexed with docstrings |
| `scripts/test_claim_audit_calibration.py` | py 40984 | NO-MATCH (test of a source script) — test_claim_audit_calibration.py | AST parse ok; 883 lines; 53 defs/classes indexed with docstrings |
| `scripts/test_claim_audit_finalizer.py` | py 39825 | NO-MATCH (test of a source script) — test_claim_audit_finalizer.py | AST parse ok; 980 lines; 55 defs/classes indexed with docstrings |
| `scripts/test_claim_audit_pipeline.py` | py 107648 | NO-MATCH (test of a source script) — test_claim_audit_pipeline.py | AST parse ok; 2451 lines; 202 defs/classes indexed with docstrings |
| `scripts/test_claim_audit_schema.py` | py 78684 | NO-MATCH (test of a source script) — test_claim_audit_schema.py | AST parse ok; 1779 lines; 141 defs/classes indexed with docstrings |
| `scripts/test_claim_intent_manifest.py` | py 25342 | NO-MATCH (test of a source script) — test_claim_intent_manifest.py | AST parse ok; 667 lines; 27 defs/classes indexed with docstrings |
| `scripts/test_claim_registry_coverage.py` | py 10020 | NO-MATCH (test of a source script) — test_claim_registry_coverage.py | AST parse ok; 247 lines; 18 defs/classes indexed with docstrings |
| `scripts/test_claim_standing_discovery.py` | py 21173 | NO-MATCH (test of a source script) — test_claim_standing_discovery.py | AST parse ok; 580 lines; 34 defs/classes indexed with docstrings |
| `scripts/test_claim_standing_pipeline_wiring.py` | py 10309 | NO-MATCH (test of a source script) — test_claim_standing_pipeline_wiring.py | AST parse ok; 291 lines; 9 defs/classes indexed with docstrings |
| `scripts/test_claim_standing_stance_assets.py` | py 14698 | NO-MATCH (test of a source script) — test_claim_standing_stance_assets.py | AST parse ok; 400 lines; 21 defs/classes indexed with docstrings |
| `scripts/test_claim_standing_stance_contracts.py` | py 14183 | NO-MATCH (test of a source script) — test_claim_standing_stance_contracts.py | AST parse ok; 384 lines; 20 defs/classes indexed with docstrings |
| `scripts/test_claim_standing_stance_runner.py` | py 13340 | NO-MATCH (test of a source script) — test_claim_standing_stance_runner.py | AST parse ok; 350 lines; 20 defs/classes indexed with docstrings |
| `scripts/test_claim_standing_transmissions.py` | py 23620 | NO-MATCH (test of a source script) — test_claim_standing_transmissions.py | AST parse ok; 606 lines; 42 defs/classes indexed with docstrings |
| `scripts/test_claim_strength_drift_disposition.py` | py 19542 | NO-MATCH (test of a source script) — test_claim_strength_drift_disposition.py | AST parse ok; 528 lines; 29 defs/classes indexed with docstrings |
| `scripts/test_claim_verification_coverage_contract.py` | py 4804 | NO-MATCH (test of a source script) — test_claim_verification_coverage_contract.py | AST parse ok; 105 lines; 7 defs/classes indexed with docstrings |
| `scripts/test_contamination_signals.py` | py 46680 | NO-MATCH (test of a source script) — test_contamination_signals.py | AST parse ok; 1087 lines; 113 defs/classes indexed with docstrings |
| `scripts/test_content_coverage_advisory.py` | py 64017 | NO-MATCH (test of a source script) — test_content_coverage_advisory.py | AST parse ok; 1768 lines; 99 defs/classes indexed with docstrings |
| `scripts/test_cross_document_consistency_advisory.py` | py 43844 | NO-MATCH (test of a source script) — test_cross_document_consistency_advisory.py | AST parse ok; 1271 lines; 59 defs/classes indexed with docstrings |
| `scripts/test_cross_model_codex_transport.py` | py 48848 | NO-MATCH (test of a source script) — test_cross_model_codex_transport.py | AST parse ok; 1234 lines; 66 defs/classes indexed with docstrings |
| `scripts/test_cross_model_handoff.py` | py 29379 | NO-MATCH (test of a source script) — test_cross_model_handoff.py | AST parse ok; 572 lines; 70 defs/classes indexed with docstrings |
| `scripts/test_cross_model_verification_guards.py` | py 35938 | NO-MATCH (test of a source script) — test_cross_model_verification_guards.py | AST parse ok; 883 lines; 43 defs/classes indexed with docstrings |
| `scripts/test_crossref_client.py` | py 18393 | NO-MATCH (test of a source script) — test_crossref_client.py | AST parse ok; 486 lines; 30 defs/classes indexed with docstrings |
| `scripts/test_dispatch_calibration_panel.py` | py 31577 | NO-MATCH (test of a source script) — test_dispatch_calibration_panel.py | AST parse ok; 719 lines; 73 defs/classes indexed with docstrings |
| `scripts/test_dispatch_e4_panel.py` | py 189800 | NO-MATCH (test of a source script) — test_dispatch_e4_panel.py | AST parse ok; 4495 lines; 288 defs/classes indexed with docstrings |
| `scripts/test_e2e_claim_audit.py` | py 24458 | NO-MATCH (test of a source script) — test_e2e_claim_audit.py | AST parse ok; 541 lines; 21 defs/classes indexed with docstrings |
| `scripts/test_eval_harness_workflow.py` | py 5347 | NO-MATCH (test of a source script) — test_eval_harness_workflow.py | AST parse ok; 141 lines; 14 defs/classes indexed with docstrings |
| `scripts/test_evals_citation_extraction.py` | py 6382 | NO-MATCH (test of a source script) — test_evals_citation_extraction.py | AST parse ok; 151 lines; 15 defs/classes indexed with docstrings |
| `scripts/test_evals_lift_report_schema.py` | py 3490 | NO-MATCH (test of a source script) — test_evals_lift_report_schema.py | AST parse ok; 109 lines; 10 defs/classes indexed with docstrings |
| `scripts/test_evidence_rows.py` | py 98014 | NO-MATCH (test of a source script) — test_evidence_rows.py | AST parse ok; 2727 lines; 141 defs/classes indexed with docstrings |
| `scripts/test_excluded_source_entry_schema.py` | py 2720 | NO-MATCH (test of a source script) — test_excluded_source_entry_schema.py | AST parse ok; 81 lines; 6 defs/classes indexed with docstrings |
| `scripts/test_experiment_alignment_overclaim_fixtures.py` | py 3652 | NO-MATCH (test of a source script) — test_experiment_alignment_overclaim_fixtures.py | AST parse ok; 88 lines; 9 defs/classes indexed with docstrings |
| `scripts/test_experiment_provenance.py` | py 42485 | NO-MATCH (test of a source script) — test_experiment_provenance.py | AST parse ok; 982 lines; 82 defs/classes indexed with docstrings |
| `scripts/test_file_lock.py` | py 12622 | NO-MATCH (test of a source script) — test_file_lock.py | AST parse ok; 354 lines; 19 defs/classes indexed with docstrings |
| `scripts/test_human_read_attestation_resolver.py` | py 20348 | NO-MATCH (test of a source script) — test_human_read_attestation_resolver.py | AST parse ok; 524 lines; 37 defs/classes indexed with docstrings |
| `scripts/test_ideation_diversity_assignment_gate.py` | py 22906 | NO-MATCH (test of a source script) — test_ideation_diversity_assignment_gate.py | AST parse ok; 616 lines; 29 defs/classes indexed with docstrings |
| `scripts/test_indirect_prompt_injection_behavior_probe.py` | py 9683 | NO-MATCH (test of a source script) — test_indirect_prompt_injection_behavior_probe.py | AST parse ok; 251 lines; 17 defs/classes indexed with docstrings |
| `scripts/test_inquiry_branch_ledger.py` | py 76156 | NO-MATCH (test of a source script) — test_inquiry_branch_ledger.py | AST parse ok; 2294 lines; 74 defs/classes indexed with docstrings |
| `scripts/test_migrate_literature_corpus_to_v3_10.py` | py 10334 | NO-MATCH (test of a source script) — test_migrate_literature_corpus_to_v3_10.py | AST parse ok; 249 lines; 25 defs/classes indexed with docstrings |
| `scripts/test_migrate_literature_corpus_to_v3_7_3.py` | py 21957 | NO-MATCH (test of a source script) — test_migrate_literature_corpus_to_v3_7_3.py | AST parse ok; 546 lines; 22 defs/classes indexed with docstrings |
| `scripts/test_migrate_literature_corpus_to_v3_9_0.py` | py 21214 | NO-MATCH (test of a source script) — test_migrate_literature_corpus_to_v3_9_0.py | AST parse ok; 498 lines; 32 defs/classes indexed with docstrings |
| `scripts/test_normalize_compat_verdict.py` | py 6730 | NO-MATCH (test of a source script) — test_normalize_compat_verdict.py | AST parse ok; 150 lines; 15 defs/classes indexed with docstrings |
| `scripts/test_openalex_client.py` | py 18364 | NO-MATCH (test of a source script) — test_openalex_client.py | AST parse ok; 491 lines; 31 defs/classes indexed with docstrings |
| `scripts/test_output_language_pair.py` | py 12761 | NO-MATCH (test of a source script) — test_output_language_pair.py | AST parse ok; 281 lines; 31 defs/classes indexed with docstrings |
| `scripts/test_passport_yaml.py` | py 4077 | NO-MATCH (test of a source script) — test_passport_yaml.py | AST parse ok; 105 lines; 11 defs/classes indexed with docstrings |
| `scripts/test_pattern_eval_runtime.py` | py 61234 | NO-MATCH (test of a source script) — test_pattern_eval_runtime.py | AST parse ok; 1296 lines; 38 defs/classes indexed with docstrings |
| `scripts/test_pdf_read_preflight.py` | py 78781 | FINDING F2 (test of source side) — executed under pytest | AST parse ok; 1944 lines; 134 defs/classes indexed with docstrings |
| `scripts/test_policy_anchor_disclosure.py` | py 28162 | NO-MATCH (test of a source script) — test_policy_anchor_disclosure.py | AST parse ok; 667 lines; 76 defs/classes indexed with docstrings |
| `scripts/test_reading_probe_lint.py` | py 10477 | NO-MATCH (test of a source script) — test_reading_probe_lint.py | AST parse ok; 222 lines; 9 defs/classes indexed with docstrings |
| `scripts/test_recompute_receipts.py` | py 29505 | NO-MATCH (test of a source script) — test_recompute_receipts.py | AST parse ok; 779 lines; 68 defs/classes indexed with docstrings |
| `scripts/test_render_claim_standing_view.py` | py 6832 | NO-MATCH (test of a source script) — test_render_claim_standing_view.py | AST parse ok; 193 lines; 11 defs/classes indexed with docstrings |
| `scripts/test_render_eval_comment.py` | py 6422 | NO-MATCH (test of a source script) — test_render_eval_comment.py | AST parse ok; 163 lines; 16 defs/classes indexed with docstrings |
| `scripts/test_render_harness_retirement_issue.py` | py 3492 | NO-MATCH (test of a source script) — test_render_harness_retirement_issue.py | AST parse ok; 111 lines; 7 defs/classes indexed with docstrings |
| `scripts/test_repro_lock_validation_drift.py` | py 3729 | NO-MATCH (test of a source script) — test_repro_lock_validation_drift.py | AST parse ok; 101 lines; 6 defs/classes indexed with docstrings |
| `scripts/test_research_workflow_profile.py` | py 26145 | NO-MATCH (test of a source script) — test_research_workflow_profile.py | AST parse ok; 735 lines; 32 defs/classes indexed with docstrings |
| `scripts/test_resolve_human_subjects_authority.py` | py 48186 | NO-MATCH (test of a source script) — test_resolve_human_subjects_authority.py | AST parse ok; 1220 lines; 65 defs/classes indexed with docstrings |
| `scripts/test_resolve_review_target_context.py` | py 28808 | NO-MATCH (test of a source script) — test_resolve_review_target_context.py | AST parse ok; 704 lines; 40 defs/classes indexed with docstrings |
| `scripts/test_resume_e4_record.py` | py 12940 | NO-MATCH (test of a source script) — test_resume_e4_record.py | AST parse ok; 316 lines; 21 defs/classes indexed with docstrings |
| `scripts/test_retraction_status.py` | py 16727 | REJECTED R4 — test of R4 unit | AST parse ok; 457 lines; 44 defs/classes indexed with docstrings |
| `scripts/test_review_criteria_binding.py` | py 24722 | NO-MATCH (test of a source script) — test_review_criteria_binding.py | AST parse ok; 630 lines; 43 defs/classes indexed with docstrings |
| `scripts/test_review_panel_provenance.py` | py 20486 | NO-MATCH (test of a source script) — test_review_panel_provenance.py | AST parse ok; 566 lines; 33 defs/classes indexed with docstrings |
| `scripts/test_review_pathway_rule_trace.py` | py 30371 | NO-MATCH (test of a source script) — test_review_pathway_rule_trace.py | AST parse ok; 822 lines; 40 defs/classes indexed with docstrings |
| `scripts/test_revision_roadmap.py` | py 53011 | NO-MATCH (test of a source script) — test_revision_roadmap.py | AST parse ok; 1256 lines; 46 defs/classes indexed with docstrings |
| `scripts/test_run_ci_pytest_manifest.py` | py 5848 | NO-MATCH (test of a source script) — test_run_ci_pytest_manifest.py | AST parse ok; 187 lines; 10 defs/classes indexed with docstrings |
| `scripts/test_run_codex_audit_e2e.py` | py 14823 | NO-MATCH (test of a source script) — test_run_codex_audit_e2e.py | AST parse ok; 379 lines; 8 defs/classes indexed with docstrings |
| `scripts/test_run_evals.py` | py 19858 | NO-MATCH (test of a source script) — test_run_evals.py | AST parse ok; 431 lines; 31 defs/classes indexed with docstrings |
| `scripts/test_run_guard_launcher.py` | py 32290 | NO-MATCH (test of a source script) — test_run_guard_launcher.py | AST parse ok; 540 lines; 43 defs/classes indexed with docstrings |
| `scripts/test_run_ideation_diversity_no_call.py` | py 72433 | NO-MATCH (test of a source script) — test_run_ideation_diversity_no_call.py | AST parse ok; 1834 lines; 68 defs/classes indexed with docstrings |
| `scripts/test_run_indirect_prompt_injection_no_call.py` | py 77525 | NO-MATCH (test of a source script) — test_run_indirect_prompt_injection_no_call.py | AST parse ok; 1890 lines; 81 defs/classes indexed with docstrings |
| `scripts/test_run_ledger.py` | py 58263 | NO-MATCH (test of a source script) — test_run_ledger.py | AST parse ok; 1100 lines; 102 defs/classes indexed with docstrings |
| `scripts/test_run_review_criteria_constructive_value.py` | py 22997 | NO-MATCH (test of a source script) — test_run_review_criteria_constructive_value.py | AST parse ok; 587 lines; 25 defs/classes indexed with docstrings |
| `scripts/test_run_role_topology_utility_dry_run.py` | py 19154 | NO-MATCH (test of a source script) — test_run_role_topology_utility_dry_run.py | AST parse ok; 429 lines; 30 defs/classes indexed with docstrings |
| `scripts/test_score_calibration_run.py` | py 11172 | NO-MATCH (test of a source script) — test_score_calibration_run.py | AST parse ok; 258 lines; 21 defs/classes indexed with docstrings |
| `scripts/test_score_review_criteria_constructive_value.py` | py 11892 | NO-MATCH (test of a source script) — test_score_review_criteria_constructive_value.py | AST parse ok; 341 lines; 14 defs/classes indexed with docstrings |
| `scripts/test_semantic_scholar_client.py` | py 25573 | NO-MATCH (test of a source script) — test_semantic_scholar_client.py | AST parse ok; 555 lines; 45 defs/classes indexed with docstrings |
| `scripts/test_skill_lint_marker_block.py` | py 4659 | NO-MATCH (test of a source script) — test_skill_lint_marker_block.py | AST parse ok; 140 lines; 19 defs/classes indexed with docstrings |
| `scripts/test_slr_lineage_emission.py` | py 10448 | NO-MATCH (test of a source script) — test_slr_lineage_emission.py | AST parse ok; 231 lines; 22 defs/classes indexed with docstrings |
| `scripts/test_socratic_rq_non_generation_contract.py` | py 12240 | NO-MATCH (test of a source script) — test_socratic_rq_non_generation_contract.py | AST parse ok; 292 lines; 15 defs/classes indexed with docstrings |
| `scripts/test_sr_screener_pipeline.py` | py 65784 | NO-MATCH (test of a source script) — test_sr_screener_pipeline.py | AST parse ok; 1249 lines; 63 defs/classes indexed with docstrings |
| `scripts/test_standing_constraint_entry_schema.py` | py 2806 | NO-MATCH (test of a source script) — test_standing_constraint_entry_schema.py | AST parse ok; 82 lines; 5 defs/classes indexed with docstrings |
| `scripts/test_temporal_integrity_audit.py` | py 20349 | NO-MATCH (test of a source script) — test_temporal_integrity_audit.py | AST parse ok; 439 lines; 18 defs/classes indexed with docstrings |
| `scripts/test_text_similarity.py` | py 26836 | NO-MATCH (test of a source script) — test_text_similarity.py | AST parse ok; 536 lines; 62 defs/classes indexed with docstrings |
| `scripts/test_title_fuzzy_false_positive.py` | py 4794 | NO-MATCH (test of a source script) — test_title_fuzzy_false_positive.py | AST parse ok; 112 lines; 3 defs/classes indexed with docstrings |
| `scripts/test_tortured_phrase_screening.py` | py 107957 | NO-MATCH (test of a source script) — test_tortured_phrase_screening.py | AST parse ok; 2960 lines; 141 defs/classes indexed with docstrings |
| `scripts/test_transport_fixture_citation_gate.py` | py 12884 | NO-MATCH (test of a source script) — test_transport_fixture_citation_gate.py | AST parse ok; 339 lines; 21 defs/classes indexed with docstrings |
| `scripts/test_uncited_assertion.py` | py 25777 | NO-MATCH (test of a source script) — test_uncited_assertion.py | AST parse ok; 559 lines; 22 defs/classes indexed with docstrings |
| `scripts/test_v3_6_7_phase_6_6.py` | py 64128 | NO-MATCH (test of a source script) — test_v3_6_7_phase_6_6.py | AST parse ok; 1445 lines; 64 defs/classes indexed with docstrings |
| `scripts/test_validate_compliance_fixtures.py` | py 1399 | NO-MATCH (test of a source script) — test_validate_compliance_fixtures.py | AST parse ok; 37 lines; 4 defs/classes indexed with docstrings |
| `scripts/test_validate_ideation_diversity_assets.py` | py 8344 | NO-MATCH (test of a source script) — test_validate_ideation_diversity_assets.py | AST parse ok; 231 lines; 22 defs/classes indexed with docstrings |
| `scripts/test_venue_disclosure_contract.py` | py 33200 | NO-MATCH (test of a source script) — test_venue_disclosure_contract.py | AST parse ok; 756 lines; 46 defs/classes indexed with docstrings |
| `scripts/test_verification_cache.py` | py 10384 | NO-MATCH (test of a source script) — test_verification_cache.py | AST parse ok; 281 lines; 22 defs/classes indexed with docstrings |
| `scripts/test_verification_gate.py` | py 20978 | NO-MATCH (test of a source script) — test_verification_gate.py | AST parse ok; 462 lines; 31 defs/classes indexed with docstrings |
| `scripts/test_verify_passport_cli.py` | py 4913 | NO-MATCH (test of a source script) — test_verify_passport_cli.py | AST parse ok; 124 lines; 10 defs/classes indexed with docstrings |
| `scripts/test_verify_submission_package.py` | py 61040 | NO-MATCH (test of a source script) — test_verify_submission_package.py | AST parse ok; 1408 lines; 95 defs/classes indexed with docstrings |
| `scripts/test_version_records_schema.py` | py 7902 | NO-MATCH (test of a source script) — test_version_records_schema.py | AST parse ok; 212 lines; 21 defs/classes indexed with docstrings |
| `scripts/tortured_phrase_screening.py` | py 128258 | REJECTED R5 — matcher over a caller-supplied snapshot; evaluation_status UNMEASURED | AST parse ok; 3503 lines; 107 defs/classes indexed with docstrings; READ PARTIALLY: lines 1-120 of 3502 |
| `scripts/uncited_assertion_detector.py` | py 11912 | REJECTED R6 — English-only trigger lexicon | AST parse ok; 255 lines; 3 defs/classes indexed with docstrings; READ IN FULL |
| `scripts/v3_6_7_inversion_manifest.json` | json 347 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/v3_6_8_inversion_manifest.json` | json 807 | NO-MATCH (script/fixture/config of the source) | json parse ok; top-level keys read |
| `scripts/validate_claim_standing_stance_assets.py` | py 9093 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 250 lines; 9 defs/classes indexed with docstrings |
| `scripts/validate_compliance_fixtures.py` | py 1580 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 57 lines; 2 defs/classes indexed with docstrings |
| `scripts/validate_ideation_diversity_assets.py` | py 12461 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 304 lines; 12 defs/classes indexed with docstrings |
| `scripts/venue_disclosure_contract_harness.py` | py 38944 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 837 lines; 38 defs/classes indexed with docstrings |
| `scripts/verification_cache.py` | py 11361 | REJECTED R17 — SQLite single-process cache | AST parse ok; 277 lines; 13 defs/classes indexed with docstrings; READ PARTIALLY: lines 1-170 of 276 |
| `scripts/verification_gate/__init__.py` | py 15697 | REJECTED R17 — citation existence gate | AST parse ok; 346 lines; 11 defs/classes indexed with docstrings |
| `scripts/verify_passport.py` | py 5775 | REJECTED R17 — CLI over the gate | AST parse ok; 134 lines; 2 defs/classes indexed with docstrings |
| `scripts/verify_submission_package.py` | py 75429 | NO-MATCH (manuscript-pipeline/eval machinery of the source) | AST parse ok; 1658 lines; 64 defs/classes indexed with docstrings |
| `shared/agents/compliance_agent.md` | md 8904 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (14); 153 lines |
| `shared/artifact_reproducibility_pattern.md` | md 9053 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (16); 174 lines |
| `shared/benchmark_report.schema.json` | json 2789 | NO-MATCH (cross-skill protocols of the source pipeline) | json parse ok; top-level keys read |
| `shared/benchmark_report_pattern.md` | md 8988 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (12); 181 lines |
| `shared/bibliographic_integrity_signals.md` | md 8264 | DUPLICATE — Eulen: eulen/knowledge/external/credibility.py three-valued in_doaj and capability states (EULEN_BACKEND_ARCHITECTURE.md section 10.11) | headings extracted (6); 143 lines; READ PARTIALLY: lines 1-80 |
| `shared/collaboration_depth_rubric.md` | md 11724 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (11); 157 lines |
| `shared/compliance_checkpoint_protocol.md` | md 9087 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (14); 163 lines |
| `shared/compliance_report.schema.json` | json 8314 | NO-MATCH (cross-skill protocols of the source pipeline) | json parse ok; top-level keys read |
| `shared/contracts/README.md` | md 55934 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | headings extracted (26); 951 lines |
| `shared/contracts/activity/adjudication_activity_input.schema.json` | json 18898 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/activity/adjudication_activity_store.schema.json` | json 19171 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/audit/audit_jsonl.schema.json` | json 5518 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/audit/audit_sidecar.schema.json` | json 8560 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/audit/audit_verdict.schema.json` | json 5548 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/audit/cross_document_consistency_advisory.schema.json` | json 20866 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/audit/cross_document_consistency_advisory_draft.schema.json` | json 23917 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/audit/cross_document_source_manifest.schema.json` | json 6470 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/audit/tortured_phrase_advisory.schema.json` | json 31628 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/audit/tortured_phrase_snapshot.schema.json` | json 5019 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/audit/tortured_phrase_snapshot_manifest.schema.json` | json 7525 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/capability/stage_capability_matrix.json` | json 24035 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/claim_standing/candidate_ledger.schema.json` | json 23606 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/claim_standing/query_plan.schema.json` | json 13019 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/claim_standing/query_plan_v1_1.schema.json` | json 20751 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/claim_standing/retrieval_input.schema.json` | json 14775 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/claim_standing/stance_record.schema.json` | json 12023 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/claim_standing/transmission_ledger.schema.json` | json 7734 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/cross_model/codex_citation_receipt.schema.json` | json 4780 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/cross_model/codex_citation_request.schema.json` | json 986 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/cross_model/promotion_bakeoff_sealed_commitment.schema.json` | json 1579 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/cross_model/promotion_bakeoff_sealed_reveal.schema.json` | json 1513 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/degradation_registry.json` | json 36158 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/evaluator/full.json` | json 6473 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/evidence/claim_registry.schema.json` | json 2324 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/evidence/claim_registry_coverage_report.schema.json` | json 4940 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/evidence/evidence_row.schema.json` | json 14639 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/evidence/evidence_row_v1_1.schema.json` | json 11709 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/evidence/evidence_row_v1_2.schema.json` | json 22307 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/evidence/evidence_row_v1_3.schema.json` | json 10929 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/human_subjects/authority_profile_registry.schema.json` | json 17112 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/human_subjects/committee_correspondence.schema.json` | json 10143 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/human_subjects/content_coverage_advisory.schema.json` | json 20402 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/human_subjects/irb_context_record.schema.json` | json 12349 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/human_subjects/resolved_authority_context.schema.json` | json 12085 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/human_subjects/review_pathway_rule_trace.schema.json` | json 9719 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/human_subjects/review_pathway_trace_request.schema.json` | json 4874 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/human_subjects/submission_packet_inventory.schema.json` | json 8671 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/human_subjects/submission_packet_manifest.schema.json` | json 32947 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/audit_artifact_entry.schema.json` | json 11059 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/bibliographic_integrity_signal.schema.json` | json 50113 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/citation_provenance.schema.json` | json 4870 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/citation_verification_summary.schema.json` | json 8447 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/claim_audit_result.schema.json` | json 8011 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/claim_drift.schema.json` | json 3846 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/claim_intent_manifest.schema.json` | json 6712 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/constraint_violation.schema.json` | json 3691 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/excluded_source_entry.schema.json` | json 1790 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/experiment_alignment_result.schema.json` | json 4951 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/experiment_provenance_entry.schema.json` | json 9142 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/human_read_log.schema.json` | json 3854 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/inquiry_ledger_ref.schema.json` | json 881 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/literature_corpus_entry.schema.json` | json 30981 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/preregistration_artifact.schema.json` | json 4384 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/rejection_log.schema.json` | json 3354 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/reset_ledger_entry.schema.json` | json 7274 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/run_ledger.schema.json` | json 8175 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/standing_constraint_entry.schema.json` | json 2669 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/temporal_audit_results.schema.json` | json 9028 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/terminal_policies.schema.json` | json 8299 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/timeline.schema.json` | json 4802 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/uncited_assertion.schema.json` | json 3412 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/uncited_audit_failure.schema.json` | json 4528 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/user_attested_read_resolution.schema.json` | json 3278 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/passport/version_records.schema.json` | json 5027 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/patch/block_manifest.schema.json` | json 2190 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/patch/legacy/v1_0/revision_patch.schema.json` | json 5442 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/patch/revision_patch.schema.json` | json 9090 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/pdf/pdf_content_classifier_diagnostic.schema.json` | json 1210 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/pdf/pdf_content_classifier_worker.schema.json` | json 2279 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/pdf/pdf_read_preflight.schema.json` | json 6935 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/re_review/input_manifest.schema.json` | json 7772 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/re_review/legacy/v1_0/input_manifest.schema.json` | json 6319 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/re_review/legacy/v1_0/precommitment.schema.json` | json 9087 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/re_review/legacy/v1_0/traceability.schema.json` | json 35049 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/re_review/legacy/v1_0/verdict_record.schema.json` | json 10731 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/re_review/precommitment.schema.json` | json 8768 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/re_review/traceability.schema.json` | json 38611 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/re_review/verdict_record.schema.json` | json 10723 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/research_workflow/inquiry_branch_ledger.schema.json` | json 17378 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/research_workflow/research_workflow_profile.schema.json` | json 7345 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/research_workflow/research_workflow_profile_selection_receipt.schema.json` | json 3950 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/review_target/constructive_review_findings.schema.json` | json 7142 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/review_target/criteria_registry.schema.json` | json 4141 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/review_target/review_criteria_binding_manifest.schema.json` | json 8121 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/review_target/review_criteria_source_receipt.schema.json` | json 5698 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/review_target/review_target_context.schema.json` | json 4616 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/review_target/review_target_declaration.schema.json` | json 4746 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/reviewer/full.json` | json 3782 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/reviewer/methodology_focus.json` | json 2232 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/reviewer/review_panel_provenance.schema.json` | json 8038 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/reviewer/review_panel_provenance_carrier.schema.json` | json 4211 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/reviewer/review_panel_provenance_input.schema.json` | json 3593 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/revision/author_adjudication.schema.json` | json 7959 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/revision/author_adjudication_input.schema.json` | json 1241 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/revision/claim_strength_drift_disposition.schema.json` | json 3697 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/revision/claim_strength_drift_disposition_input.schema.json` | json 3161 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/revision/claim_strength_drift_findings.schema.json` | json 4290 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/revision/claim_surface_manifest.schema.json` | json 3370 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/revision/integrity_correction_authorization.schema.json` | json 4371 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/revision/integrity_correction_authorization_input.schema.json` | json 1528 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/revision/integrity_correction_list.schema.json` | json 1814 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/revision/integrity_pass_receipt.schema.json` | json 809 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/revision/revision_evidence_bundle.schema.json` | json 4996 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/revision/revision_roadmap.schema.json` | json 11499 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/submission/format_profile.example.yaml` | yaml 971 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | yaml parse ok; top-level keys read |
| `shared/contracts/submission/format_profile.schema.json` | json 4672 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/submission/submission_verification_report.schema.json` | json 10577 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/submission/venue_profile.schema.json` | json 4200 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/contracts/writer/full.json` | json 3690 | NO-MATCH (JSON Schemas of the source passport/audit contracts) | json parse ok; top-level keys read |
| `shared/cross_model_verification.md` | md 82024 | REJECTED R14 — different-model verification | headings extracted (77); 757 lines |
| `shared/evals_lift_report.schema.json` | json 5124 | NO-MATCH (cross-skill protocols of the source pipeline) | json parse ok; top-level keys read |
| `shared/ground_truth_isolation_pattern.md` | md 16356 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (8); 289 lines |
| `shared/handoff_schemas.md` | md 98255 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (83); 1226 lines |
| `shared/human_subjects_authority_registry.json` | json 50676 | NO-MATCH (cross-skill protocols of the source pipeline) | json parse ok; top-level keys read |
| `shared/mode_spectrum.md` | md 5292 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (4); 66 lines |
| `shared/model_tiering.md` | md 12791 | REJECTED R15 — multi-tier model routing | headings extracted (13); 92 lines; READ PARTIALLY: lines 1-60 |
| `shared/output_language_pair.md` | md 7870 | REJECTED R27 — single-entry zh-tw-en registry | headings extracted (8); 133 lines; READ IN FULL |
| `shared/policy_data/nature_policy.md` | md 4028 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (8); 57 lines |
| `shared/prisma_trAIce_protocol.md` | md 10415 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (23); 158 lines |
| `shared/raise_framework.md` | md 7692 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (17); 130 lines |
| `shared/references/authority_content_coverage_advisory_protocol.md` | md 13642 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (10); 276 lines |
| `shared/references/claim_standing_candidate_ledger_protocol.md` | md 18968 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (6); 67 lines |
| `shared/references/claim_strength_ladder.md` | md 5020 | REJECTED R26 — LLM-judged ladder, measured n=8 | headings extracted (6); 94 lines; READ IN FULL |
| `shared/references/cross_document_consistency_advisory_protocol.md` | md 13189 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (8); 264 lines |
| `shared/references/evidence_row_protocol.md` | md 14094 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (13); 266 lines |
| `shared/references/firm_rules.md` | md 10540 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (4); 91 lines |
| `shared/references/human_subjects_authority_protocol.md` | md 12730 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (11); 275 lines |
| `shared/references/intent_clarification_protocol.md` | md 11564 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (14); 171 lines |
| `shared/references/irb_terminology_glossary.md` | md 12071 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (11); 230 lines |
| `shared/references/per_source_method_weaknesses.md` | md 3596 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (1); 35 lines |
| `shared/references/protected_hedging_phrases.md` | md 8489 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (11); 119 lines |
| `shared/references/psychometric_terminology_glossary.md` | md 8273 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (10); 110 lines |
| `shared/references/review_criteria_consumer_protocol.md` | md 9863 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (10); 239 lines |
| `shared/references/review_form_note.md` | md 10954 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (2); 83 lines |
| `shared/references/review_pathway_rule_trace_protocol.md` | md 7858 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (8); 167 lines |
| `shared/references/routing_core.md` | md 5181 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (1); 33 lines |
| `shared/references/submission_packet_manifest_protocol.md` | md 13232 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (9); 293 lines |
| `shared/references/word_count_conventions.md` | md 8611 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (16); 125 lines |
| `shared/research_workflow_profiles/field_general.json` | json 1198 | NO-MATCH (cross-skill protocols of the source pipeline) | json parse ok; top-level keys read |
| `shared/review_criteria_registry.json` | json 11790 | NO-MATCH (cross-skill protocols of the source pipeline) | json parse ok; top-level keys read |
| `shared/review_criteria_sources/msr-2027-technical-papers.2026-08-24.json` | json 2028 | NO-MATCH (cross-skill protocols of the source pipeline) | json parse ok; top-level keys read |
| `shared/review_criteria_sources/sigsoft-empirical-standards.2026-08-24.json` | json 1389 | NO-MATCH (cross-skill protocols of the source pipeline) | json parse ok; top-level keys read |
| `shared/sprint_contract.schema.json` | json 19423 | NO-MATCH (cross-skill protocols of the source pipeline) | json parse ok; top-level keys read |
| `shared/style_calibration_protocol.md` | md 7085 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (22); 152 lines |
| `shared/templates/codex_audit_multifile_template.md` | md 17057 | NO-MATCH (cross-skill protocols of the source pipeline) | headings extracted (20); 264 lines |
| `skills/academic-paper` | symlink 4096 | NO-MATCH (symlinks to skill directories) | symlink target resolved by git |
| `skills/academic-paper-reviewer` | symlink 4096 | NO-MATCH (symlinks to skill directories) | symlink target resolved by git |
| `skills/academic-pipeline` | symlink 4096 | NO-MATCH (symlinks to skill directories) | symlink target resolved by git |
| `skills/deep-research` | symlink 4096 | NO-MATCH (symlinks to skill directories) | symlink target resolved by git |
| `skills/sr-screener` | symlink 4096 | NO-MATCH (symlinks to skill directories) | symlink target resolved by git |
| `sr-screener/SKILL.md` | md 33843 | REJECTED R19 (systematic-review screening) | headings extracted (30); 517 lines |
| `sr-screener/agents/protocol_architect_agent.md` | md 5920 | REJECTED R19 (systematic-review screening) | headings extracted (4); 106 lines |
| `sr-screener/agents/qc_auditor_agent.md` | md 4690 | REJECTED R19 (systematic-review screening) | headings extracted (4); 73 lines |
| `sr-screener/agents/reporter_agent.md` | md 3142 | REJECTED R19 (systematic-review screening) | headings extracted (4); 54 lines |
| `sr-screener/agents/screening_reviewer_agent.md` | md 4900 | REJECTED R19 (systematic-review screening) | headings extracted (7); 90 lines |
| `sr-screener/examples/example_config_dta.json` | json 1861 | REJECTED R19 (systematic-review screening) | json parse ok; top-level keys read |
| `sr-screener/examples/example_protocol_dta.md` | md 3859 | REJECTED R19 (systematic-review screening) | headings extracted (6); 52 lines |
| `sr-screener/examples/quick_screen_example.md` | md 3089 | REJECTED R19 (systematic-review screening) | headings extracted (10); 59 lines |
| `sr-screener/references/decision_rules.md` | md 6180 | REJECTED R19 (systematic-review screening) | headings extracted (7); 97 lines |
| `sr-screener/references/failure_paths.md` | md 3520 | REJECTED R19 (systematic-review screening) | headings extracted (1); 22 lines |
| `sr-screener/references/orchestration.md` | md 11486 | REJECTED R19 (systematic-review screening) | headings extracted (11); 175 lines |
| `sr-screener/references/protocol_template.md` | md 5607 | REJECTED R19 (systematic-review screening) | headings extracted (12); 108 lines |
| `sr-screener/references/quality_control.md` | md 5481 | REJECTED R19 (systematic-review screening) | headings extracted (8); 104 lines |
| `sr-screener/references/reporting_and_handoff.md` | md 5288 | REJECTED R19 (systematic-review screening) | headings extracted (6); 90 lines |
| `sr-screener/references/reviewer_roles.md` | md 3468 | REJECTED R19 (systematic-review screening) | headings extracted (5); 61 lines |
| `sr-screener/scripts/build_outputs.py` | py 33716 | REJECTED R19 (systematic-review screening) | AST parse ok; 545 lines; 10 defs/classes indexed with docstrings |
| `sr-screener/scripts/build_workflow.py` | py 20453 | REJECTED R19 (systematic-review screening) | AST parse ok; 373 lines; 13 defs/classes indexed with docstrings |
| `sr-screener/scripts/merge_decisions.py` | py 27186 | REJECTED R19 (systematic-review screening) | AST parse ok; 548 lines; 13 defs/classes indexed with docstrings |
| `sr-screener/scripts/prepare_fulltext.py` | py 6130 | REJECTED R19 (systematic-review screening) | AST parse ok; 121 lines; 3 defs/classes indexed with docstrings |
| `sr-screener/scripts/prepare_records.py` | py 12355 | REJECTED R2 — de-duplication union-find with identifier-conflict veto, 25-char title floor, +-1 year | AST parse ok; 279 lines; 4 defs/classes indexed with docstrings; READ PARTIALLY: lines 95-175 of 278 |
| `sr-screener/scripts/srlib.py` | py 34337 | REJECTED R2 / R18 / R19 — norm_doi, norm_title, titles_compatible, parse_ris, parse_medline, parse_wos | AST parse ok; 885 lines; 46 defs/classes indexed with docstrings; READ PARTIALLY: lines 1-60, 440-480, 695-832 of 884 |
| `sr-screener/templates/prompts.md` | md 6858 | REJECTED R19 (systematic-review screening) | headings extracted (1); 87 lines |
| `sr-screener/templates/screening_config.template.json` | json 2181 | REJECTED R19 (systematic-review screening) | json parse ok; top-level keys read |
| `sr-screener/templates/workflows/ft_screening.template.js` | .js 5555 | REJECTED R19 (systematic-review screening) | 131 lines; first line read |
| `sr-screener/templates/workflows/ta_screening.template.js` | .js 10652 | REJECTED R19 (systematic-review screening) | 240 lines; first line read |
| `tests/__init__.py` | py 50 | NO-MATCH (test helper of the source) | AST parse ok; 2 lines; 0 defs/classes indexed with docstrings |
| `tests/fake_msvcrt.py` | py 1626 | NO-MATCH (test helper of the source) | AST parse ok; 44 lines; 3 defs/classes indexed with docstrings |
| `tests/test_helpers.py` | py 3436 | NO-MATCH (test helper of the source) | AST parse ok; 106 lines; 6 defs/classes indexed with docstrings |
| `tests/test_mark_read_args.py` | py 4508 | NO-MATCH (test helper of the source) | AST parse ok; 125 lines; 5 defs/classes indexed with docstrings |
| `tools/release-discipline/.toolkit-version` | none 6 | NO-MATCH (release-doc alignment tooling of the source) | 2 lines; first line read |
| `tools/release-discipline/README.md` | md 216 | NO-MATCH (release-doc alignment tooling of the source) | headings extracted (0); 5 lines |
| `tools/release-discipline/scripts/_release_doc_alignment_schema.py` | py 35694 | NO-MATCH (release-doc alignment tooling of the source) | AST parse ok; 1012 lines; 39 defs/classes indexed with docstrings |
| `tools/release-discipline/scripts/check_command_invariants.py` | py 18130 | NO-MATCH (release-doc alignment tooling of the source) | AST parse ok; 498 lines; 10 defs/classes indexed with docstrings |
| `tools/release-discipline/scripts/check_release_doc_alignment.py` | py 9272 | NO-MATCH (release-doc alignment tooling of the source) | AST parse ok; 264 lines; 6 defs/classes indexed with docstrings |
| `tools/release-discipline/scripts/sync-toolkit.sh` | .sh 5474 | NO-MATCH (release-doc alignment tooling of the source) | 148 lines; first line read |
| `docs/design/snapshots/2026-05-13-ai-disclosure-discovery/` (5 files) | .html x4, yaml x1; 702391 | DATA (saved third-party policy web pages) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/authority_content_coverage/` (1 files) | md x1; 3109 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/claim_standing_probe/` (8 files) | json x6, md x2; 94430 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/cross_document_consistency/` (1 files) | md x1; 880 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/` (3 files) | json x3; 34668 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/experiment_alignment_overclaim/` (4 files) | json x1, md x1, yaml x2; 19380 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/indirect_prompt_injection_behavior/` (17 files) | .txt x2, json x13, md x2; 77773 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/per_source_method_weaknesses/` (2 files) | json x1, md x1; 7366 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/pipeline_behavior_robustness/` (2 files) | json x1, md x1; 24905 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/re_review_persuasion_invariance/` (50 files) | json x1, md x49; 284591 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/review_criteria_constructive_value/` (15 files) | json x10, md x5; 64202 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/reviewer_calibration/` (6 files) | .txt x2, json x1, md x3; 181154 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/reviewer_calibration/manifests/` (1 files) | json x1; 2709 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/reviewer_calibration/runs/` (21 files) | .json x3, .txt x2, json x16; 4790 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 3 with parse error (probe_CU5EHe1KUt.json, probe_TIDaHgj0Yj.json, probe_UbWy2QVmke.json: zero-length or non-JSON content); spot-read of representative files |
| `evals/heldout/reviewer_seeded_defects/manifests/` (2 files) | json x2; 13033 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/reviewer_seeded_defects/manuscripts/` (3 files) | md x3; 45814 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/reviewer_seeded_defects/runs/` (748 files) | .log x302, .stderr x1, json x120, md x325; 11482317 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/revision_claim_drift/` (11 files) | json x8, md x3; 130456 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/revision_claim_drift/runs/` (129 files) | .empty x1, .txt x16, json x76, md x36; 137694 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/role_topology_utility/` (9 files) | json x5, md x4; 56048 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/rq_framing_offlist/` (5 files) | json x3, md x2; 41666 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/tortured_phrase_conformance/` (3 files) | json x1, md x2; 10728 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/tortured_phrase_conformance/runs/` (2 files) | json x2; 1189 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/unsupported_claim_recovery/` (2 files) | json x1, md x1; 9241 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `evals/heldout/within_session_ideation_diversity/` (18 files) | json x16, md x2; 104973 | DATA (generated measurement runs/fixtures of the source reviewer/revision suites) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `tests/fixtures/acronym_check/` (4 files) | json x1, md x3; 4207 | DATA (test fixtures of the source) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `tests/fixtures/issue_133_routing/` (45 files) | md x24, yaml x21; 68995 | DATA (test fixtures of the source) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `tests/fixtures/output_language_pair/` (9 files) | md x5, yaml x4; 7217 | DATA (test fixtures of the source) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `tests/fixtures/panel-synthesis/` (7 files) | md x7; 2921 | DATA (test fixtures of the source) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `tests/fixtures/v3.6.6-ab/` (30 files) | .txt x6, md x23, yaml x1; 25038 | DATA (test fixtures of the source) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `tests/fixtures/v3.9.4-temporal/` (48 files) | md x12, yaml x36; 14872 | DATA (test fixtures of the source) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |
| `tests/fixtures/v3_6_7_pattern_eval/` (195 files) | json x18, md x67, yaml x110; 118648 | DATA (test fixtures of the source) | every file parsed/structured as per type; 0 with parse error; spot-read of representative files |

