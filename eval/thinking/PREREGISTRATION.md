# Thinking-effort selection: preregistration (§9.5, §32.34, §33.1)

**Written before any arm result was inspected.** Everything below — the corpus, the
arms, the rubric, the weights, the statistics and the decision rule — was fixed first,
and the run that follows is scored against it rather than the other way round.
`eval/gold/v1/manifest.json` and `eval/pixel/confirmatory-v1/PREREGISTRATION.md` set the
precedent: a threshold chosen after seeing the numbers it judges is not evidence.

---

## 1. Question

`deepseek-ai/DeepSeek-V4-Flash-0731` is the fixed served model (**[DECIDED — §4.2.1]**).
Its `reasoning_effort` parameter is the only variable under test. The question is which
single wire effort Eulen should serve a chat turn at **by default** — that is, what
`DEFAULT_REASONING_TEMPERATURE` should resolve to through `LADDER`
(`eulen/inference/reasoning.py`).

This is a question about the **default**, not about abolishing the dial. §9.5's three
user-facing positions are decided and are not relitigated here.

## 2. Arms

The route's accepted vocabulary, verified live against
`https://api.deepinfra.com/v1/openai` on 2026-09-19 (`eval/thinking/route_contract.json`):

```
none | minimal | low | medium | high | xhigh | max
```

Seven arms, one per accepted value. `none` is **measured but ineligible for selection**:
§9.5 excludes it by founder decision ("Eulen never sends `none`"), and measuring it
relitigates nothing — it is the reference point that says how much thinking is worth at
all. If `none` were to win outright, that is a finding to escalate under §8.8, not a
decision to take in code.

`minimal` and `low` are likewise only reachable as a default if `LADDER` changes, which is
a founder decision (§8.2). `medium`, `high` and `max` are reachable today by moving
`DEFAULT_REASONING_TEMPERATURE` alone.

## 3. Held constant across arms

Model, corpus, turn order, thread structure, system prompt (`region_a`), retrieval corpus
and parameters, silo, memory, tool availability, context budget, attachment budget,
sampling temperature (the provider default — Eulen sets none on a first answer, §7.3),
citation enforcement, and the grading rubric. **Only `reasoning_effort` varies.**

The generation path is the production one: `TurnRunner.prepare` / `TurnRunner.run`, the
same two calls `chat/router.py` makes for a live request. Nothing is reimplemented for the
harness.

**Arms are interleaved, not blocked.** Every (scenario, language, arm) unit is shuffled
into one randomised order under a recorded seed, so provider-side load, time of day and
prefix-cache residency are balanced across arms instead of confounded with them.

## 4. Corpus

`eval/thinking/corpus.json`. Eighteen scenarios, each **three turns**, each authored once
and rendered in **English and Arabic** as the same task — so a paired comparison is paired
on the task, not merely on the topic.

- **Twelve `primary` scenarios** (36 turns per language, 72 turns per arm) carry the
  selection decision.
- **Six `holdout` scenarios** (36 turns per arm across both languages) are run only on the
  finalists, after the decision rule has been applied to `primary`. They confirm or
  refute; they never choose.

Families: analytical chemistry, molecular biology, epidemiology, machine-learning
methodology, clinical medicine, comparative literature, research design, real analysis,
thermodynamics, education research, statistics, and critical appraisal — plus, in the
holdout, buffer chemistry, genome editing, Arabic morphology, linear algebra,
econometrics and diagnostic reasoning. All are university level or above, and every turn
after the first depends on the one before it.

Each turn carries a **key**: the elements a correct answer must contain, and the **traps**
— named wrong answers a plausible-sounding response falls into. The key is what makes
"correctness" a measurement rather than a judge's impression of fluency, and it is what
stops a longer answer scoring higher merely for being longer.

Scenarios flagged `grounded` are written against documents that really are in
`eval/gold/v1/corpus.jsonl`, so §10.1.1's descent, §10.12's citation verification and the
grounded turn's buffering are all on the path for those turns.

## 5. Judges

Three, from three different labs, so a shared family prior cannot masquerade as agreement:

| Judge | Model | Why |
|---|---|---|
| A | `deepseek-ai/DeepSeek-V4-Flash-0731` | The tested model itself, as required. |
| B | *(a DeepInfra model — see §12b)* | Superseded by the founder amendment of 2026-09-20. |
| C | *(an independent Claude sub-agent — see §12b)* | Superseded by the founder amendment of 2026-09-20. |

