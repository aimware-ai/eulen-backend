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
standalone. That is pre-existing, not a merge artifact; its window derivation disagreed with
the runtime by ~1.95× — closed the same day, see *Resolved under the production-economics
precedence rule*. *(Since 2026-09-27 it no longer re-states them: it reads
`eulen/accounts/pricing/catalog.toml` and simulates the decided windows, `DECIDED_CAPACITIES`.)*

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

> **Superseded on 2026-09-27 by the fixed-dollar credit.** The capacities named below
> (Idle 166/541, Mach 416/1,353, Escape 999/3,248 at $0.00088/credit) were re-decided that
> day to **Idle 123/400, Mach 203/660, Escape 627/2,040** against an exact worst case of half
> the tier's price (`EULEN_BACKEND_ARCHITECTURE.md` §18.1, §31 #57). The reconciliation
> reasoning below is preserved as the history of a different event — the 2026-09-24 alignment
> of the simulator with the runtime — not as the current capacities.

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

   **What moved was the sizing constant, not Aimware's budget.** `economics/` computes each
   window as `ceiling ÷ cost_per_credit`, so its ceiling is what one *fully-exhausting*
   student costs; the per-user budget is the average, it is still $1.00 / $2.50 / $6.00, and
   `eval/economics/REPORT.md` §13 derives and checks it against the business. Re-deriving the
   constant left mean cost per user identical to the cent and every tier margin unchanged —
   only the bucket sizes moved, and with them how often a student reaches overage (Escape
   51.4% → 3.2%), which is the statistic that was wrong before. Conflating the two readings
   is the error `EULEN_UNIT_ECONOMICS.md` §5.1.1 names and
   `tests/economics/test_cogs_budget_is_not_the_sizing_constant.py` now guards.
2. **Deep Research Mach run cap.** Under the canonical figures the original premise no longer
   holds: one Deep Research call (663 credits) fits Mach's 1,353-credit pool about twice. The
   run count is now stated as what holds Mach to its decided "limited" access, with the number
   itself still §33.2 item 2's — `config/base.py` says this definitively instead of leaving it
   open.

The live documents still carrying superseded magnitudes were corrected in the same pass:
`EULEN_BACKEND_ARCHITECTURE.md`, `EULEN_UNIT_ECONOMICS.md`'s status header, `config/base.py`,
`eulen/accounts/metering.py`, `eulen/knowledge/external/websearch.py`,
`eulen/knowledge/ingestion/transcribe.py`, `eulen/accounts/events/tinybird.py` and
`eulen/billing/factories.py`. Was/Now tables, migration docstrings, `eval/` evidence artifacts
and the pre-re-peg research documents were left as the historical record they are.

## Verification

- `ruff format --check` and `ruff check`: clean.
- `mypy --strict`: clean across 496 files.
- Full suite: **3135 passed, 4 skipped, 0 failures**. 915 DB-backed tests error only at
  Postgres connection setup — a pre-existing local Windows defect (`could not reserve shared
  memory region`, error 487), unrelated to these changes.

## Post-merge audit, 2026-09-24

The eval branch's own scope was re-checked against `main` after both reconciliation passes,
file by file. The A/B evidence and the production change it validates are byte-identical to
the branch tip (`eval/layout/`, both `layout-ab.jsonl` files, `tools/layout_ab.py`,
`tools/thinking_judge.py`, `eulen/inference/context.py`, `tests/eulen/inference/test_context.py`),
and `tools.layout_ab report` and its `--resume` manifest still reproduce `statistics.json`
and `run.json` byte-for-byte on `main`. The delete/modify conflict on
`tests/tools/test_aux_calibration.py` resolved to the deletion, correctly.

Three things the merge passes left inconsistent were corrected, none of them a reversal:

- **The ceiling's two meanings had collapsed into one** in §5.1's amendment, in
  `providers.py`, `tiers.py`, `config.py` and in item 1 above — which would have had a reader
  take Idle's $1.9526 sizing constant for Aimware's cost of acquiring a student. The
  distinction the branch established in `eval/economics/REPORT.md` §13.1 and
  `EULEN_UNIT_ECONOMICS.md` §5.1.1 is restored alongside the re-derivation, which stands.
- **`EULEN_BACKEND_ARCHITECTURE.md` §18 still read `[DERIVED — flagged, not resolved]`** for
  an item `main` had resolved in code.
