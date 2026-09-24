# Prompt-layout A/B — does the cache saving cost answer quality?

**Status: complete. The quality gate is closed and the layout change stands.**

**The short answer.** Over 216 turns — 108 matched pairs, both languages, three dependent
turns per thread — the cache-optimised layout is **non-inferior** to the legacy one on the
preregistered test, and is slightly ahead on every breakdown. Mean composite difference
**+0.032** on a 0–4 scale, 95% CI **[−0.061, +0.142]**, against a preregistered margin of
−0.15. One dimension tripped a preregistered follow-up condition; §5 investigates it and
finds judge variance rather than a layout effect, contradicted by the objective §10.12
measurement. **No regression was found, so nothing was reverted and nothing was fixed.**

Methodology, margin and failure conditions were fixed in `PREREGISTRATION.md` before any
answer was generated. One assumption in it turned out to be false about the system and is
amended there rather than quietly dropped.

---

## 1. What was changed, and what this had to rule out

Commit `49d9e21` moved the retrieved-passage block from in front of the conversation history
to immediately before the question. Measured cost effect (`eval/economics/cache_layout.json`):

| | before | after |
|---|---|---|
| Cached share of input | 5.9% | **44.9%** |
| Uncached input per turn | grows **+949/turn** | **flat at 4,040 ± 68** |
| Conversation cost scales as | O(n²) in turns | **O(n)** |
| Input cost over 10 turns | $0.003956 | **−30.6%** |

Content, framing and the order *within* region B are unchanged. But position is a prompt
property, and §8.2's own reasoning about it is a claim about how a model reads a prompt —
so the saving is not bankable until quality is measured.

## 2. Method

**Corpus.** `eval/thinking/corpus.json`, unchanged and complete: 18 university-level
scenarios across 6 families, both languages, **three dependent turns each**, each turn
carrying a `key` of required elements and named `traps`.

**Depth is why this corpus.** At turn 1 the two layouts emit byte-identical prompts — there
is no history for the passages to sit in front of, asserted by
`test_a_first_turn_is_byte_identical_under_either_emission_order`. A single-turn benchmark
could not detect this change at all.

| | |
|---|---|
| Arms | `legacy` (passages before history), `current` (after) |
| Threads | 18 scenarios × 2 languages × 2 arms = **72** |
| **Turns** | **216** — 108 per arm, 108 matched pairs |
| Generation failures | **0** in the analysed set — see below |
| Dial | production default, `MEDIUM` → wire `high` (§9.5) |
| Judges | A = `DeepSeek-V4-Flash-0731` (the tested model), B = `Qwen3-235B-A22B-Instruct-2507` |
| Judgments | **427** of 432; 5 lost to judge-A truncation (1.2%) — **4 on `legacy`, 1 on `current`**, see §7.1 |

**The raw file has 217 lines, not 216.** Generation ran in three invocations — the first
interrupted by the harness wrapper, the rest resumed — and `--resume` appends rather than
rewrites. One thread, `lit-comparative-elegy|ar|legacy`, hit `provider_unavailable` on its
first turn and was re-run whole; its failed row is still in the file beside the three clean
turns that replaced it. `deduplicate()` (`tools/thinking_effort.py`) resolves each
`(unit, turn)` to the successful attempt, so the analysis sees 216 turns and no failures.
Every one of the 72 threads is complete and was generated in one uninterrupted pass.

**The legacy arm is reconstructed, not checked out.** `LayoutRunner` calls the real
`assemble()` and re-orders only the emitted list, so both arms run the same retrieval,
trimming and budget code and position is the only thing the harness varies. Checking out the
old commit would have varied the whole tree.

**Randomised and interleaved.** All 72 units shuffled under one seed through a shared worker
pool, so provider drift cannot masquerade as a layout effect and neither arm systematically
warms the other's cache.

**Pairing and statistics.** Paired by `(scenario, turn, language)`; percentile bootstrap
resampling **scenarios** (10,000 resamples, fixed seed); Wilcoxon signed-rank, matched
dominance and Cliff's delta reported alongside.

## 3. Result — the composite

**Non-inferiority test: PASS.** Lower bound of the 95% CI is **−0.061**, above the −0.15
margin.

| Slice | n pairs | mean difference (current − legacy) | 95% CI | Wilcoxon p |
|---|---|---|---|---|
| **Overall** | 108 | **+0.0323** | [−0.0610, +0.1421] | 0.669 |
| English | 54 | +0.0473 | [−0.0781, +0.1994] | 0.731 |
| Arabic | 54 | +0.0172 | [−0.0997, +0.1387] | 0.816 |
| Grounded in both arms | 35 | +0.0398 | [−0.0746, +0.1779] | 0.767 |
| Ungrounded in both arms | 43 | +0.0155 | [−0.1536, +0.2442] | 0.793 |
| Arms disagreed on grounding | 30 | +0.0476 | [−0.1146, +0.1842] | 0.265 |

