# Prompt-layout A/B — preregistration

**Written 2026-09-23, before any answer in this experiment was generated or scored.** The
margin, the test, the metrics, the panel and the failure conditions below are fixed here so
that the verdict cannot be chosen after seeing the numbers.

---

## 1. The question

Commit `49d9e21` moved the retrieved-passage block from in front of the conversation
history to immediately before the question. Measured effect on cost: cached input 5.9% →
44.9%, uncached input per turn from *growing +949 tokens/turn* to *flat at 4,040 ± 68*, so a
conversation costs O(n) instead of O(n²) in turns (`eval/economics/cache_layout.json`).

**Does that cost any answer quality?** The change is content-neutral — same passages, same
framing, same order *within* region B — but it is still a prompt change, and §8.2's own
reasoning about position is a claim about how a model reads a prompt.

## 2. Hypothesis and the test

**H₀ (what would block the change): `current` is materially worse than `legacy`.**

This is a **non-inferiority** test, not a test for a difference. The decision the evidence
serves is "may the cache saving ship", and a two-sided null result is consistent with a real
regression that the sample was too small to detect — which is the wrong thing to act on.

- **Statistic:** mean paired difference, `current − legacy`, on the 0–4 weighted composite.
- **Pairing:** by `(scenario, turn, language)`. Every unit runs under both layouts.
- **Interval:** percentile bootstrap, **resampling scenarios** (not turns), 10,000 resamples,
  seed fixed in `tools/thinking_report.py`.
- **Margin:** **−0.15** on the composite — the same materiality threshold `eval/thinking/`
  preregistered, about 3.75% of the scale.
- **Pass condition:** the **lower bound of the 95% CI on the mean difference is above
  −0.15**.
- **Reported alongside:** Wilcoxon signed-rank p, matched dominance, Cliff's delta.

**Failing the pass condition does not by itself revert the change.** It triggers
investigation of the cause and a fix, then a re-run of this same test — the directive's
instruction, and the reason the margin is fixed before the data exists.

## 3. Scope and sample

`eval/thinking/corpus.json`, unchanged and complete:

| | |
|---|---|
| Scenarios | 18 university-level, 6 families |
| Languages | English and Arabic, same scenarios both |
| Turns | **3 dependent turns each** |
| Grounding | 4 scenarios expect grounding; 14 do not — both kept |
| Arms | `legacy`, `current` |
| Units | 18 × 2 languages × 2 arms = 72 threads |
| **Turns generated** | **216** (108 per arm) |
| Dial | the production default, `MEDIUM` → wire `high` (§9.5) |

**Depth is the reason this corpus and not a single-turn benchmark.** At turn 1 the two
layouts are byte-identical — there is no history for the passages to sit in front of — so a
single-turn evaluation could not detect this change at all. Turns 2 and 3 are where the
layouts differ, and the corpus's turns are *dependent*, so the history is real.

**Randomised, interleaved.** All 72 (scenario, language, arm) units are shuffled under one
seed and run through a shared worker pool, so provider drift cannot be mistaken for a layout
effect and neither arm systematically warms the other's cache.

**The legacy arm is reconstructed, not checked out.** `LayoutRunner` calls the real
`assemble()` and re-orders only the emitted message list. The retrieval, trimming, budget
and context-hash **code** is therefore identical across arms and position is the only thing
this harness varies. Checking out the old commit would have varied the whole tree.

That is a statement about the code, not about the outcomes: routing is itself a model call,
so what a turn actually retrieves varies run to run in both arms alike — see Amendment 1.

## 4. The panel

Reused unchanged from `eval/thinking/`, including its rubric, its blinding and its parser:

| Judge | Model | Why |
|---|---|---|
| **A** | `deepseek-ai/DeepSeek-V4-Flash-0731` | the tested model itself |
| **B** | `Qwen/Qwen3-235B-A22B-Instruct-2507` | an independent family |

Both judges score every turn. Candidates are presented without arm labels. The composite is
the preregistered seven-dimension weighted mean:

`correctness` 0.25, `reasoning` 0.20, `completeness` 0.15, `instruction_adherence` 0.10,
`evidence_grounding` 0.10, `usefulness` 0.10, `language_quality` 0.10.

`evidence_grounding` may be null where a turn supplied no evidence and asked for no
citation; a null dimension is renormalised out of that item's composite rather than scored
zero.

**Inter-judge reliability is reported, not gated.** `eval/thinking/` found Krippendorff's α
below its 0.40 floor on English and reported that honestly. A paired within-item design is
far less exposed to a judge's absolute calibration than a ranking is — a constant per-judge
offset cancels in the difference — so α is reported for context and is **not** a pass
condition here. That difference in treatment is stated now, before the number is known.