- **The ceiling re-derivation was dated 2026-09-22** in four places — the date of the credit
  re-peg, a different event two days earlier.

`tests/economics/test_cogs_budget_is_not_the_sizing_constant.py` is the guard against the
first recurring.

**The database-backed tests were run for the first time since the merge**, against a real
local Postgres 17 and Redis: **4,055 passed, 4 skipped, 0 failures**, `ruff format`/`check`
clean and `mypy --strict` clean across 498 files. Both passes above recorded the 915–1,038
DB-backed tests as erroring at connection setup and verified the rest — so the `purge`
foreign-key fix, the worker context key, the chunk lifecycle, the depth instrumentation and
the reasoning accounting had been reasoned about but not executed. They pass.

## Consolidation of 2026-09-28 — four branches into `main`

Every local branch, remote branch, worktree and stash was inventoried against `c3d93da`. Four
branches held work `main` did not, all forked from `main`'s tip; the `eulen-llm-economics`
worktree held `feat/llm-economics` exactly as pushed, `eulen-baseline` was a clean detached
`c3d93da`, and there were no stashes and no local-only commits. They were merged with
`--no-ff`, smallest and oldest first, so the largest change was reconciled last against all
the others:

| Branch | Commits | Conflicts |
|---|---|---|
| `worktree-free-stack-equal-weights` | 10 | none |
| `worktree-free-stack-category-b` | 3 | none — its CI commit repeats the other's hunks by design |
| `feat/docx-diagram-embedding` | 4 | the implementation plan's §14 table |
| `feat/llm-economics` | 1 | seven files, below |

### Diagram export — rendered by Eulen's own browser, and not charged
`feat/llm-economics` was written against `main`'s old CDP renderer and metered it as the
per-minute hosted browser: a `document_export` hold, settled per session minute and charged
to the student. `feat/docx-diagram-embedding` had replaced that renderer with the self-hosted
diagram browser (§16.4.1.2), which bills nothing per use. **Founder decision (2026-09-28): an
export's diagram render is not charged.** The diagram branch's renderer stands; the export's
hold/settle path, `MermaidRenderer.minutes_bound`/`render_all`, the price gate in the worker,
`Action.DOCUMENT_EXPORT` and `tests/eulen/workspace/test_export_charging.py` were removed as
unused. Migration 0018 is unchanged: `document_export` stays on `credit_action`, because
Postgres has no `DROP VALUE`, and nothing writes it. Architecture §16.4.1, §18.11, the spend
fuse and the 0018 note, `accounts/fuse.py` and `analytics/vendors.py` now say this.
Hosted-browser metering for fetch rung 3 is untouched.

### Other conflicts
- `workspace/runtime.py`, `tests/eulen/workspace/conftest.py`: both sides had removed the API
  process's renderer; economics' `LibraryIndexer` and the diagram branch's
  `diagram_max_characters` rename are both kept.
- `EULEN_BACKEND_IMPLEMENTATION_PLAN.md` §14, twice: each side had closed rows the other still
  carried as Open. Every row takes its newest state; economics' two new rows (storage
  allowance, Firecrawl's price) are added.

### Found by the gate, and fixed
Run 36481755347 on the Namespace runners — the first full gate of the merged tree — passed
lint and types and failed one test of 5,163: `test_package_layout`, because
`feat/llm-economics` had added `eulen/pricing` as a twelfth top-level package, which it would
have failed on its own branch too. It cannot be cross-cutting (it imports `accounts` and
`analytics`), and §1 assigns §18 to `accounts`. **Founder decision (2026-09-29): it is
`eulen.accounts.pricing`.** The catalog lock runs as `python -m eulen.accounts.pricing`, a
package `__main__`, since `-m` on `catalog` would execute a second copy of a module
`eulen.accounts` already imports. The simulator's catalog path, built from segments, followed
in the next pass. `eval/launch/price_catalog_evidence.json` keeps the path it was written
against.

### Checked on the seams that merged without conflict
The CI runner (every job on `namespace-profile-eulen`, the diagram-browser step beside it);
`env.py`'s `MAPPED_MODELS` (the study-group and turn models and `LedgerLine` all present);
migrations `0016 → 0017 → 0018`, one head; PubMed only in `plans.PARKED`; `relevance_floor`
only on the corpus rungs; rung 4 carrying Firecrawl's own score; no document still assuming
PubMed in the English plan.

## Consolidation of 2026-10-13 — every remaining line of work into `main`

