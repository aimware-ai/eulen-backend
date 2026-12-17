"""§10.13's retrieval evaluation harness — two tiers, two cadences, two authorities
(§10.13, §32.45).

**No retrieval-quality harness existed in any prior Eulen document, and every tuning
decision in §10.4 and §10.5 is unfalsifiable without one.** Chunk size, the silo boost
weights, the two arms' weights, whether the reranker earns its place, and the outcome of
§10.3.4's parser bake-off are all numbers somebody picked. The harness is what turns each
of them into a measurement. It ships; shipping without it and tuning by feel is not an
available option.

**The design problem is cost, and the split is on determinism rather than on scope.**
Running `ragas` with LLM-judge metrics over a large set on every pull request is slow and a
recurring inference bill on the busiest path a team touches — which is how an evaluation
harness gets disabled six weeks after it ships. So:

| Tier | Measures | Cost | Cadence | Blocks |
|---|---|---|---|---|
| 1 | Retrieval as retrieval, against labelled chunks | None | Every merge | Merges |
| 2 | Whether the answer is faithful to what it found | LLM judge | Nightly, per RC | Releases |

**Every metric is reported per language, and that is not a refinement** (§22.1, §10.5). An
aggregate number over a half-English, half-Arabic set hides an Arabic regression behind an
English improvement, and a pipeline validated only in English is not validated for a
product where both languages are equal.

**What "zero inference" costs Tier 1, stated rather than glossed.** §10.5's pipeline has
two candidate arms and the vector one needs an embedding model — which is a provider call,
is billable, and is not deterministic against a hosted endpoint. Tier 1 therefore gates on
the **lexical arm, the silo boost and the quality adjustment**, which is the part that runs
identically on every machine and in every CI job. The embedding-dependent measurement is
real and is not skipped; it runs on Tier 2's schedule, where inference is already budgeted
and `purpose`-tagged into the cost ledger (§18.9 Group D). Gating merges on a number that
costs money and can move without a code change would be gating on the wrong thing.

**Tier 2's own spend is `purpose`-tagged and appears in the cost ledger** (§25.2, §18.9
Group D), so evaluation cost is visible rather than buried in a CI bill.

**The Arabic judge is validated before any Arabic Tier-2 number is treated as evidence**
(§32.45's standing obligation). Judging Arabic answers with an English-tuned judge model is
not obviously sound; `tier2` refuses to report an Arabic score until an agreement rate
against a human-scored sample has been recorded, because an unvalidated Arabic judge
produces numbers that look like evidence and are not — and refuses again when the judge or
embedding model being run is not the one that rate was measured on.

**The evidence arm** (`evidence`, `claims`, `statistics`, 2026-12-12) checks the answers rather
than the retrieval: Tier 1 re-verifies every recorded citation with §10.12's own check and locates
the gold evidence among the passages, two judgments ask whether each citation's sentence claims
what its passage says and whether every claim of an answer is supported by its own citation, and
every number carries its standard error so a change is read against its noise rather than by
eye.

**The memory arm** (`memory`, B6) holds §11's memory layer to the same discipline: an authored
bilingual gold set, a Tier-1 gate over the product's own retrieval and comparison set that reads
recorded vectors rather than calling a provider, and floors and a decision record
(`eval/launch/memory_parameters.json`) that the gate must reproduce.
"""
