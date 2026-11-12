# Reservations audit

Read from the code at `94679cae` (`feat/subscription-restructure`) before any change. Each finding
names where it is, what class of problem it is, and what became of it. Statistics are in
`recorded/report.json` and `simulation/report.json`, both reproducible offline.

## The verdict

**The mechanism was sound, and the quantity it was given was wrong.** Holds, refunds, settlement,
admission and concurrency all do what they are designed to do. The 34 failures have one cause:
a call's *hard bound*, built to be an upper limit no call reaches, was being used as the amount to
*hold*, which is a prediction that only decides whether work may start. At the previous provider's
prices that happened to fit. At DeepSeek's peak price it does not.

| Quantity | Real | What was held or assumed | Multiple |
|---|---|---|---|
| A default chat turn | 13.4 credits median, 33.0 at P95 | 1,074 credits as the ceiling's generic worst case | 32× the P95 |
| One Deep Research run | 19–61 credits (8 runs) | 425 credits to open | 7–22× |
| One Council session | not yet measured | 1,616 credits to open | n/a |
| One citation correction | a turn's cost, about 13 credits | 116 credits against a 37-credit budget | 9× |

Those multiples come from the bound's own construction: 262,144 prompt tokens × 1.25 uncached and
96,000–128,000 output tokens, for calls that measurably read 2,900 and write 3,500 at the median.

## Findings

| # | Class | Finding | Where | Status |
|---|---|---|---|---|
| R1 | Estimation | A call's hard bound was the size of the hold, for Deep Research, Council, the writer and absorbed corrections. Root cause of all 34 failures | `deep_research.opening_hold`, `council.opening_hold`, `metered._may_absorb`, `drafting`, `card_generation`, `tasks` | Fixed: holds are predictions |
| R2 | Algorithm | The ceiling was checked per action, against a generic full-context worst case, because no prompt exists at admission. At $89/yr it left 38% of the ceiling unusable one message at a time, and 100% at three concurrent | `credits._refused_by_cost` | Fixed: checked per call, on the real prompt |
| R3 | Accounting | The query for open retentions tested `retention_charged_credits IS NULL`, but `settle` writes 0, so it never matched | `ledger.running_bound` | Fixed |
| R4 | Accounting | A call that never reported was recorded as `unaccounted_credits`, then left out of the ceiling sum | `ledger.cost_since` | Fixed |
| R5 | Accounting | Eulen's own lines (failures, corrections) on an action paid from purchased credits were excluded | `ledger.cost_since` | Fixed |
| R6 | Accounting | An overrun on a purchased-credit action that the balance could not cover was excluded | `ledger.cost_since` | Fixed |
| R7 | Concurrency | A top-up took effect only when its movement landed, after the admission lock was gone, so a second admission could use the same room | `credits.top_up` | Fixed: held as an exposure until it lands |
| R8 | Retries | The SDK retried a connection lost after the request left, so a billed attempt could vanish | `client.py`, `max_retries` | Fixed: only attempts that certainly cost nothing are retried |
| R9 | Failures | A lost connection, and an answer with no usage block, recorded nothing, though the provider may have billed both | `metered.Turn.complete`, `parse` | Fixed: filed at the bound |
| R10 | Failures | With no retry allowed, a provider `503` was reported as a failed validation | `structured.py` | Fixed |
| R11 | Failures | A call lost to a dead process or a cancellation left no trace once its action closed | `ledger.release`, `settle` | Fixed: its bound stays on the record |
| R12 | Failures | Post-turn work had no hold and no check | `metered.attributed` | Fixed: each call is checked |

## Examined and found correct

- **Refunds.** `release` and `settle` are idempotent, and a released action's lines become Eulen's.
  Nothing charges twice or refunds twice.
- **Admission concurrency.** `reserve` checks and writes under one per-student advisory lock, in one
  transaction. A pending row is counted, so two admissions cannot both see room.
- **Peak pricing.** The catalog holds DeepSeek's peak rate, so a bound is never below the invoice,
  and off-peak the true cost is half what is recorded.
- **Input estimation (recorded).** The provider's count never exceeded 1.198× the estimate over 982
  turns, inside the 1.25 tolerance, and was 0.98× at the 262,144-token operating point.
- **Context consumption.** No context limit was changed, and none needed changing. A bound now uses
  the prompt that exists, so the 262,144-token budget costs what a call really sends.
- **Other platform costs.** Every call to `record_platform_call` is either not a student's (a
  textbook, an evaluation, a recap, whose bound the ceiling already deducts) or has no reservation
  to charge.

## What the recorded evidence cannot settle

Everything above was measured on an earlier checkpoint of the served model behind another provider.
`PROTOCOL.md` registers what must be measured on the served route, and how each outcome is read.

One assumption cannot be measured by any test: that a `5xx` response is not billed. It ended with no
completion and no usage block, so nothing is recorded for it. If an invoice ever disagrees,
`tools.reconcile_invoice` is where it would show.

**A statistical caution.** Holds sized from the 72 primary turns of each dial let 11–14% of the
36 held-out turns cost more than their hold, against a 5% target (`recorded/report.json`). The
samples are small and the two splits differ in content. It affects only how often an action is
debited a little after the fact, never the ceiling, but it is a reason for the next calibration to
measure more turns.

## Found after the first report, 2026-11-09

The first audit followed model calls. Tracing every other way a student's action can spend found
two more, neither of which the model-call gate could see.