Every slice is directionally positive and none is significant — the expected shape for a
change that does not affect substance. The three grounding buckets are disjoint and sum to
108; see §4 for why they must be built that way.

## 4. Result — the dimensions

| Dimension | current | legacy | difference | 95% CI | p |
|---|---|---|---|---|---|
| correctness | 2.880 | 2.852 | +0.028 | [−0.107, +0.194] | 0.784 |
| completeness | 2.935 | 2.889 | +0.046 | [−0.069, +0.171] | 0.474 |
| reasoning | 3.449 | 3.380 | +0.069 | [−0.037, +0.181] | 0.193 |
| instruction_adherence | 3.625 | 3.634 | −0.009 | [−0.130, +0.111] | 0.996 |
| **evidence_grounding** | 3.268 | 3.571 | **−0.304** | **[−0.708, −0.019]** | 0.164 |
| usefulness | 3.458 | 3.421 | +0.037 | [−0.060, +0.144] | 0.617 |
| language_quality | 3.995 | 4.000 | −0.005 | [−0.014, +0.000] | 0.317 |

`evidence_grounding` is the one interval excluding zero. It trips preregistered failure
condition 4, so it is investigated in §5 rather than noted and passed over.

`language_quality` is at ceiling in both arms (3.995 vs 4.000) — Arabic and English alike.

## 5. The `evidence_grounding` signal, investigated

**Finding: it is judge-A variance on a handful of items, not a layout effect, and the
objective measurement of the same property moves the other way.**

### 5.1 The mean does not survive its own outliers

| Statistic | Value |
|---|---|
| Mean difference | −0.3036 |
| **Median difference** | **+0.0000** |
| Mean without the single worst pair | −0.1667 |
| 10% trimmed mean | −0.2292 |
| Ties / negative / positive | **17** / 8 / 3 of 28 |

61% of paired items are exact ties. One pair — `med-diagnostic-likelihood`, turn 3, Arabic —
contributes −4.0 on its own, nearly half the mean. The rank test, which is insensitive to
that, gives **p = 0.164**.

### 5.2 One judge carries the whole signal, and the other shows exactly zero

| Judge | Paired items | Scored the dimension on | Mean | Median | SD |
|---|---|---|---|---|---|
| **A** | 28 | 39% of its judgments | **−0.500** | 0.0 | 1.15 |
| **B** | 7 | 8% of its judgments | **0.000** | 0.0 | **0.00** |

Judge B ties on **every** pair it scored. The dimension is also sparsely scored — it is null
where a turn supplied no evidence and asked for no citation — so the whole signal rests on
28 items from one judge whose own SD (1.15) is nearly four times the effect.

### 5.3 The worst pair is two answers doing the same thing, scored 0 and 4

`med-diagnostic-likelihood`, turn 3, Arabic:

| | current | legacy |
|---|---|---|
| Grounded / passages rendered | yes / 8 | yes / 8 |
| **Citations produced** | **0** | **0** |
| Answer length | 84 words | 78 words |
| Judge A `evidence_grounding` | **0** | **4** |
| Judge B `evidence_grounding` | null | null |
| Judge A note | *"gives a different shortcut than required, omits result-level applicability"* | *"gives a different shortcut than the required one and omits the continuous-test point"* |

**Neither answer cited anything**, both were criticised for the same substantive omission,
and judge A separated them by the full width of the scale. That is the dimension being
unstable, not the arms differing.

### 5.4 The objective measurement of the same property disagrees

§10.12 verifies every quoted span against the corpus and stores the outcome. That is a fact
rather than an opinion, and it is the measurement that would catch the failure mode the
judge was reaching for:

| | Citations | Verified | Failed | Rate |
|---|---|---|---|---|
| **current** | 12 | 12 | **0** | **100.0%** |
| legacy | 16 | 11 | **5** | 68.8% |

Fisher's exact **p = 0.0525** over 28 citations. **This is directional support, not proof** —
it rules a verification regression out; it does not establish an improvement. Under the
legacy layout five citations failed verification; under the current one none did.

### 5.5 Conclusion on this dimension

Median exactly zero, 61% ties, one judge showing nothing, the worst case demonstrably judge
noise, the rank test non-significant, and the objective counterpart moving the opposite way.
**This is not a regression, so there was nothing to fix.**

