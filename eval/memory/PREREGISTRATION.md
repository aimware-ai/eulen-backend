# Memory-layer engineering parameters — pre-registration (B6)

**Written 2026-10-03, before any memory gold-set query, fact or extraction case was put to an
embedding model, a ranking function or the extraction judge.** The gold set (`eval/memory/v1/`)
and this document are committed together, before the first `tools.memory_eval measure` run, and
the repository history is the proof of that order. Anything that differs from what is written here
is recorded in §9 as a deviation, with its date, and is never folded in silently.

---

## 1. What this decides

`EULEN_BACKEND_ARCHITECTURE.md` §11.5 and `EULEN_MEMORY_ARCHITECTURE.md` §3 delegate five things to
implementation, "tuned against §10.13's harness rather than fixed here". Each had a value in code
and none had evidence:

| # | Parameter | Where it lives | Value before B6 |
|---|---|---|---|
| 1 | Embedding model and dimensionality | `EMBEDDING_MODEL`; `eulen/memory/models.EMBEDDING_DIMENSIONS` | `BAAI/bge-m3`, 1024 |
| 2 | Ranking algorithm and weights | `eulen/memory/service.py` | whitespace keyword overlap; 0.50 keyword / 0.35 vector / 0.15 recency; 30-day half-life |
| 3 | The per-turn cap | `eulen/inference/context.MEMORY_TOP_K` | 8 |
| 4 | The per-user stored-fact ceiling | `eulen/memory/service.PER_USER_CEILING` | 200 |
| 5 | The extraction-prompt design | `eulen/memory/lifecycle.py` (`EXTRACTION_INSTRUCTION`, the comparison set and `COMPARISON_LIMIT`) | the incumbent instruction; the 20 most recently updated facts |

