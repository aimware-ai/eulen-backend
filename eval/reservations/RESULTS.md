# Reservations: what the paid measurements found, 2026-11-09

All runs were approved by the founder on 2026-11-09, each under its own cap. Rules for reading them
were written first (`PROTOCOL.md`). Raw provider responses are in `probe/<run>/journal.jsonl`.

## Verdicts

| Fact | Result | Allowed | Evidence |
|---|---|---|---|
| `max_tokens` is honoured | Exactly, 16 of 16 requests at all four levels, streamed and not | 1.07× | `probe/42540129080` |
| Provider input against our estimate | At most 1.055×, up to 262,144 tokens, in English, Arabic and mixed text | 1.25× | `probe/42540129080` |
| Cached input is reported where the ledger reads it | Yes: 7,552 of 7,752 on a repeated prefix | n/a | `probe/42540129080` |
| DeepSeek bills the catalogued peak rate | Yes, to within 0.03% (control arm) | n/a | `probe/42543546485` |
| A closed stream is billed in full | **No.** 0% of a full bill across 15 streams | ≤ 20% stops, ≥ 80% full | `probe/42543546485` |
| An abandoned request is billed in full | **No.** 5.6% across 5, one cent of the balance's resolution | as above | `probe/42543546485` |
| OpenRouter charges what we catalogue | It charged less: the catalogue is 5.5% above its reported cost, which is the fee-inclusive rate by design | n/a | `probe/42551439087` |
| A hold's ledger total matches what the account was charged | Yes: $1.094 expected, $1.09 charged | 5% or one cent | `calibration-evidence/42558779244`, here `../economics/holds_deepseek/balances.jsonl` |

The first disconnect run (`probe/42537274896`) settled nothing, as its own rule required: it read
the balance before the control's charge had landed. Billing was seen to take up to 9.5 minutes. The
wait was lengthened to 12 minutes before the repeat, and the amendment is recorded in `PROTOCOL.md`.
The balances of that first run are consistent with the repeat's verdict.

## What a turn costs on the served model

Measured over 216 turns, at DeepSeek's peak price, in credits ($0.001).

| Level | Typical | Hold (95th percentile) | Largest seen |
|---|---|---|---|
| None | 3.9 | 7 | 7.1 |
| Low | 7.6 | 15 | 18.3 |
| High | 9.3 | 20 | 30.7 |
| Max | 13.8 | 48 | 55.8 |

A turn's post-turn work retains 3 more. A Council session at High cost 47 to 227 credits, 121 on
average over six, and now holds 228 instead of 1,616: the costliest of the six, since whole
sessions are what it is sized from. Adding each call's own 95th percentile would come to about 424. The largest output of any call was
44,344 tokens against a cap of 128,000, and the largest prompt 9,060.

Predictions are drawn from samples of 54 turns per level, so they are noisy. Held out, 7 of 72
turns (9.7%) went over the 95th percentile of the rest, against a 5% target, and 4 of the 18 at Max.
This costs an occasional extra hold and never the ceiling, because no prediction is relied on for it.

## Spend

| Operation | Real cost | Cap |
|---|---|---|
| Output limits and input estimates (`contract`) | $0.16 | $0.50 |
| Disconnect, both runs | $0.28 | $1.10 |
| Council (`council`) | $0.73 | $1.50 |
| OpenRouter (`gateway`) | $0.00002 | $0.01 |
| Calibration pilot and full run | $1.15 | about $2.40 |
| **DeepSeek, all approved runs** | **$2.32** (balance $8.55 to $6.23) | $5 to $8 |
| OpenRouter, including the calibration's embeddings | under $0.001 | $5 to $8 |

Separately, one unapproved CI run on 2026-11-08 reached DeepSeek through the live-provider tests, at
most about 1.3 cents at peak rates (`recorded/live-provider-ci-42514923903.json`).

## What the guarantee rests on

Before any model or billed vendor call leaves, what the student has really cost, plus everything
else in flight, plus this call's upper bound, must fit what the plan's ceiling leaves for usage. It
is checked and written in one transaction under the student's lock. Real cost replaces a bound only
when it is reported, and a call that never reports keeps its bound. So the sum cannot pass the
ceiling at any moment, in any order of events. `tests/eulen/accounts/test_call_exposures.py` holds
this against a real ledger with random starts, finishes, failures and concurrency.

That reasoning needs each bound to really be an upper bound, and each row above is what tests it.

## Closure measurements, 2026-11-10

Run under the founder's brief of that day, within the same limits. Reproduce the first four rows with
`python -m tools.hold_validation --out eval/reservations/hold_validation.json`, which calls nothing.

| Fact | Result | Target | Evidence |
|---|---|---|---|
| Chat turns over their hold, each scenario held out | 12 of 432 (2.78%, 95% interval 1.6% to 4.8%), 2.78% at every level | 5% | `hold_validation.json`, `../economics/holds_deepseek/` |
| Council sessions over their hold, each session held out | 4 of 72, one per level by construction (expected 4% at High, 5.9% elsewhere) | Defensible | `hold_validation.json`, `probe/42548144907`, `42795630635`, `42816853084` |
| Earlier Deep Research predictions, on 22 fresh runs | 0 of 48 steps over | 5% | `hold_validation.json`, `../stop/validation/evidence/workload-42811009575-1.jsonl` |
| Deep Research, each fresh run held out | 1 of 22 plans, 1 of 26 syntheses | 5% | as above |
| The ledger against the balance, with three `5xx` in the window | $2.8903 priced, $2.89 charged | One cent | `../economics/holds_deepseek/balances.jsonl`, the calls and journals of the runs named below |
| A `5xx` response's cost | At most about one cent across three. Not separable further | Invoice | as above |
| Reranker and page embedder | Results and limits in `activation/README.md` | Registered rules | `activation/` |
| Each gateway route honours a no-retention request | Yes, on all four | n/a | `probe/42825727336` |

**5xx, the one limit that remains.** Across the journals that record each attempt there are 3 `5xx` in 1,069 answered
DeepSeek calls. DeepSeek's documents give the usage it returns as the billing basis and say nothing about
failed calls. A run of the size above cannot separate a cent, and a `5xx` cannot be provoked, so only
the invoice can settle it. Comparing it with the ledger is `tools.reconcile_invoice`: the filed
inputs are flagged `estimated`.

Priced at DeepSeek's off-peak rates, the window from 10:15 to 11:37 UTC holds the first calibration
($1.6693), the Council run ($0.8657) and the completion run ($0.3553), which sum to $2.8903.

## Spend through 2026-11-10

| Provider | Real cost | Cap | Evidence |
|---|---|---|---|
| DeepSeek, all runs | **$7.01** (balance $8.55 to $1.54) | $5 to $8 | Balances above |
| OpenRouter, the account's whole usage | **$2.29** | $5 to $8 | The account's `/credits` total |