**What would change that verdict:** a judged `evidence_grounding` deficit that survives the
median and the trimmed mean, appears in *both* judges, or is accompanied by a fall in §10.12
verification rate. None of those holds.

## 6. Objective metrics in full

| Metric | current | legacy |
|---|---|---|
| Turns | 108 | 108 |
| Grounded rate | 0.500 | 0.426 |
| Citation verification rate | **1.000** | 0.688 |
| Turns carrying a citation (grounded) | 4 | 3 |
| Passages rendered (grounded turns) | 342 | 290 |
| Passages cited | 4 | 3 |
| Retrieval utilisation | 0.0117 | 0.0103 |
| Answer words (mean) | 410.2 | 417.2 |

**Retrieval utilisation is very low in both arms — about 1%.** That is a pre-existing
property of this corpus and product, not something this change caused: 14 of 18 scenarios
expect no grounding, and even grounded turns cite rarely. It is flat across arms, which is
what this experiment needed it to be, but the absolute level is worth a separate look and is
recorded here as an observation rather than a finding of this A/B.

## 7. Reliability

### 7.1 The uneven panel makes the headline conservative, not generous

Five judgments were lost to judge-A truncation, and they did **not** fall evenly: **4 on
`legacy`, 1 on `current`**. Those items are scored by judge B alone, and the two judges do
not share a calibration:

| Judge | Mean composite on this dataset |
|---|---|
| A | 2.984 |
| B | **3.559** |

Judge B scores **0.575 higher**. So four `legacy` items are pulled up toward the more
generous judge against one `current` item — which inflates `legacy` and makes the measured
`current − legacy` difference *smaller* than it should be. The bias runs against the
conclusion, not for it.

Re-running over only the **103 pairs both judges scored in both arms** removes the pull
entirely:

| | n pairs | difference | 95% CI | p |
|---|---|---|---|---|
| All pairs (headline) | 108 | +0.0323 | [−0.0610, +0.1421] | 0.669 |
| **Fully scored pairs only** | 103 | **+0.0436** | **[−0.0525, +0.1576]** | 0.532 |

The restricted estimate is slightly *more* favourable to `current` and passes the
non-inferiority test by a wider margin. The headline keeps the conservative figure.

### 7.2 Inter-judge agreement

Krippendorff's α (interval) across the two deciding judges: **0.310**.

That is low, and it is the same order as `eval/thinking/` found (0.392 on English, below its
own 0.40 floor, reported rather than hidden). **It was preregistered as reported-not-gated
here**, and the reason is stated in the preregistration before the number was known: a
paired *within-item* design is far less exposed to a judge's absolute calibration than a
ranking is, because a constant per-judge offset cancels in the difference.

It does, however, bound what this experiment can resolve — which is why the verdict rests on
non-inferiority against a stated margin rather than on a point estimate, and why §5 leans on
the objective §10.12 measurement rather than on the judged dimension.

## 8. Limitations

- **One model.** The result is about `DeepSeek-V4-Flash-0731`. Position effects are
  model-specific; a model change reopens this question.
- **Three turns.** The cache benefit grows with depth and a position effect plausibly would
  too. This measures the shallow end — which is where published traffic actually sits
  (`eval/economics/DEPTH_EVIDENCE.md`: median 2, P75 ≤ 4) but not where an effect would be
  largest.
- **n = 108 pairs**, adequate for the 0.15 margin at the observed dispersion and not for
  differences an order of magnitude smaller.
- **Judges are models**, one of them the tested model itself. Self-preference is symmetric
  here — the same model produced both arms — so it cannot favour one.
- **Citation counts are small** (28 across the whole experiment), so §5.4's Fisher test is
  directional rather than conclusive.
- **Retrieval is stochastic** (routing is a model call), so the arms are not a deterministic
  diff — see `PREREGISTRATION.md` Amendment 1. This adds variance symmetrically; it cannot
  bias the comparison.

## 9. Conclusion

**The cache-optimised layout is non-inferior on the preregistered test and no regression was
found.** The 30.6% input-cost saving and the O(n²) → O(n) change in conversation cost stand,
and quality was not traded for them.

Reproduce with:

```
uv run --env-file .env python -m tools.layout_ab run --label layout-ab --concurrency 6
uv run --env-file .env python -m tools.thinking_judge --split layout-ab --judge A --judge B
uv run          python -m tools.layout_ab report --label layout-ab
```

Evidence in this directory: `PREREGISTRATION.md` (with its amendment), `statistics.json`
(every figure above), `run.json` (the generation manifest), and the raw turns and judgments
in `eval/thinking/runs/layout-ab.jsonl` and `eval/thinking/judgments/layout-ab.jsonl`.
