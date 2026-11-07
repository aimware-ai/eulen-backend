# Eulen Economics — Unit-Economics & Usage-Model Simulator

A production-minded Python package for simulating Eulen's inference costs,
token-bucket sizing, subscription-tier margins, and feature-gating economics
-- not a collection of throwaway scripts. Every module composes with every
other module through one shared, swappable configuration object
(`EulenEconomicConfig`), so changing a provider, a price, a bucket split, or
a tier's feature entitlements is a matter of constructing a modified config,
never an architectural change.

## Why this exists

`EULEN_UNIT_ECONOMICS.md` (repository root) built the calculation methodology
by hand. This package makes that methodology executable, testable, and
extensible to the full space of scenarios the founder asked to be able to
test -- provider pricing changes, usage distributions, tier-eligibility
questions ("should Deep Research be Mach-eligible or Escape-only?"),
concurrency spikes, and margin sensitivity -- so decisions are made
against measured simulation output, not arbitrary numbers.

## Provider switching is first-class, not bolted on

`config.py` defines the schema; `providers.py` defines the concrete,
research-cited default values for **DeepSeek** (the active provider since
the founder's decision of 2026-11-07) and **RunPod** (configured purely as a hypothetical
self-hosted capacity/cost comparison and as general infrastructure
flexibility, not an active plan). Switching which one is active is one
line:

```python
from eulen_economics.providers import default_config
from eulen_economics.config import ProviderName

config = default_config()                          # DeepSeek active
runpod_config = config.with_provider(ProviderName.RUNPOD)  # RunPod active
```

Every downstream calculation (`actions.py`, `tiers.py`, `simulate.py`) reads
pricing through `config.active_pricing()` -- nothing anywhere else in the
package, or in a future backend built on top of it, needs to know which
provider is active or branch on it. Adding a third provider means adding one
more `ProviderPricing` instance in `providers.py`, nothing else.

## Real-time-configurable values, by design

Every economically meaningful parameter -- provider, model, pricing, action
costs, bucket-split fractions, tier entitlements, overage
markup -- lives in `EulenEconomicConfig`, a frozen (immutable) Pydantic
model. `EulenEconomicConfig.with_provider(...)` and
`.with_tier_update(...)` are the pattern for producing a modified config
without mutating a shared one. This is deliberately the same shape a
future admin-configurable, database-backed settings store would need: this
package's config loading is currently code-level (`providers.py`'s
`default_config()`), but nothing in the downstream modules assumes that --
swapping in a database-backed loader later, so administrators can change
values at runtime without a redeploy, is a change to *how a config object
gets constructed*, not to any of the modules that consume it.

## Package layout

```
economics/
  eulen_economics/
    config.py       Pydantic schema for every configurable parameter
    providers.py     Research-cited default values (DeepSeek, RunPod, tiers, actions)
    measured.py      Measured per-call token shapes, read from eval/economics/calls.jsonl
    actions.py        Cost computation per action type (a message at each reasoning level, web search, attachments, Deep Research, Council)
    buckets.py          The actual dual-window token-bucket enforcement algorithm,
                        across both pools: the general pool and the separate
                        web-search quota (EULEN_BACKEND_ARCHITECTURE.md Sec 18.2)
    tiers.py              Derives bucket capacities from tier budgets + active pricing
    usage_model.py          Usage distribution (log-normal, calibrated P95:P50), seasonal exam-period ramp, action mix
    aggregate.py               Peak-concurrency / capacity estimation (Erlang-flavored)
    growth.py                    Jordan TAM + adoption-scenario growth model, feeding aggregate.py
    institutional.py               Institutional volume-discount margin sweep
    simulate.py                      Monte Carlo population simulation over the real bucket-enforcement logic
    scenarios.py                      The named scenarios from the founder's request list
    report.py                          Markdown report rendering
  tests/                              pytest suite validating the model logic itself
  run.py                                CLI entry point -- runs everything, writes a report
```

## Running it

```bash
cd economics
pip install -e ".[dev]"
pytest tests/ -v                    # validate the model logic itself
python run.py                       # run the full scenario suite, write EULEN_ECONOMIC_SIMULATION_RESULTS.md
```

## What this package does NOT do

It does not fabricate the business inputs no simulator can supply on its
own -- real target margins, real message-size telemetry, real growth
projections, a chosen overage markup.
Every one of these is an explicit `ASSUMED` default in `providers.py`, cited
inline, and the generated report states plainly which figures are
Observed/cited versus assumed. Running this package does not "finalize"
Eulen's pricing on its own -- it makes the consequences of any candidate set
of inputs immediately measurable, which is what turns a business decision
from a guess into an evidence-based choice.
