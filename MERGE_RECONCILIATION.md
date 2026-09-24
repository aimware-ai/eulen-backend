# Merge reconciliation — `eval/cache-layout-quality-ab` into `main`

## Why this exists

`main` was assembled from four lines of work merged in one pass: `cost-ledger-vendor-spend`,
`fix-ingest-parser-dependencies`, `fix-arq-worker-context-and-queue-routing`, and the remote
`eval/cache-layout-quality-ab` branch. Two of those lines changed the same areas
independently — Exa key routing, the credit/cost model, the analytics cost row, the worker
context — and a merge that keeps both sides can leave duplicated or contradictory
implementations behind. This records the comparison, the decisions, and the technical
justification.

**Method.** Every overlapping area was read on both sides, together with the contracts,
callers, tests, migrations and data paths around it. Canonical behaviour was decided from the
architecture, the specifications and the tests — not from which side was newer.

## Decisions, area by area

### Exa key routing — coherent; one mechanism
Both lines added the same settings field; the merge left **one** (`eval_exa_api_key`,
`config/base.py`) consumed by all three harnesses through `load_settings(Environment.LOCAL)`.
No tool reads the environment directly, which `tests/config/test_configuration_surface.py`
(its scan covers `tools/` too) enforces. The only correction: the field's docstring claimed a
`SWAPPABLE_VENDOR_NAMES` exemption it does not need — `exa` is not one of the guarded names —
so the prose now says that instead.

### Cost / credit model — one runtime derivation, plus a separate simulator
`eulen/accounts/{ledger,credits,entitlements}.py` derive the peg, the dial weights and the
capacities from `config/base.py`, and there is a **single** `token_rates_from` /
`vendor_rates_from` (`tools/spend.py`'s are thin aliases). The merge kept the newer
`token_rates_from` over the eval side's inline `TokenRates(...)` at one call site, which is
why an unused import appeared there and was removed.

Corrections made:
- `tests/eulen/accounts/test_ledger.py`'s rate fixture hardcoded the superseded `$0.08/M`,
  and its "pegged to `$0.00019`" test contradicted the file's own correct peg tests
  (`test_the_baseline_is_the_measured_low_reasoning_message`,
  `test_the_cost_of_a_credit_is_the_baseline_times_the_margin`). The fixture now reads the
  configuration, and the contradictory test is gone.
- Stale figures in `metering.py` (`w_aux` 1.2, a web search at 31.58, `$0.00019`) and in
  `tools/thinking_report.py` (2.5 + 1.2) were replaced with drift-proof prose.

`economics/` remains a **separate offline simulator** that re-states the rates so it can run
standalone. That is pre-existing, not a merge artifact; its window derivation disagrees with
the runtime by ~1.95× — see *Open items*.

### Analytics / Tinybird cost row — coherent; the dimensions are instrumentation
The merge combined cost-ledger's `measure` union (§32.72's flat row) with eval's
`thread_depth` / `language` / `passage_count` dimensions, and the result is sound: `CostEvent`
carries both, `as_row()` writes one flat row, every construction site passes only real
fields, and every key the SQL reads is written. `passage_count` is written and row-tested
(`tests/eulen/analytics/test_tinybird.py`) but not yet queried: it is deliberate grounding
instrumentation for §8.2's region-B work, not dead code, and was kept. `depth_bands` sums a
turn's whole cost by design, and vendor rows cannot reach it because they carry no
`thread_depth`.

### Knowledge chunk lifecycle — one retire routine; one gap closed
`knowledge/lifecycle.py` (`supersede` / `purge` / `sweep`) is the single chunk-retirement
path, and every caller uses it. **A real defect sat at the merge seam:** `purge` deleted the
chunks and their chunk embeddings but not `corpus_page_embeddings`, while
`batch._supersede_document` did. `corpus_page_embeddings` references `corpus_documents` with
no `ondelete`, so deleting a BOOK Library item (`workspace/library.py` → `delete_item`) would
fail on the foreign key. `purge` now deletes the document's page vectors too, with a
regression test (`tests/eulen/knowledge/test_lifecycle.py`).

### Worker / queue wiring — a key was missing from the enumeration
`fix-arq` introduced `APPLICATION_CONTEXT_KEYS` (the collision guard) while `eval` added
`CONTEXT_CORPUS_RETENTION` and its `on_startup` write. The set omitted the new key, so it was
unguarded against an ARQ collision and `tests/eulen/test_worker.py`'s exhaustive assertion
could not hold. The key was added, and a **database-free** AST test
(`test_every_key_on_startup_writes_is_in_the_declared_set`) now catches the omission on any
machine, not only one running Postgres and Redis.

### Migrations — single head
`alembic heads` → `0015`. `0014` and `0015` chain onto `0013` sequentially; no collision.

### Evaluation tooling — complementary, not duplicated
Production pricing exists once (`tools/spend.py` aliases `eulen.accounts.ledger`). The
eval-side harnesses (`tools/thinking_*`, `layout_ab`, `economics_calibration`, …) are
standalone experiment drivers with their own small statistics helpers; that duplication is
pre-existing and deliberate — each script runs alone and they are frozen experiment records —
so it was left alone.

## Resolved under the production-economics precedence rule (2026-09-24)

A follow-up directive made this branch's decided and measured economics authoritative over
conflicting local documentation, assumptions, simulations and legacy values. The two items
above were therefore closed rather than left open:

1. **`economics/` capacities vs the runtime.** The simulator's ASSUMED ceilings
   ($1.00 / $2.50 / $6.00) were the conflicting artifact, and the founders had already
   declined to halve the windows. So the capacities stand (Idle 166/541, Mach 416/1,353,
   Escape 999/3,248 — `config/base.py`) and the simulator's ceilings were re-derived from
   them, and the web-search share with them (`economics/eulen_economics/providers.py`).
   `tests/economics/test_canonical_capacities_match.py` now asserts the two packages agree —
   within 0.3%, the residual being that production stores whole credits and the simulator
   works in exact ones — where they were 1.95× apart. The generated
   `economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md` was regenerated.
2. **Deep Research Mach run cap.** Under the canonical figures the original premise no longer
   holds: one Deep Research call (663 credits) fits Mach's 1,353-credit pool about twice. The
   run count is now stated as what holds Mach to its decided "limited" access, with the number
   itself still §33.2 item 2's — `config/base.py` says this definitively instead of leaving it
   open.

The live documents still carrying superseded magnitudes were corrected in the same pass:
`EULEN_BACKEND_ARCHITECTURE.md`, `EULEN_UNIT_ECONOMICS.md`'s status header, `config/base.py`,
`eulen/accounts/metering.py`, `eulen/knowledge/external/websearch.py`,
`eulen/knowledge/ingestion/transcribe.py`, `eulen/analytics/tinybird.py` and
`eulen/billing/factories.py`. Was/Now tables, migration docstrings, `eval/` evidence artifacts
and the pre-re-peg research documents were left as the historical record they are.

## Verification

- `ruff format --check` and `ruff check`: clean.
- `mypy --strict`: clean across 496 files.
- Full suite: **3135 passed, 4 skipped, 0 failures**. 915 DB-backed tests error only at
  Postgres connection setup — a pre-existing local Windows defect (`could not reserve shared
  memory region`, error 487), unrelated to these changes.