- **R13. OpenAlex searches were charged after the call.** About one credit each, unchecked, inside a
  turn or a research round. Near the ceiling a run could pass it by up to a round's searches. Fixed:
  each clears at its exact price first (`CreditService.open_vendor_call`). A search that fails stays
  on the record unless the vendor refused it (`tests/eulen/knowledge/external/test_academic_ceiling.py`).
- **R14. Embeddings had no check and no known worst case.** A student's message was embedded in
  full, at any length. First fixed by not embedding text past 32,768 estimated tokens, and by
  keeping room under the ceiling for the rest. Replaced on 2026-11-10: every embedding clears the
  ceiling at its bound (`CreditService.open_compute_call`), and a long text is cut into pieces and
  pooled, so all of it is read and no margin is kept.

Checked and already covered: web search (its own hold at the exact price), page reads (a top-up at
the scrape's bound), OCR and transcription (a top-up to the file's bound), and library indexing.
The reranker and the page embedder, activated on 2026-11-10, clear the same way.

Found while closing the work on 2026-11-10:

- **R15. A `5xx` was assumed to be free on every path but a stream.** The ledger had no line for a
  failed `complete` or `parse`, nor for an attempt that was retried and then succeeded. Whether
  DeepSeek bills one could not be shown either way (`RESULTS.md`). Fixed: every attempt a `5xx` ends
  files its input as Eulen's own, flagged `estimated`, so the ceiling holds whichever way the
  invoice falls and the student is not charged.
- **R16. The gateway was free to route student content to providers that keep it.** Its default
  admits them, and no request said otherwise. Fixed: every embedding and rerank says
  `provider.data_collection = deny`.
- **R17. `tools.hold_validation` priced turns differently from the record it judged.** It subtracted
  cached tokens from a count that already excluded them, and dropped calls the record includes. The
  first results it gave were wrong, and said 96% coverage was enough. Priced as the record is, 97%
  is the smallest coverage that meets the target. `test_a_turn_costs_what_the_shipped_record_says_it_cost`
  keeps the two from diverging again.
- **R18. Refused requests kept their bound in the Deep Research workload's budget.** DeepSeek rejects
  `json_schema` at request time, and `structured.py` falls back to `json_object` as designed. The
  harness held the refused call's 96,000-token bound for good and stopped itself. Fixed in the harness.

## Found while accounting for every route, 2026-11-11

The founder directed that every cost a student's action can cause be recorded, with nothing
exempt (§32.110). Following each billed vendor from the call to the ledger found eight paths where
an attempt that may have been billed left no line, or one below what it could have cost.

- **R19. A gateway embedding that failed recorded nothing.** OpenRouter says a failed request "may
  still be charged for the prompt processing cost". Nor did an attempt that was retried before one
  succeeded. Fixed: each such attempt is filed at its input bound as Eulen's estimate, and an
  embedding clears the ceiling for every attempt it may make (`client.failed_embedding_calls`,
  `Embedding.as_model_calls`, `runtime.embedding_attempts`).
- **R20. A rerank a `5xx` ended was concluded unbilled**, so its exposure left the record. Fixed:
  it stays at that attempt's bound (`rerank.py`).
- **R21. The page-embedding query cleared one attempt and retried up to three**, and a failure that
  may have been billed was dropped. Fixed: it clears for every attempt and files each unanswered one
  (`visual_embedding.py`, `library.VisualPageSource`).
- **R22. A web search that failed after reaching the vendor recorded nothing.** Fixed: a `5xx`, a
  timeout or a lost connection files one request as Eulen's estimate; a refusal and a request never
  sent file nothing (`websearch.may_have_been_billed`).
- **R23. A hosted-browser session that failed to open recorded nothing**, unless the failure was a
  session error with its own minutes. Fixed: it is filed at the session's bound (`fetch.py`).
- **R24. Transcription was retried inside the SDK, out of sight,** and a failed one recorded
  nothing. Fixed: three attempts made here, each one a `5xx` or a lost connection ends filed at the
  recording's own length (`transcribe.py`).
- **R25. An OCR analysis accepted and never read, or ended by a `5xx`, recorded nothing.** Fixed:
  each is filed as one page (`azure_ocr.Unconfirmed`).
- **R26. A Firecrawl scrape was retried inside the SDK, out of sight, and one the client abandoned
  recorded nothing**, though Firecrawl may finish and bill it. Fixed: three attempts made here, each
  sent and never answered filed at the scrape's bound, and its pacer hold kept (`firecrawl._retried`,
  `fetch._rung_two`).

Every new estimate is Eulen's (`Attribution.PLATFORM`, `FAILED_ACTION`): it counts against the
student's ceiling and is never charged to them.

- **R27. Agent-task monitoring checks dropped an unanswered Firecrawl attempt.** `MonitoringMeter`
  kept only confirmed credits, so R26's estimate never reached the ledger on this path. Fixed: the
  meter keeps unconfirmed credits apart, and the task runner files them as Eulen's estimate on every
  outcome, a check that raised included (`tasks._unconfirmed`). `tasks.py` is fingerprinted by the
  hold record with no model-facing extractor, so its re-measurement is deferred by founder decision
  (`../economics/holds/deferred_remeasurement.json`).

Found in the documents while doing so, and corrected: the architecture's §18.1 table still showed the
windows of 2026-11-08, and OPERATIONS still told an operator to set Stripe to that day's prices and
named the retired provider's models in its invoice example.