**Judge A judges its own output at every arm**, so any self-preference is uniform across
arms and cannot by itself move the ranking. The real risk is a *verbosity* preference
correlated with effort; §8's length covariate and the per-judge breakdown are what test
for it. **No conclusion rests on judge A alone**: the reported composite is the mean of
the three, and the decision rule additionally requires the selected arm to hold under
judges B and C alone.

Judges run at a fixed `reasoning_effort` of `medium` and `temperature = 0`, identical for
every item and every arm.

**§12b replaced judges B and C**; the paragraphs above describe the panel as it stood
before the amendment, and are left as written rather than rewritten, because a
preregistration that edits itself is not one.

## 6. Blinding

Every judge call presents one candidate answer under a random opaque id. The arm, the
effort value and the identity of the generating configuration are never in the prompt.
Reasoning traces are never shown — they are a separate stream channel
(`streaming.EventKind.REASONING`) and are excluded from what is judged, exactly as a
student's answer excludes them. Item order within a judge batch is shuffled under a
recorded seed.

## 7. Rubric

Seven dimensions, each scored **0–4** (0 = absent/wrong, 4 = exemplary), plus two
separate measures:

| # | Dimension | Weight |
|---|---|---|
| 1 | Correctness — factual and technical accuracy against the key | 0.25 |
| 2 | Completeness — coverage of the key's required elements | 0.15 |
| 3 | Reasoning quality and task success | 0.20 |
| 4 | Instruction adherence | 0.10 |
| 5 | Evidence grounding and citation fidelity | 0.10 |
| 6 | Academic/research usefulness to a university student or academic | 0.10 |
| 7 | Language quality (Arabic or English, whichever the turn is in) | 0.10 |

- **`hallucinations`** — integer count of claims that are false or unsupported. Reported
  separately; not folded into the composite.
- **`traps_avoided`** — one boolean per named trap. Reported separately.

**Composite** = Σ(weight × dimension), range 0–4. Weights are fixed here and are not
re-tuned after the fact.

Dimension 5 is scored `null` on a turn that retrieved nothing, and a `null` dimension is
renormalised out of that turn's composite rather than scored 0 — a turn with no evidence
to cite is not a turn that cited badly.

## 8. Covariates recorded for every turn

Answer character and word length, reasoning tokens, input/cached/output tokens,
wall-clock latency, whether the turn was grounded, passage count, citation-verification
outcome, measured USD cost, and the settled credit figures from §18.6's ledger.

## 9. Statistics

- **Unit of analysis**: one turn. Paired across arms by `(scenario, turn, language)`.
- **Per language and pooled.** Pooled weights English and Arabic equally by construction
  (the corpus is balanced), matching §22.1.
- **Point estimates** with **bootstrap 95% CIs** (10,000 resamples, resampling *scenarios*
  rather than turns, because turns within a scenario are not independent).
- **Paired tests**: Wilcoxon signed-rank on per-item composite differences.
- **Effect size**: paired mean difference on the 0–4 scale, and Cliff's delta.
- **Multiplicity**: the preregistered family is (a) each arm against `high` — today's
  default — and (b) each adjacent pair on the ladder. Holm–Bonferroni within the family,
  α = 0.05.
- **Judge reliability**: Krippendorff's α (interval) over per-item composites across the
  three judges, plus pairwise Spearman ρ, reported per language.
- **Judge-bias probe**: Spearman ρ between composite and answer length, per judge; and the
  arm ranking recomputed with judge A excluded.

## 10. Decision rule — fixed here, applied once

Let `C(a)` be the pooled composite of arm `a` on the **primary** split, and `δ = 0.15` on
the 0–4 scale the **materiality threshold** (3.75% of range).

1. `A* = argmax C(a)` over eligible arms.
2. **Quality-maximal set** `Q` = eligible arms `a` with `C(A*) − C(a) < δ` **and** no
   Holm-adjusted significant deficit against `A*`.
3. Within `Q`, the **baseline** `b` = the cheapest arm by measured USD per representative
   conversation.
4. **Upward bias.** Select the highest arm `h ∈ Q` for which *either*
   (i) `C(h) − C(b) ≥ δ` with Holm-adjusted `p < 0.05`, *or*
   (ii) `h` beats `b` by `≥ δ` on the **difficult-case subset** — the hardest tercile of
   scenarios by across-arm mean composite, a ranking computed from all arms together and
   therefore not a per-arm selection — with Holm-adjusted `p < 0.05`;
   **and** `h`'s incremental cost per representative conversation over `b` is within the
   founder-approved ceiling (§12). Otherwise select `b`.
