# Paired production-loop development pilot

The user approved the $2 aggregate provider cap on 2026-10-14. This pilot
does not establish stopping safety, answer quality, representative efficiency, or
held-out acceptance.

The first execution, [38627862346](https://github.com/aimware-ai/eulen-backend/actions/runs/38627862346),
passed 2,434 affected tests but failed exporting the first arm's ledger because SQL
column names differ from mapped Python attributes. The retained journal contains
provider receipts, but no completed paired comparison or exported settlement.
Seven visual queries also returned HTTP 422 through an unintended separate client.
The reconciliation journal reserves their full-context cost ($0.00071680); it does
not claim measured usage. These failed requests remain charged against the same
$2 aggregate cap. The transport wiring and empty eligible-page check are repaired
separately, with integration verification still required before rerunning.
The first run's analytics mirror also overrode `append` instead of the stream's
actual `record` method, so it retained no cost-event mirror. The repair overrides
the real interface explicitly and has a regression test. Original provider receipts
remain intact; they do not prove missing credit-ledger or analytics reconciliation.

Use existing development questions `en-stop-001`, `ar-stop-001`, `en-stop-002`, and
`ar-stop-002`, each with candidate and baseline arms (eight runs). The questions'
human authorship is unverified; independence between the four questions is unreviewed.
Eight runs are not eight independent acceptance trials. The controlled development
corpus contains public source excerpts across multiple works. Current independent
adjudication has not yet accepted the entire corpus; original relevance labels
are excluded from execution and cannot establish sufficiency.

The actual source file is `eval/gold/v2/corpus.jsonl`, containing DOAJ article
metadata (titles and abstracts). DOAJ's [current terms](https://doaj.org/terms/)
make article metadata available under CC0; this does not assert a license for
the full articles. The pilot records the actual corpus file's SHA256. Four
uncleared documents remain excluded by the production retrieval license gate.

Drive the actual `deep_research.start` and `execute` path, using real PostgreSQL
with pgvector, Redis admission and streams, credit reservation and settlement,
indexed corpus retrieval, provider planning/tools/synthesis, Qwen query and stopping
embeddings, and hosted reranking. Restrict retrieval to the controlled indexed
corpus (rung 1), explicitly limiting what the result can represent. Index actual
chunk text rather than substituting the earlier title-plus-chunk stopping vectors.
Keep production research ceilings. Randomize the eight runs with fixed seed
20261014, assigning fresh accounts and threads to avoid history or bucket carryover.
The baseline disables semantic stopping solely for comparison while retaining
vector retrieval; it omits candidate stopping-diagnostic embedding work. Report
that difference in any later cost comparison.

Use the committed serving configuration in `eval/economics/calibration.env`:
DeepSeek V4 Flash 0731 (1,048,576 context; $0.06 input, $0.015 cached input,
$0.18 output per million), Qwen3 Embedding 0.6B and Qwen3 Reranker 0.6B
(32,768 context; $0.01 input per million). The official sources were read
2026-10-14: [generation](https://deepinfra.com/deepseek-ai/DeepSeek-V4-Flash-0731),
[embedding](https://deepinfra.com/Qwen/Qwen3-Embedding-0.6B), and
[native rerank usage](https://deepinfra.com/Qwen/Qwen3-Reranker-0.6B/api).
Catalog versions, raw responses and returned counts determine measured costs;
published unit rates alone do not prove an invoice reconciliation.

Proposed provider cap: **$2 aggregate across all attempts**, including index setup,
generation, query/stopping embeddings, reranking, failed calls and retries.
Planning estimate: **$0.03–$0.30**, not a measured result. Every physical HTTP
attempt holds its full advertised input context and requested output cap before
transmission, under an asynchronous lock. Only a validated returned receipt releases
the difference; missing/invalid usage retains the full hold across later attempts.
The pilot refuses unregistered endpoints, models, tiers and streaming calls.
Runner charges apply separately. Annotation/answer judging is outside this cap.

Preserve registration and arm order; request JSON without headers/credentials;
provider-returned input/cached/output counts, models, IDs, statuses, timings and
price versions; full raw embeddings in a private artifact; completed-round evidence
and actual final message; credit-ledger rows and all cost events, including
platform reranking. Use a migrated scratch database and disposable CI Redis,
with no production analytics publication. Retain partial/failing evidence and fail
the job; no partial result passes a quality or efficiency gate.

Invocation after approval: dispatch `ci.yml` on the fix branch with an explicit
affected test selection, `stop_evaluation=workload` and `stop_budget_usd=2`. The
workload job depends on those tests and type checking; dispatch only after every prior
same-ref workflow is terminal. The tool itself refuses execution outside GitHub
Actions. Fast request-hook and cap tests are local; actual workload execution is
exclusively scoped GitHub Actions. Independent blinded answer judging, representative
calibration and fresh human-authored held-out acceptance remain separate required
work, rather than claims this pilot can make.
