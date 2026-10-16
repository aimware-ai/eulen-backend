# F1–F6 Deep Research closure status

Branch `fix/agentic-boundary-f1-f6`. Written 2026-10-15 from evidence on the branch.
Full closure requires technical completion, scientific validation and production
readiness. **Only the first is met. F1–F6 is not fully closed.**

| Tier | Status | Basis |
|---|---|---|
| Technical completion | Met within the tested scope | Scoped CI, live paired pilot, final full gate (below) |
| Scientific validation | **Not met; not attainable within the authorised budget** | 0 held-out clusters evaluated |
| Production readiness | **Not met** | Scientific validation absent; visual retrieval provider-blocked |

Passing CI shows implementation correctness within the tested scope. It does not
establish the premature-stop target. The two are reported separately below.

## 1. Technical completion

F1–F6 were implemented in `1203a31` (parallel research and recovery sweep, stopping
criterion, research budgets, DST-safe scheduling, checkpoint/lease resumability with
exactly-once settlement, progress streams and cancel) and hardened in later commits
on this branch. Evidence for this tier:

- [Run 38659510195](https://github.com/aimware-ai/eulen-backend/actions/runs/38659510195)
  at `5c31f55`: 2,692 affected tests passed, 0 skipped, across agent, data, accounts,
  analytics, inference, knowledge and evaluation tools.
- The same run drove the real `deep_research.start`/`execute` path eight times against
  PostgreSQL with pgvector, Redis admission and streams, credit reservation and
  settlement, indexed retrieval, DeepSeek generation, Qwen embeddings and hosted
  reranking. All eight runs completed; every provider call returned a priced receipt;
  ledger rows exported. Details: `WORKLOAD_PILOT.md`.
- Final-SHA full gate: see §5.

Defects found and fixed in this closure pass:

| Defect | Evidence | Fix |
|---|---|---|
| Visual pages sent under `input_type: document`, which the model vendor does not accept for images | run 38653681585 (405) | `passage` role, `10ab397`; still refused, see §3 |
| Visual diagnostic could not tell a read image from a data URI tokenised as text | review | production render settings and image-consumption check, `10ab397` |
| A rejected provider call journalled as "returned model differs" | `visual-38653681585-1.jsonl` | names the HTTP status, `c306acb` |
| Wikipedia identity batches failed with HTTP 414 (Arabic titles overflow the URL) | run 38668633323 | form-encoded POST body, `1193bd6` |
| No reproducible pilot summary | — | `tools.stop_pilot_report` with tests, `c306acb` |
| Hosted reranking never charged to the student who caused it (57 pilot receipts, none on a reservation); founder decision 2026-10-15 | run 38659510195 ledger export | charged to the requesting action, Architecture §32.83 |
| Ingestion sent every page to a route that refuses images for the model | runs 38653681585, 38657402822 | per-run stop after a 405 |
| A long turn became Brave's whole `q`, beyond its documented 400-character / 50-word bound | HTTP 414 audit | `websearch.brave_query` |
| Pilot spend never reached the §18.9 register | `test_evaluation_spend_coverage` | filed under `retrieval_eval_tier2` |
| Stop tools read the environment outside `config/`; pixel-arm tests and a harness fake out of date; evidence digests varied with line endings | full gate run 38768751907 (26 failures) | see `RUNTIME_MATRIX.md` |
| The full gate passed every test and failed the 95% coverage floor (94.12%): the evaluation tools were tested only at their pure edges, and F1–F6 failure paths not at all | full gate run 38787181826 | end-to-end tests of every tool and of those paths; dead code they exposed removed |
| A stopping measurement the hold could not cover was logged as a provider outage, and the run tried another round before stopping | coverage audit of run 38787181826 | hold exhaustion re-raised; the run stops on `credit_ceiling` where it ran out |
| An answer released uncited (§10.12) kept the spans that had verified as `verified` citations, so the thread, page jump and export could show sources for claims it no longer attributes; in chat and Deep Research alike | scoped run 38801801046 | `citations.withdrawn`: only the failures are kept, for the failure rate |
| That fix moved `citations.py`'s digest, so the holds record's staleness gate failed: nothing proved the record still described what a turn sends | full gate run 38808243851 | the module's model-facing surface (corrective instruction; how an answer is parsed and stripped before it becomes history) is now recomputed by the suite, is identical at the measured revision and on the tree, and is declared in `reconciled.json` — no re-measurement, no spend |
| The full gate was cancelled at the Test job's 90-minute bound with no test hung: the suite takes ~57 min on a normal runner, and that run's was about twice as slow | full gate run 38817238876 | the job bound raised to 150 minutes (founder decision); the 300 s per-test ceiling still names a hang |

Every finding is traced from evidence to the production path that carries it, with the test
that pins it, in `RUNTIME_MATRIX.md`.

## 2. Scientific validation

Target: premature saturation stops ≤ 0.25%, one-sided 95% upper bound, clustered by
independent question. Current evidence: **no held-out cluster has been evaluated**, so
no valid bound exists. The pilot's four questions are calibration-era development
cases and cannot be used as held-out evidence. Its one early stop (`ar-stop-002`) has
no adjudicated sufficiency label, and `tools.stop_safety` refuses unresolved labels.

Exact Clopper–Pearson requirements (`tools.stop_pilot_report`, reusing
`tools.stop_safety.upper_bound`):

| Premature stops observed | Pooled 95% | Per language, simultaneous 95% |
|---|---|---|
| 0 | 1,197 | 1,474 (2,948 total) |
| 1 | 1,896 | 2,227 |
| 2 | 2,517 | 2,888 |

Measured costs per independent cluster: paired candidate+baseline runs $0.01455
(pilot), all-in blinded judging with adjudication $0.03200 (`judges-*.jsonl`, rejected
calls included). Replaying the candidate's stop decision over a recorded baseline
trace is valid in this code: each round's tool loop and evidence precede the stop
check (`eulen/agent/deep_research.py`), confidence never enters the transcript, and
the run already replays stopping embeddings on resume.

| Design | USD per cluster | Zero-failure pooled (1,197) | Zero-failure simultaneous (2,948) |
|---|---|---|---|
| Paired runs + judging | 0.04655 | $55.73 | $137.24 |
| Baseline trace replay + judging | 0.03928 | $47.02 | $115.81 |

These assume zero failures; one failure raises the requirement by 51–58%. Judging
is about 81% of the replay design's cost, so selective third-judge adjudication is
the largest remaining saving. Within the unspent pilot cap ($1.93), 41 clusters
would give a zero-failure bound of 7.05%, 28 times the target, and that cap is not
approved for held-out work in any case.

**Conclusion.** Statistical certification is mathematically impossible within the
authorised budget. This is not a claim that the stopping rule is unsafe: on the pilot,
the candidate declined to saturate on both English questions that blinded
adjudication had judged answer-insufficient, and its one early stop lost no curated
source that its baseline later found. Those are development observations only.

**Conditional acceptance requested.** Accept technical completion now, with the
stopping rule shipped under its current conservative thresholds and the safety
target recorded as unproven. Certification requires a founder-approved budget of at
least $47 (pooled) or $116 (simultaneous Arabic/English) at measured rates, a sealed
TyDi QA split with the blinded multi-source screen (decided 2026-10-15), and the
resolved question-family identities from §4.

Answer quality, Arabic clause coverage and representative efficiency were not
measured: judging is outside the approved pilot cap, and no adjudication exists for
the Arabic pilot cases.

## 3. External provider blocker: visual retrieval (temporary Hold)

DeepInfra refuses image input for `nvidia/llama-nemotron-embed-vl-1b-v2` on every
contract equivalent to the validated `visual_text` formulation (HTTP 405 under both
document roles, 422 on the native field). NVIDIA's hosted endpoint is trial-only for
production, and NVIDIA's production route needs an AI Enterprise licence or a Cloud
Partner. Visual retrieval is on a temporary operational Hold with the validated
hybrid fallback. This is not evidence of visual capability. Full record, measured
quality impact and exit criteria: `VISUAL_CONTRACT.md`.

## 4. Question-family identities

[Run 38766468498](https://github.com/aimware-ai/eulen-backend/actions/runs/38766468498)
resolved the sealed TyDi QA pool's article identities through the public MediaWiki
API after the HTTP 414 fix (`evidence/families-38766468498-1.json`): 32,172 of 32,303
questions resolved to a Wikidata subject; 131 remain unresolved and stay in the pool
for review rather than being dropped. There are 17,290 distinct subjects, 751 of them
shared across Arabic and English. Questions on one subject must share a cluster, so
17,290 bounds the independent families before semantic, template and multi-source
review, which have not been done. Volume is not the constraint on certification;
budget and the multi-source screen are. No split is assigned and nothing was scored.

## 5. Final-SHA verification

The branch's head commit is the final implementation SHA. It is verified by an
unscoped `ci.yml` dispatch (lint, type check, the full test suite with its coverage
floor, Tier 1 retrieval evaluation, evidence and build) with no provider workload.
That run's result is reported in the branch handoff rather than here, because
recording it in this file would change the SHA it describes. Verify with
`gh run list --branch fix/agentic-boundary-f1-f6 --workflow ci.yml`.

## Spend

| Scope | Approved | Accounted |
|---|---|---|
| Paired development pilot, all attempts | $2.00 | $0.06639476 |
| Visual contract diagnostic, all attempts | $0.01 | $0.00020502 |
| Wikipedia identity metadata | none needed | $0 (public API) |

Runner charges are separate and not included.