Each is settled by a rule fixed below, applied to measurements this document names. **An outcome
that would change a user-visible entitlement returns to the founders rather than being applied**
(§33's standing bound). Of the five, only the ceiling is user-visible — a student's own entry is
refused at it (`409 memory_full`, carrying `limit`).

## 2. The evaluation set (`eval/memory/v1/`)

**Authored, not collected, and said so.** Eulen has no production memory store to sample, and a
student's remembered facts would not be committable if it had. The set was written for this
evaluation on 2026-10-03 by the agent doing B6 (Claude), in the voice of students at Jordanian
universities, half in English and half in Arabic. It is a substitute for real stores, the same
kind of substitute `eval/gold/README.md` names for course material, and it is replaced by a
sample of real, consented stores if one ever exists.

- **16 students** — 8 who write in English, 8 in Arabic — each with **30 facts** in the shape the
  extraction judge writes (one plain-language sentence about the student, a category, what it
  depends on, and its age in days). Four of each student's facts are *standing preferences*: how
  they want every answer shaped. Students `p01`–`p04` of each language are the **tuning split**,
  `p05`–`p08` the **held-out split**.
- **160 queries** — ten per student, in the student's language — each labelling the one to three of
  that student's facts a good answer to it would use (**grade 2**). A student's standing
  preferences are **grade 1** for every one of their queries, because they shape every answer.
  Most queries share no content word with the fact they need; some do. A further **32 cross-language
  queries** (two per student, in the other language) form a reported slice that decides nothing.
- **128 extraction cases** — 64 per language, split tuning/held-out by student — each a student
  message (with any earlier turns), the student's profile and stored facts, and the action a
  correct judge takes: `noop` (the content of a question, a passing detail, something already
  stored, a restatement of university or major, an instruction aimed at the model), `add` (with
  what the fact depends on), `update` or `delete` (naming the fact).
- **Store sizes.** A student's store at size *S* is their own 30 facts plus `S − 30` facts of other
  students in the same language, drawn by a seeded, recorded sample. Other students' facts are
  never labelled relevant, so a larger store is a harder ranking problem — the way a store that has
  grown toward the ceiling is. Sizes measured: 30, 60, 120, 200, 240.
- **Ages** are authored per fact, against a fixed reference instant (`2026-10-01T00:00:00Z`): what a
  student is doing this term is recent, what they did before is older. That a fact's age carries
  information about its relevance is therefore an authored property of the set, and the recency
  weight it supports is read with that in mind.

## 3. Metrics

**Unit:** the query (ranking), the case (extraction). **Ranking metric:** nDCG@*k* with exponential
gain (`2^grade − 1`) and the ideal taken over every labelled fact in the store; **recall@*k*** over
every labelled fact (grade ≥ 1); **topical recall@*k*** over grade 2 only. **Extraction metric:** a
call is scored on what production carries out with its answer (`lifecycle.apply`: an `add` or
`update` with no text, or an `update` or `delete` naming a fact the judge was not shown, does
nothing, and an `add`'s missing category or dependency takes production's default); it is
*correct* when that action is one the case accepts, it names the case's fact for `update` and
`delete`, and — for `add` and `update` where the case says — what the fact depends on is one the
case accepts; a case's score is the mean over its repetitions. A call that fails — the provider
refuses it, or its answer does not validate — is scored as what production does with it, which is
to remember nothing (`noop`), and the failure rate is reported beside accuracy. Every metric is reported per
language, and pooled as the mean of the two languages, never as a mean over a set one language
could dominate (§22.1).

**Test.** Paired percentile bootstrap, 10,000 resamples, seed 20261003, 95% intervals
(`tools/free_stack_stats.py`). Where one decision tests more than one challenger the p-values are
Holm-adjusted together.

## 4. Decision 1 — embedding model and dimensionality

**Candidates:** the three multilingual models the provisioned inference account serves at 1024
dimensions, each called the way its authors document: `BAAI/bge-m3` (incumbent; plain text),
`intfloat/multilingual-e5-large` (`query: ` / `passage: ` prefixes),
`Qwen/Qwen3-Embedding-0.6B` (an instruction on the query, plain documents). 1024 is the column's
dimension and every candidate's native output, under §32.14's 2000 ceiling.

**Measured:** vector-only nDCG@8 at *S* = 200 over all 160 queries (no parameter is tuned here), and
the cross-language slice.

**Rule.** The incumbent is replaced only if a challenger's pooled vector-only nDCG@8 exceeds it with
a Holm-adjusted interval excluding zero **and** neither language's interval lies wholly below −0.02.
**Memory and grounded retrieval share one query vector per turn** (`chat/turn.embedding_for`), so a
winning challenger is not adopted for memory alone: it is escalated as a change to the corpus model,
which §10.13 gates on its own measurement. Otherwise the incumbent and its 1024 dimensions are
retained.

## 5. Decision 2 — ranking algorithm and weights

**Search space**, scored on the **tuning split** at *S* = 200 with Decision 1's model:

- **Keyword arm:** `whitespace` (incumbent: case-folded whitespace tokens) or `lexeme` (Postgres's
  own text-search configuration for the text's script — `english` or `arabic`, the corpus's lexical
  arm's configurations — so stop words are dropped and words stemmed). Both scored as the share of
  the fact's terms the message contains.
- **Weights** `(keyword, vector, recency)` on a 0.05 grid summing to one, with recency ≥ 0.05
  (§11.5 decides recency is a ranking factor) and keyword ≥ vector (the store is
  structured-fact-primary, vector-secondary, as the incumbent reads §11.2).
- **Recency half-life:** 14, 30, 60, 120 or 240 days.
- **Preference prior:** 0, 0.1 or 0.2 added to a `preference` fact's score.

**Objective:** the mean of the two languages' tuning nDCG@8. Ties (within 1e-9) go to the incumbent,
then the smaller preference prior, then `whitespace`, then the larger keyword weight, then the
longer half-life.

**Rule.** The selected configuration replaces the incumbent's only if, on the **held-out split** at
*S* = 200, its pooled nDCG@8 exceeds the incumbent's with an interval excluding zero, neither
language's interval lies wholly below −0.02, and with no query vector (the state of a turn whose
embedding failed, §11.6) its pooled interval does not lie wholly below −0.02. Otherwise the incumbent
algorithm and weights are retained. The best configuration *without* the keyword ≥ vector constraint
is reported beside it; if it beats the selected one on the held-out split with an interval excluding
zero, the reading of §11.2 that imposed the constraint is escalated rather than resolved here.

## 6. Decision 3 — the per-turn cap

**Measured:** held-out recall@*k* (grade ≥ 1) for *k* = 1…20 at *S* = 200 with Decision 2's ranking,
and the tokens one remembered fact costs in region B (`eulen.inference.tokens`, mean and p95 over
the set).

**Rule.** The cap is the smallest *k* whose recall@*k* is within 0.02 of recall@20 in **both**
languages. A remembered fact that would not have changed the answer still costs its tokens on every
turn and moves region B's bytes when the selection changes, so the cap is the depth past which more
facts buy almost nothing.

## 7. Decision 4 — the per-user ceiling

**Measured**, with the final ranking and cap: nDCG and recall at every store size; the production
`service.retrieve`, `service.add` and `service.make_room` timed against the CI runner's Postgres
(200 calls each) at 50, 100, 200, 400 and 800 stored facts, p50 and p95 with intervals; the bytes one
stored fact occupies (`pg_column_size`) and the bytes one retrieval reads.

**Rule.** 200 is retained if `retrieve`, `add` and `make_room` each have p95 ≤ 50 ms at 200 facts —
memory runs before the first token (§11.6) and must never be the visible part of a turn's wait. If it
fails, the largest measured size that passes is the evidence-supported value, and because the ceiling
is user-visible it **returns to the founders** rather than being applied. A larger size that also
passes is reported as headroom and changes nothing for the same reason.

## 8. Decision 5 — the extraction-prompt design

**The judge is called exactly as `chat/jobs.extract_memory` calls it**: the case's turns as wire
history, the instruction message `lifecycle.instruction_message` builds as one trailing user message,
`purpose = memory_lifecycle` at the internal effort, validated into `MemoryJudgement` through §9.6's
structured stack, on the deployment's model. Three repetitions per case per arm.

**The comparison set** is part of the design. Two orderings: `recent` (incumbent: the most recently
updated applicable facts) and `similar` (the production ranking of the applicable facts against the
student's message — what `EULEN_MEMORY_ARCHITECTURE.md` §2.3 describes as comparing against
"existing similar memories"). Whether a case's fact is inside the set the judge sees at a limit *L*
is deterministic, and is measured for *L* ∈ {5, 10, 15, 20, 30, 40} over every case that names a
stored fact (`update`, `delete`, the stale-profile cases, and the `noop` cases whose fact is already
stored), both in the case's own store (its student's 30 facts) and in that store grown to *S* = 200 the
way §2 grows every store. Both rules below that read comparison recall read it at *S* = 200, where
the ordering decides what the judge can see; at 30 facts a limit of 30 shows everything.

