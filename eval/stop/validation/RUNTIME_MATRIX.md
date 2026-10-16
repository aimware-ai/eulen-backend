# Evaluation findings → code → production runtime

Every finding from the F1–F6 closure evaluation, traced to the executable path that carries
it and to the test that pins it. Audited 2026-10-15. "Runtime" means the code a deployed
worker or API process executes, not a script or report. Tests marked *DB* need Postgres and
run only in scoped GitHub Actions.

## Findings acted on in production code

| # | Finding (evidence) | Production code path | Pinned by |
|---|---|---|---|
| 1 | Hosted reranking reached only the platform cost stream: 57 pilot rerank receipts, none on a student's reservation (run 38659510195). Founder decision 2026-10-15: charge it. | `Reranker.rerank(..., charge=)` (`eulen/knowledge/rerank.py`); `charging.charger` binds the request's action; wired in `CorpusSource` (book library, personal material), `AcademicSource`, `PaperPassageSource`, `WebSearchSource`. Architecture §32.83. | `tests/eulen/knowledge/test_rerank.py` (action takes the receipt instead of the platform; unbilled route charges nobody; each billed retry once); `test_visual_page_source.py` *DB*: one `reranking` ledger line on the student's reservation, nothing on the platform |
| 2 | DeepInfra refuses page images sent as `input_type: document`; the vendor documents images as passages (run 38653681585). | `visual_embedding.provider_input_type`, used by `VisualEmbeddingClient._embed`; shared with `tools/pixel_retrieval.py` so evaluation sends the production request. | `tests/eulen/inference/test_visual_embedding.py`; `tests/tools/test_pixel_retrieval_arms.py` |
| 3 | The refusal is model-level: every image refused identically under both roles (runs 38653681585, 38657402822). Ingestion sent one doomed request per page. | `ingest.build_page_embedder`: after a 405 the run stops sending page images, logs the provider's reason once at error level; other 4xx stay per page; the next run retries. | `test_ingest_entry_point.py`: live refusal replayed through the production route (no vector, no charge, later pages not sent); page-specific 400 does not stop the run |
| 4 | Visual Hold must degrade, not fail (VISUAL_CONTRACT.md). | `VisualPageSource.search` catches any visual failure and serves hybrid ranking; `ProviderRejectedRequestError` is an `InferenceError`, caught at ingestion; it is not a `ProviderError`, so it never trips §20.5's breaker. | `test_visual_page_source.py` *DB*: the live 405 falls back to hybrid ranking with the student charged only for the rerank |
| 5 | The same unbounded-URL defect class as the HTTP 414 (run 38668633323) exists on the request path: a turn's whole message, pasted text included, became Brave's `q`; Brave documents 1–400 characters and at most 50 words. | `websearch.brave_query` bounds `q` to whole leading words inside Brave's limit. | `tests/eulen/knowledge/external/test_websearch.py`: Arabic, English and single-token long turns |
| 6 | A stopping-embedding outage must never let a semantic threshold fire on lexical coverage. | `StopWeights.semantic` is always set (`deep_research._stop_weights`); `RunTermStatistics.satisfied` refuses to stop without a current semantic score; a failed measurement clears the old one. | `test_stopcondition.py` (unit); `test_run_lifecycle.py` *DB*: the evidence that saturates a measured run, with the embedder down, runs to its ceiling and never ends `saturated`, in Arabic and English |
| 7 | The final gate's coverage audit (run 38787181826): `_stop_embedding` caught `HoldExhaustedError` as an unavailable embedding, so the handlers that end research on an exhausted hold never ran. | `deep_research._Execution._stop_embedding` re-raises hold exhaustion; `_research` stops on `CREDIT_CEILING` at the first measurement, after a round's measurement, at a search's query vector, or at the next round. | `test_run_lifecycle.py` *DB*: one test per point the hold can run out |
| 8 | An answer released uncited after a second violation (§10.12) kept the spans that had verified as `verified` citations, which the thread's sources, the page jump and the export render — a source shown for a claim the answer no longer attributes (scoped run 38801801046). | `citations.withdrawn` keeps only the failed spans, for §25.3's failure rate; applied where `strip_all` releases an answer in `chat.turn` and in both of `deep_research._Execution`'s release paths. Model-facing text unchanged, proved by the recomputed surface in `reconciled.json`. | `test_citations.py` (unit); `test_grounded_turn.py` *DB* and `test_research_jobs.py` *DB*: a mixed answer released uncited keeps only its failed span, unverified |