Every local branch, remote branch, worktree and stash was inventoried against `ffac324`
(`origin/main`; the local `main` was 111 commits behind it and fast-forwarded). No stash existed;
the three worktrees (`c4-eval-observability`, `capacity-hardening`, `deepinfra-capacity-loadtest`)
had no tracked or untracked change. `feat/b1-arabic-ocr-production-acceptance` and
`fix/c4-eval-observability` were ancestors of `origin/main` (0 commits ahead): already merged.
`eval/deepinfra-capacity-sim` was an ancestor of `fix/capacity-hardening`, and `ci/r2-artifacts` of
`fix/ingestion-closure`. That left two lines, merged with `--no-ff`, the conflict-free one first:

| Branch | Commits | Conflicts |
|---|---|---|
| `fix/capacity-hardening` (with `eval/deepinfra-capacity-sim`) | 26 | none |
| `fix/ingestion-closure` (with `ci/r2-artifacts`) | 9 | six files, below |

### Where the two lines met
- **`eulen/chat/conductor.py`** — hardening put the turn under its hold's deadline
  (`_run_within`); ingestion added the wait for a message's still-ingesting files. The wait runs
  *inside* the deadline, so a turn waiting on a file cannot outlive its hold. `wait_until_read` is
  bounded by its own monotonic deadline and raises no `TimeoutError`, so it cannot be mistaken for
  the hold running out.
- **`eulen/worker.py`** — hardening gave `retrying` a `timeout` and a renewed claim; ingestion gave
  uploads a one-hour limit in `JOB_TIMEOUTS`. `worker_functions` now resolves a job's limit as the
  hold ceiling for work that waits for admission, otherwise its `JOB_TIMEOUTS` entry. The two sets
  are disjoint, and `retrying` accepts `timedelta | float`.
- **`eulen/chat/streaming.py`, `eulen/chat/turn.py`** — both sides' additions are kept
  (`merged` and `attachments_pending`; the union of the `collections.abc` imports).
- **`tests/eulen/test_worker.py`** — ingestion removed the `BATCH` queue (book-library ingestion is
  the `ingest` process); hardening added `LONG_RUNNING_AGENT` and a test that named
  `JobQueue.BATCH`. The assertions now describe the merged registry, and the pool-discipline test
  no longer names a queue that does not exist.
- **`OPERATIONS.md`** — the `worker-long-running` sizing row states both the two-pool sizing and
  the one-hour ingestion ceiling; a note that R2 artifacts were "not yet merged" is corrected.

### Generated evidence
`fix/capacity-hardening`'s workflow commits each scenario's evidence to
`capacity-evidence/<run>/<scenario>`, and the report to `capacity-report/<run>`; `REPORT.md` cited
those branches, and nothing else held the 822 files (127.6 MB, mostly gzipped run logs).
**Founder decision (2026-10-13): the evidence is imported into `main`.** The 38 scenario-run
commits and the report commit were merged in one octopus merge, which keeps every original commit
and its author, under `eval/launch/capacity_sim/{runs,report}/`. Their paths are disjoint, so
nothing was rewritten. Preservation was proved at the blob level before any branch was deleted:
for each of the 40 evidence refs, every file its commit adds or changes is byte-identical at the
same path on `main` (826 of 826, including the four calibration files, which `fix/ingestion-closure`
already carried as `191ee25`). `REPORT.md` and `capacity-sim.yml`'s `reanalyse` now read the
imported paths; the workflow still publishes a *new* run's evidence to a branch, as `ci.yml`'s
calibration does.

`capacity-sim.yml` triggered only on a push to `eval/deepinfra-capacity-sim` or
`fix/capacity-hardening` and had no `workflow_dispatch`, so with those branches merged it could
never have run again. It is now dispatched (`gh workflow run capacity-sim.yml --ref <branch>`),
and still reads `tools/capacity_sim/ci.json` at the dispatched ref. Its best-effort
`upload-artifact` step stays on GitHub's store (`continue-on-error`, so it cannot fail a run);
the durable record is the evidence commit.

### Checked on the seams that merged without conflict
Migrations `0022 → 0023`, one head and no fork; `uv lock --check` against the merged
`pyproject.toml` (only ingestion changed `uv.lock`); `ruff check` and `ruff format --check` at the
lockfile's ruff 0.16.4 over the whole tree; `Procfile` and the README already say there is no
batch queue.