5. **Robustness gate.** The selected arm must also be in `Q` when judge A is excluded, and
   must not be significantly worse than any other arm in either language taken alone.
6. **Latency gate.** If two arms survive to here, prefer the lower p90 latency.
7. **Held-out confirmation.** The selection is re-scored on the `holdout` split against the
   runner-up. A selection significantly *worse* than the runner-up on holdout is overturned
   in favour of the runner-up; a selection merely not significantly better is confirmed —
   the holdout confirms, it does not re-decide.

## 11. What would falsify the exercise

- Krippendorff's α below 0.40 on either language: the judges are not measuring one thing,
  and no arm ranking derived from them is reportable. The run says so rather than
  reporting a winner.
- A composite/length Spearman ρ above 0.6 on **all three** judges: length is the latent
  variable and the rubric failed. Same outcome.
- Fewer than 90% of turns completing on any arm: that arm is not comparable and the run is
  incomplete rather than decided.

## 12. Founder-controlled inputs

The decision rule's cost ceiling in step 4, and anything downstream that moves §18's
weights, the 5-hour or 5-day window capacities, the tier prices or the credit definition,
are **founder decisions** (§8.2, §8.8). They are put to the founder with the measured
options before anything is encoded, and `REPORT.md` records the answer when it arrives.

## 12a. Instrument addendum — 2026-09-19, before any between-arm comparison

Recorded here rather than folded silently into §7, because the order things happened in is
what makes the rest of this document worth anything.

A three-item smoke test of the judging path was run against **one arm on one scenario**
(`none`, `math-uniform-convergence`, Arabic) to check that all three judges answer and
parse. Every dimension came back 4/4 from both judges that had run. Inspection of the
answer confirmed it was genuinely correct and complete — so the ceiling was real quality,
not judge leniency — but it showed the instrument had no headroom to *detect* a
difference if one existed.

Two changes were made at that point, and one was deliberately not made:

1. **Added `key_hits`** — one boolean per key element, in the key's own order, returned
   beside the scores. `key_coverage` (the fraction hit) is reported as a headline
   secondary measure. It is objective, it does not saturate the way a holistic 0-4 does,
   and it is the measure a reader can check against the corpus by hand.
2. **Tightened the scale anchors** so the top of the range is earned: a missing or wrong
   correctness-bearing key element caps correctness at 2, a wrong number caps it at 1, a
   missing key element caps completeness at 3, any hallucination caps correctness and
   usefulness at 2, and instruction adherence requires every explicit constraint met
   exactly. This makes the holistic scores track the key more tightly, which is what §7
   already said they were for.
3. **The composite and its weights were not touched.** They are the decision metric, and
   changing a decision metric after looking at data is the failure this document exists to
   prevent. The seven dimensions and the seven weights are exactly as fixed above.

No between-arm comparison existed when this was decided, and the smoke judgments were
discarded rather than reused. Every judgment in `eval/thinking/judgments/` was produced by
the instrument as described here.

## 12b. Founder amendment — 2026-09-20, judging panel and budget

The run stopped at 121 of 504 turns when the DeepInfra account reached its user-set
spending limit (`402: inference prohibited, you have reached user-set limit`). The
outage is recorded in `runs/primary.jsonl` as `provider_unavailable` rows; it fell on
every arm at roughly the same rate (8–12 each) because arms are interleaved, so it is a
gap in the evidence rather than a bias in it.

Put to the founder with the measured options, they decided three things.

**1. The panel changes, and `anthropic/claude-sonnet-5` is out.** The third judgment
source must be an **independent Claude sub-agent launched inside this session**, not
Claude bought through DeepInfra. The panel is therefore:

| Judge | What | Where |
|---|---|---|
| A | `deepseek-ai/DeepSeek-V4-Flash-0731` | DeepInfra — the tested model itself, as the brief requires |
| B | A strong, cost-efficient DeepInfra model, selected on measured judging suitability | DeepInfra |
| C | An independent Claude sub-agent, blinded | This session — no DeepInfra spend |