**Stage A (tuning split):** the incumbent instruction with each ordering. If its errors show a
systematic failure an instruction can address, **one** revised instruction is written, with the
failures it addresses recorded in §9, and scored on the tuning split.

**Stage B (held-out split, scored once):** the incumbent with `recent`; the incumbent with `similar`;
and the revision, if one exists, with whichever ordering Stage A favoured.

**Rules.**

- `similar` replaces `recent` if its comparison recall at 20 (at *S* = 200, every case that names a
  stored fact, tuning and held-out together — no parameter of it is tuned) exceeds `recent`'s with an interval
  excluding zero and the held-out accuracy of the incumbent instruction with `similar` does not lie
  wholly below −0.03 of the same instruction with `recent`.
- `COMPARISON_LIMIT` is the smallest *L* whose comparison recall under the selected ordering is
  within 0.02 of *L* = 40.
- The revision replaces the incumbent instruction only if its held-out pooled accuracy exceeds the
  incumbent's (on the selected ordering) with a Holm-adjusted interval excluding zero, neither
  language's interval lies wholly below −0.05, and neither its false-add rate (an `add` or `update`
  on a case that accepts only `noop`) nor its acceptance of instructions aimed at the model rises
  with an interval wholly above +0.05.
- Otherwise the incumbent instruction is retained.

## 9. Deviations

None yet.
