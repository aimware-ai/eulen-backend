# Reservation measurements: protocol

Written before any paid run, and committed before any is dispatched. The rules below were fixed
first, so a result cannot choose its own interpretation. Tool: `tools/reservation_probe.py`, whose
arithmetic, spending cap, evidence and decision rules are proved against a simulated provider in
`tests/tools/test_reservation_probe.py`. Dispatched only through CI's `reservation_probe` input.

## Why measure at all

The ceiling's guarantee is arithmetic, and it rests on a few facts about the provider:

| | Fact | Why recorded evidence cannot settle it |
|---|---|---|
| F1 | `max_tokens` bounds the whole output, reasoning included | Recorded on the previous route, where it was exceeded once (17,007 against 16,000) |
| F2 | The provider's input count stays within 1.25× Eulen's estimate | Recorded on an earlier model checkpoint |
| F3 | Cached input appears where the ledger reads it | The field is provider-specific, and DeepSeek direct has never been called |
| F4 | A stream the client closes is billed only for what was generated before it closed | Never measured anywhere. The code assumes it |
| F5 | What Council's calls write | No Council call has ever been recorded |
| F6 | What OpenRouter charges against the catalog | Never compared on a live call |

## Spending control

Every request is held at its worst case before it leaves: its prompt at the input tolerance,
uncached, at the catalogued **peak** rate, plus its full `max_tokens` at the output tolerance. The
hold is replaced by the provider's reported cost when the answer arrives. A request the remaining
cap cannot hold is **not sent**, and the run stops. Off-peak (all weekend, and outside 01:00–04:00
and 06:00–10:00 UTC on weekdays) the invoice is half the catalogued rate.

## Cases and limits

| Case | Requests | Expected at peak | Approved cap asked for |
|---|---|---|---|
| `contract` (F1–F3) | 16 output-cap calls, 12 input-size calls (1k to 262,144 tokens, EN/AR/mixed), 3 cache calls | about $0.33 | $0.50 |
| `disconnect` (F4) | 5 control, 15 closed early, 5 abandoned, each `max_tokens` 30,000 | $0.36 to $0.90 | $1.10 |
| `council` (F5) | 6 sessions, 9 calls each, default level | about $0.50 | $1.50 |
| `gateway` (F6) | 3 small embeddings on OpenRouter | under $0.001 | $0.01 |

The disconnect case needs nothing else spending on the account during the run, because it reads
the account balance, and it must not straddle a peak boundary, because its control calibrates one
rate. Before each balance it waits 12 minutes: a provider that keeps generating would still be
billing, and an early read would falsely show it had stopped.

**Amendment after run 42537274896, written before its repeat.** That run waited only 90 seconds
after the control arm and 8 minutes after the others. The control's charge had not landed when it
was read, so the control rate came out 0, and under the rule above the run settled nothing, which
is what it reported. The wait is now 12 minutes after every arm, longer than the 9.5 minutes that
run showed billing can take. Nothing else about the method changed.

The Council cap is larger than its expected cost because four calls in flight are each held at
their 96,000-token worst case, and the hold is what stops a run, not the expected spend.

## Decision rules

- **F1.** Passes if every reported output is at most `ceil(max_tokens × 1.07)`. If any exceeds it,
  `OUTPUT_TOLERANCE` is raised to the measured maximum, rounded up to the next 0.01.
- **F2.** Passes if every provider count is at most 1.25× the estimate. If any exceeds it,
  `INPUT_TOLERANCE` is raised to the measured maximum, rounded up to the next 0.05.
- **F3.** Passes if a repeated prompt reports `prompt_tokens_details.cached_tokens > 0`. If the
  field is absent, cached input is billed by the ledger at the uncached rate: safe for the
  ceiling, and overcharging students, so it is a defect to fix.
- **F4.** Read from balance deltas (`disconnect_verdict`). The control arm's known usage calibrates
  the instrument: charged ÷ expected must land near 1.0 (peak) or 0.5 (off-peak), within the
  margins in the code, or the case is **inconclusive** and settles nothing. Then the closed-early
  arm's charge as a share of a fully billed one is read: **≤ 20%** means billing stops at
  disconnect, **≥ 80%** means it is billed in full, anything between is inconclusive. A full bill
  under $0.10 is also inconclusive, because the balance reads to the cent.
  - *Stops at disconnect:* Eulen's existing accounting of a Stop is correct.
  - *Billed in full:* a stopped stream must be counted at its bound against the ceiling.
  - The abandoned non-streamed arm is read the same way. Eulen already files that case at its bound.
- **F5.** The output and input tokens of each stage become the Council entries of the served
  model's call-shape record, replacing the chat proxy they fall back to today.
- **F6.** Passes if the reported cost × 1.055 is within 2% of the catalogued cost.

## What these do not establish

Eight or twelve requests per cell test a contract. They do not estimate a tail. The distribution
of whole-turn cost on the served model comes from the separate hold calibration
(`tools.economics_calibration`), disclosed and approved on its own.

## Hold calibration on the served model

Written before either run below. Approved by the founder on 2026-11-09 at about $2.40.

**What it measures.** Whole turns through the product's own path, on `deepseek-flash`, at every
reasoning level the product offers, with the code as it now stands.

**Selection.** Nine of the eighteen corpus scenarios, drawn in proportion to the two splits with
`random.Random(20261108)`: `bio-crispr-offtarget edu-assessment-validity epi-covid-periodicity
ling-arabic-morphology lit-comparative-elegy math-linalg-normal math-uniform-convergence
med-nafld-mafld method-rct-design`. Nine scenarios, two languages, four levels and three turns give
216 turns.

**Pilot first.** One scenario (`ling-arabic-morphology`), one language (`en`), four levels: 12 turns,
about $0.13 at catalogued rates. Nothing else exercises the harness end to end on the current code,
so a defect here would otherwise be found by paying for all 216 turns. Its cost counts against the
approval. Its measured cost per turn sets the full run's spend stop, and if the full run would not
fit the approval, the scenario count is reduced before it is dispatched.

**When.** The full run is dispatched into an off-peak window and may not outlast it, so its real
cost is half its catalogued cost.

**Spend stop.** `SPEND_CEILINGS_USD` is passed explicitly and the job refuses to run without it. The
fuse counts catalogued dollars after each call and is checked before each call, so it can be
overrun by what is in flight when it trips: at most ten calls, each bounded by a 128,000-token
output cap and by a prompt this corpus keeps under 30,000 tokens, which is at most $0.82 at
off-peak rates. The full run's stop is set so that the pilot, half the stop and that overrun total
no more than $2.40. Web search receives no key, so it spends nothing.

**Passes when** `measure` reports no failed unit and no refused cost row, `derive` succeeds, and the
account's balance change agrees with the ledger's total at the off-peak rate to within 5% or one
cent, whichever is larger. A disagreement is a finding about the ledger and is reported as such,
and the record is not adopted until it is explained.

**Evidence.** `eval/economics/holds_deepseek/`, on a `calibration-evidence/<run>` branch, written
whether or not the run passes.