Judge B was **not** picked from a price list. Four candidates were run over the same
reference items already scored by the two superseded judges, and selected on agreement
with that reference, parse reliability and cost together (`eval/thinking/judge_selection.json`).

**The superseded panel's 93 judgments are kept**, in
`judgments/primary-superseded-panel.jsonl`, and are excluded from every number in the
report. They are what validated the instrument — they are the reason §12a's rubric
tightening happened — and deleting evidence because it was paid for under an earlier plan
would be the wrong kind of tidy. Nothing in the analysis reads that file.

**2. Judge C scores a preregistered stratified subsample, not every item.** A Claude
sub-agent judging all 504 answers is not a cost problem but a context one. The subsample
is **24 items per arm, 12 per language per arm, 168 in total**, drawn under a recorded
seed and stratified so every arm, language and scenario family is represented equally.
It serves exactly the two purposes a third rater serves: **inter-judge reliability**
(Krippendorff's α is computed on the subsample, where all three judges overlap) and the
**robustness gate** (§10 step 5's requirement that the selection survive without judge A).
`eval/gold/v1/validation/` set the precedent — that Arabic judge gate was established by a
second rater over 40 of 212 samples.

**The composite that decides uses one uniform instrument: judges A and B, over every
item.** Folding judge C in only where it exists would make the deciding number a
two-judge measurement on most items and a three-judge measurement on the rest — variance
that tracks subsample membership rather than the arm. Judge C instead does what a third
rater is actually for, and both uses are reported rather than folded in:

- **Inter-judge reliability.** Krippendorff's α and the pairwise correlations are computed
  on the subsample, which is where all three overlap.
- **An independent check on the selection.** §10 step 5 already required the selection to
  survive without judge A (the tested model judging itself). It must additionally sit
  within δ of the best arm **under judge C alone**, on the subsample. A selection that
  only holds under the judges that helped make it is not a selection this run reports.

This is a tightening of §10 step 5, decided before any judgment from the new panel
existed, and it can only make the gate harder to pass.

**3. §10 step 4's cost ceiling: there is none.** The founder's answer, in their words, is
*"No ceiling — quality decides alone."* Cost is measured and reported in full, and the
tier-COGS consequence is stated, but it does not gate the selection: the highest arm
showing a material, statistically supported gain wins whatever it costs. Step 4's
`within_founder_ceiling` check therefore passes unconditionally, and the report says so
rather than silently omitting the step.

**4. Budget.** $4.51 of DeepInfra credit remained at the amendment, with up to $10
additional authorised. The redesigned plan spends an estimated **~$2** in total — ~$0.42
to finish generation, ~$1 for judges A and B over every item, and ~$0.5 for the held-out
split — because judge C costs no DeepInfra credit at all. The held-out confirmation is
**kept**, as instructed.

**What did not change.** The corpus, the arms, the production path, the interleaving, the
rubric and its weights, the statistics, and the decision rule. The 121 valid turns and 38
complete clean conversation-units are preserved and the run resumes rather than restarting;
`_already_done` was corrected so a unit holding a failed turn is retried rather than
counted as done, and `deduplicate` keeps a retried turn from being counted twice.

## 12c. Judge C cannot read three of the twelve scenarios — 2026-09-20

Recorded because it narrows what judge C covers, and a reader should learn that here rather
than infer it from a gap in a table.

A Claude sub-agent's **request-level safety filter refuses the accumulated biomedical
content** of a judging batch. Two attempts failed with the same signature (`[bio]`): one on
Opus, immediately after reading a 21-item batch, and one on Sonnet, after marking thirteen
items. The refusal terminates the agent rather than the item, so a single flagged answer
takes every other answer in its batch with it.

The content is ordinary published academic material — a biofilm-eradication biomaterial, a
fatty-liver diagnostic redefinition, an SIRS epidemic model — and the task is marking
answers against a key written in advance. The filter is broad; that is its stated design.
It is not something this run can argue with, so it is something this run routes around and
declares.

**What was done.** `tools/thinking_subagent.py emit --exclude-scenario` drops whole
scenarios before the stratified draw, so the strata stay balanced across what remains.
Three primary scenarios are excluded from **judge C's subsample only**:
`bio-biofilm-nanodecoy`, `med-nafld-mafld`, `epi-covid-periodicity` (and, in the holdout,
their equivalents).

**What it does and does not change.**

- **The deciding composite is untouched.** It is judges A and B over *every* item, all
  twelve scenarios included (§12b). No arm loses an item from the number that decides.
- **Judge C's reliability and robustness figures rest on nine scenarios of twelve**, and
  the report says so wherever it reports them. Krippendorff's α is therefore an agreement
  figure about the non-biomedical part of the corpus.
- **Nothing is scored by fewer judges without being visible**: every judgment carries its
  judge, and `items_with_all_three_judges` is reported per language.

The alternative — dropping the three scenarios from the experiment entirely so that all
three judges see the same set — was rejected. It would have thrown away real measurements
from two DeepInfra judges over 126 turns in order to make a subsample tidy, and clinical
and biological reasoning is exactly the kind of work Eulen exists for.

## 12d. The reliability gate failed, and the metric was mine to choose — 2026-09-20

Recorded **after** the gate fired, and deliberately **not** acted on by changing the gate.

§11 fixed Krippendorff's α (interval) at a floor of 0.40. On the two DeepInfra judges it
came back at **0.267**. §11's instruction is unambiguous: no arm ranking derived from the
judges is reportable, and the run says so instead of naming a winner.

**The diagnosis.** Judge A's mean composite is 3.009 and judge B's is 3.605 — a systematic
0.60 offset, with a mean absolute per-item gap of 0.755, an item-level Spearman of 0.471
and an **arm-level** Spearman of 0.786 (p = 0.036). The judges largely agree on *ordering*
and disagree on *level*.

**Why that is awkward, and why the gate stands anyway.** The interval difference function
treats a constant rater offset as disagreement. In a paired design, where every arm is
scored by both judges on the same items, a constant offset cancels exactly and cannot
change which arm wins — so α-interval penalises this panel for something the comparison is
immune to. An ordinal metric, or Kendall's W over arm rankings, would not have.

That is an argument I could have made in §9 and did not. Making it **now**, having seen
that the rank-based view is the flattering one, is precisely the move this document exists
to prevent. **The gate stands as written.** The failure is reported as a failure, and the
choice of metric is reported as a limitation of the instrument rather than as a reason to
substitute a friendlier one.

**What a rerun should do differently.** Anchor the rubric with worked scored examples at
each band, so the judges share a scale and not merely an ordering; and preregister a
reliability statistic matched to a paired design rather than to absolute scoring.

## 12e. The founder's decision — 2026-09-20, final

**`DEFAULT_REASONING_TEMPERATURE` stays `MEDIUM`, resolving through `LADDER` to wire
`high`. `LADDER` is unchanged. No entitlement ceiling moves.**

Put to the founder with the full measurement: quality statistically indistinguishable
across every arm (each comparison against `high` null after Holm correction), the
reliability gate failed on English at α = 0.392, and the two candidate defaults differing
as follows —

| default | charge/turn | settled cost | absorbed | Idle turns per 5h | Idle COGS per exhausted 5h window |
|---|---|---|---|---|---|
| dial LOW → wire `medium` | 2.2 cr | 5.32 cr | 3.12 cr | 132.7 | $0.1228 |
| **dial MEDIUM → wire `high`** | 3.7 cr | 7.55 cr | 3.85 cr | 78.9 | **$0.1037** |
| dial HIGH → wire `max` | 7.2 cr | 9.61 cr | 2.41 cr | 40.6 | $0.0678 |

— the founder chose to keep the decided default. The recommendation on the table was the
move to `LOW`; it was not taken, and that is the founder's call to make. **This document
records the decision, not an argument with it.**

**What follows from it in code:** nothing changes. `DEFAULT_REASONING_TEMPERATURE` is
already `MEDIUM` and `LADDER` already maps it to `high`, so the production configuration
after this investigation is the production configuration before it — now measured rather
than assumed, which is the difference between a default and a decided default.

**What does not follow:** the run's other findings stand on their own and are acted on
separately. The four fixed defects are fixed. §3.5's timeout is sized from the measured
distribution. §3.6 remains escalated. The credit-weight overrun the table above exposes is
reported as a recommendation and nothing in §18.3 is touched.

## 13. Reproducibility

`eval/thinking/` carries the corpus, the route contract, the raw per-turn generations, the
raw per-judgment scores, and the computed statistics. Re-running is:

```
uv run --env-file .env python -m tools.thinking_effort --split primary
uv run --env-file .env python -m tools.thinking_judge --split primary
uv run python -m tools.thinking_report
```

Seeds are recorded in each output file.