## Findings confirmed already present in production (no change needed)

| Finding | Where it holds | Pinned by |
|---|---|---|
| The pilot's candidate arm ran production's stopping configuration: the evaluation environment pins only models and routes; thresholds 0.55 EN / 0.70 AR, 3 sources, semantic on are `config/base.py` defaults, as registered in the pilot journal. | `config/base.py`; `eval/economics/calibration.env` | pilot registration event |
| The pilot used production's stopping embedder. | `eulen/agent/jobs.py` passes `runtime.embed`; the worker builds it with `chat.runtime.build_embedder`, the function the pilot used. | `test_run_lifecycle.py` *DB* |
| Stopping and retrieval embeddings are charged to the run; every generation and embedding receipt reconciled to a ledger line on the run's reservation (pilot: 8 of 8 runs exact). | `deep_research._stop_embedding` / `_meter_embedding`; `metered.Turn` | `test_run_lifecycle.py` *DB* |
| Arabic thresholds follow the question's language, not the student's interface preference. | `knowledge.text.query_language`; `deep_research._Execution` | `test_run_lifecycle.py` *DB* (both directions) |
| The baseline arm disables early stopping entirely, not merely the semantic signal. | `_stop_weights` keeps `semantic=True`; `satisfied` never stops without a score | `test_stopcondition.py` |
| A provider failure charges the student nothing. | `metered.Turn` records only provider-returned usage | `test_metered.py` |

## Evaluation-only findings (no production counterpart)

| Finding | Where it lives | Pinned by |
|---|---|---|
| Wikipedia identity batches overflowed the URL (HTTP 414). | `tools/stop_families.request_metadata` (form-encoded POST) | `test_stop_families.py` |
| A rejected provider call was journalled as a model mismatch. | `tools/stop_workload.Receipts.response` | `test_stop_workload.py` |
| Pilot provider spend reached only local journals, not §18.9's register. | `Receipts.spend` files every priced receipt under `retrieval_eval_tier2`, the stopping evaluation's existing activity | `test_stop_workload.py`; `test_evaluation_spend_coverage.py` |
| Evidence digests depended on the checkout's line endings. | `tools.paths.text_sha256` / `text_bytes`, used by `stop_calibration`, `stop_workload`, `memory_eval`, `free_stack_decide` | `test_memory_record.py`, `test_stop_calibration.py` |
| Stop tools read `os.environ` outside `config/`. | `tools.stop_evidence.require_commit`; the workflow passes `--sha "$GITHUB_SHA"` | `tests/config/test_configuration_surface.py`; `test_stop_workload.py` |
| Pixel-arm tests mocked a retired visual contract. | `tests/tools/test_pixel_retrieval_arms.py` | itself |
| A harness fake rejected the inference builder's `http_client` seam. | `tests/tools/product_path.recorded_route` | the eleven product-path harness tests |

## Not converted into production behaviour, and why

| Item | Reason |
|---|---|
| A guard against a provider tokenising an image data URI as text. | Production pages render at 1,536 px, so the URI is far beyond the 10,240-token context and the provider rejects it (observed 2026-09-10). No evidence of silent truncation exists; a token ceiling would be a guess. `tools.stop_visual` checks it at verification time. |
| Any change to stopping thresholds. | Pilot evidence is four development questions; tuning on it would optimise for those cases, which the protocol forbids. |
| A Tavily query bound. | Tavily documents no query limit; inventing one would be a guess. |
| Visual retrieval on a new provider or model. | Founder decision pending procurement (VISUAL_CONTRACT.md). |