## 5. Metrics, and which ones can actually fail

### 5.1 Judged (the composite and its parts)

All seven dimensions are reported with their own paired difference and CI, not only the
composite, so a dimension moving under a flat composite is visible.

### 5.2 Objective — from the database, not from an opinion

These are the metrics that would move *first* if position had broken grounding, and they are
facts rather than judgments:

| Metric | Source | What a regression looks like |
|---|---|---|
| Citation verification rate | `message_citations.verified` (§10.12) | the model cites, the verifier rejects |
| Turns carrying any citation | same | the model stops citing at all |
| **Retrieval utilisation** | cited chunk ids ∩ rendered chunk ids | passages rendered but not used |
| Grounded rate | `passage_count > 0` | must be **identical** across arms |
| Hallucinations | judge-reported count | fabrication rises |
| Key coverage, traps avoided | judge, against the corpus `key`/`traps` | substance lost |

**Grounded rate and rendered-passage counts are a harness check, not a finding.** Retrieval
runs before assembly and is untouched by this change, so any per-arm difference in what was
*retrieved* means the harness is not comparing like with like.

> **Amendment 1, 2026-09-23 — written after generation, before any judgment was read.**
> That check rested on a premise about the system that is false, and the data showed it
> immediately: grounding matched across arms on only 30 of 36 **first** turns, where the two
> prompts are byte-identical by construction (there is no history for the passages to sit in
> front of — asserted in
> `test_a_first_turn_is_byte_identical_under_either_emission_order`).
>
> **The cause is that retrieval is not deterministic.** §10.2's routing decision is itself a
> model call, so whether a turn grounds, and on how many passages, varies between two
> runs of the same input. It is the same code in both arms and it runs *before* the only
> thing this experiment changes.
>
> **What this does and does not cost the design.** It is not bias — the router cannot know
> which layout will be used, so its noise is symmetric across arms — but it is variance, and
> it means the arms are not a deterministic diff. Turns 2 and 3 diverge further, because
> each follows its *own* arm's earlier answers. So what is being compared is two
> *conversations* that began identically, which is the real product experience rather than a
> controlled prompt diff.
>
> **Check 5 is therefore withdrawn as a pass/fail gate and retained as a reported
> diagnostic.** The pairing, the bootstrap over scenarios and the non-inferiority margin are
> unchanged; nothing about the test moves. Recording this here rather than quietly dropping
> the check, because a preregistration that silently loses an assertion once the data
> disagrees with it is worth less than none.

### 5.3 Breakdowns reported in full

Overall, **English**, **Arabic**, **grounded turns**, **ungrounded turns** — each with its
own paired difference and CI. Aggregate-only reporting is explicitly not sufficient.

### 5.4 Individual regressions

The ten worst individual `(scenario, turn, language)` deltas are listed and read, because a
mean that passes can still hide a few turns that broke.

## 6. What would count as a regression worth fixing

Any of:

1. The non-inferiority test fails (CI lower bound ≤ −0.15).
2. Citation verification rate falls materially on grounded turns.
3. Retrieval utilisation falls materially on grounded turns.
4. A single dimension — particularly `evidence_grounding` or `instruction_adherence` —
   shows a clear negative difference with a CI excluding zero, even under a flat composite.
5. ~~Grounded rate or rendered-passage counts differ across arms (a harness fault, fixed
   before any result is read).~~ **Withdrawn — see Amendment 1.** Retrieval is stochastic
   because routing is a model call, so a per-arm difference here is noise rather than a
   fault. Still reported, no longer a gate.

## 7. Known limitations, stated in advance

- **One model.** The result is about `DeepSeek-V4-Flash-0731`. Position effects are
  model-specific; a future model change re-opens this question.
- **Three turns.** The cache benefit grows with depth and so, plausibly, would any position
  effect. This measures the shallow end, which is where published traffic actually sits
  (`eval/economics/DEPTH_EVIDENCE.md`: median 2, P75 ≤ 4) but not where the effect would be
  largest.
- **n = 108 pairs.** Adequate for the 0.15 margin at the observed dispersion; not adequate
  to resolve differences an order of magnitude smaller.
- **Judges are models.** Two of them, one being the tested model itself. Self-preference is
  symmetric across arms here — the same model produced both — so it cannot favour one.
- **Ungrounded turns dilute the grounding metrics.** 14 of 18 scenarios expect no grounding,
  so §5.2's citation metrics are reported separately over grounded turns.
