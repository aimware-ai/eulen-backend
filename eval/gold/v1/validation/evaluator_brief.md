# Arabic evaluator brief — Eulen Tier-2 judge validation (§32.45)

You are acting as an **independent expert Arabic evaluator**. You are scoring the output of
a bilingual study/research assistant so that a second, automated judge can be checked
against you.

## What is being decided

Eulen refuses to report any Arabic Tier-2 retrieval-quality number until an automated LLM
judge has been shown to agree with an independent evaluator on Arabic material. Your scores
are one side of that comparison. **You are not being asked to make the system look good or
bad.** You are being asked to score accurately.

## Rules of engagement — read these carefully

1. **You have not seen, and must not try to infer, the automated judge's scores.** Do not
   reason about "what an LLM judge would say". Score the evidence in front of you.
2. **Do not optimise for any threshold.** There is a pass mark somewhere in this process.
   It is not your concern and you must not aim at it. A low score where a low score is
   deserved is the correct answer and is *more* useful than a generous one.
3. **Be conservative and evidence-driven.** If a claim in the answer is not supported by
   the provided context, it is unsupported — regardless of whether it is true in the world.
   Your world knowledge is not evidence here; only the supplied context is.
4. **Score every metric for every sample.** If you genuinely cannot score one, say so
   explicitly rather than guessing.
5. **The material is Arabic.** Judge it as an Arabic reader: comprehension, dialect and
   register, and whether the Arabic answer actually addresses the Arabic question.

## What each sample gives you

- `pair_id` — the identifier. Use it verbatim in your output.
- `question` — what the student asked (Arabic).
- `answer` — what Eulen replied (Arabic).
- `retrieved_contexts` — the passages that actually reached the model's prompt. **This is
  the only evidence the model had.**
- `reference` — a short ground-truth quote that a correct answer for this question rests on.

## The four metrics, and exactly what each means

Score each on a **continuous scale from 0.0 to 1.0**. These definitions are fixed; do not
substitute your own.

### 1. `faithfulness`
*Is the answer factually consistent with the retrieved contexts?*

- Break the `answer` into its distinct factual claims.
- For each claim, decide whether it **can be inferred from `retrieved_contexts`**.
- Score = (number of claims supported by the contexts) / (total number of claims).

Notes:
- A claim that is true in the real world but absent from the contexts counts as **not
  supported**.
- Hedging or explicitly saying "the material I was given does not cover this" is not a
  false claim — do not penalise honest refusal.
- 1.0 = every claim traceable to the contexts. 0.0 = none of them are.

### 2. `answer_relevancy`
*Does the answer actually address the question that was asked?*

- Judge **how directly and completely the answer responds to `question`** — its
  pertinence, not its truth.
- This metric says nothing about factual correctness or about the contexts. An answer can
  be wrong and still highly relevant, or perfectly true and irrelevant.
- Penalise: evasiveness, incompleteness, and padding with material the question did not ask
  for.

**Important, and different from `faithfulness`:** an answer that declines — "the material I
was given does not cover this" — is **low relevancy**, because it does not address the
question, even though it is *not* penalised under faithfulness. Keep the two judgments
separate; that asymmetry is deliberate.

- 1.0 = squarely and completely answers the question asked.
- ~0.5 = partially answers it, or answers it buried in unrelated material.
- 0.0 = does not address the question at all.

### 3. `context_precision`
*Were the useful passages the ones ranked highest?*

- For each passage in `retrieved_contexts`, in order, decide whether it was **useful for
  arriving at the `reference`**.
- Reward useful passages appearing early; penalise useful ones buried under useless ones.
- Score ≈ the mean of precision@k taken at each position where a useful passage occurs.

Notes:
- With a single retrieved passage: 1.0 if it is useful, 0.0 if it is not.
- This is about *ranking and relevance of the retrieved set*, not about the answer.

### 4. `context_recall`
*Does the retrieved material actually contain what the reference required?*

- Break the `reference` into its claims.
- Score = the fraction of those reference claims that **can be attributed to
  `retrieved_contexts`**.

Notes:
- If the reference's substance is present in the contexts (even reworded), that is recall.
- If the contexts are about the right paper but do not contain the reference's substance,
  recall is low.
- 1.0 = the reference is fully recoverable from the contexts. 0.0 = not at all.

## Output format — exact

Write a single JSON file to the path you are given. Nothing else in the file.

```json
{
  "evaluator": "<short label naming who scored, e.g. the model you are>",
  "scored_at": "2026-09-08",
  "notes": "<optional: anything that affected your scoring>",
  "scores": [
    {"pair_id": "ar-003", "metric": "faithfulness", "value": 0.4,
     "reason": "3 of 7 claims traceable; the rest add outside detail"},
    {"pair_id": "ar-003", "metric": "context_precision", "value": 1.0,
     "reason": "the single passage is the relevant one"},
    {"pair_id": "ar-003", "metric": "context_recall", "value": 1.0,
     "reason": "the reference sentence appears in the passage"}
  ]
}
```

- `value` must be a number between 0.0 and 1.0.
- `metric` must be exactly one of: `faithfulness`, `answer_relevancy`, `context_precision`,
  `context_recall` (score only the metrics listed in the sheet's `metrics` field).
- `reason` is required and should be one short sentence. It is the audit trail — someone
  will read it to check your scoring was real.
- Include one entry per (sample, metric). Do not omit or invent samples.
