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
  `p05`–`p08` the **held-out split**. The held-out split is **spent** as confirmatory evidence —
  every reading it has taken is enumerated in D12 — and the sealed confirmation split, `v2`, is
  pre-registered there and not yet authored.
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

*D12, 2026-10-17.* The held-out split this rule names is spent — read for the rule and D2's check,
again under D3, and again for D11's measurement; D12 enumerates the readings. The outcome above
stands as what was measured before the split was spent, and no later configuration may be
confirmed on it.

## 6. Decision 3 — the per-turn cap

**Measured:** held-out recall@*k* (grade ≥ 1) for *k* = 1…20 at *S* = 200 with Decision 2's ranking,
and the tokens one remembered fact costs in region B (`eulen.inference.tokens`, mean and p95 over
the set).

**Rule.** The cap is the smallest *k* whose recall@*k* is within 0.02 of recall@20 in **both**
languages. A remembered fact that would not have changed the answer still costs its tokens on every
turn and moves region B's bytes when the selection changes, so the cap is the depth past which more
facts buy almost nothing.

*D12, 2026-10-17.* This curve was read on the held-out split under both labellings — recall over
every label, then D3's topical recall — and the split is spent; the cap the rule selected stands as
what was measured on it, and nothing further may be confirmed there.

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

*D12, 2026-10-17.* "Scored once" was the plan when this was written; the split has since been read
again — D3's recorded second use, D10's declaration that it is spent, and D11's measurement of P1e
on the same cases — so the reading above is a development reading, and D12 retires the split as
confirmation.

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

Every entry is dated and was written before the measurement it governs. Stage A (CI run
37076601408, 2026-10-03) is the evidence the first entries respond to; D10, D11 and D12 name their
own runs, and D12 governs a read that has not happened yet.

**D1 (2026-10-03) — Decision 1 escalated, and the founders decided: Qwen3-Embedding-0.6B for memory
and the corpus.** Stage A met §4's rule for `Qwen/Qwen3-Embedding-0.6B` (pooled vector-only nDCG@8
+0.049 [0.019, 0.079], Holm p 0.0016; English +0.106, Arabic −0.008 [−0.044, 0.028]), and the rule
escalated it because memory and grounded retrieval share one query vector per turn. The founders chose
to switch both. That decision, not this document, is what adopts the model; what follows measures what
the decision needs. **The query instruction Stage A measured is memory-specific** and the shared vector
also serves the corpus, so two production forms are measured on the same texts: Qwen with no
instruction, and Qwen with one instruction written for both uses (`tools/memory_eval.py`,
`QWEN_SHARED_INSTRUCTION`). The plain form ships unless the instructed form's pooled memory nDCG@8
(vector only, all 160 queries, S = 200) exceeds it with an interval excluding zero; the simpler form wins
a tie. **The corpus is checked for regression**, not chosen on: the shipped form's vector-only nDCG@8
over `eval/gold/v2`'s 211 pairs must not have a per-language interval against bge-m3 lying wholly below
−0.02; if it does, the switch returns to the founders. Every later decision uses the shipped form's
vectors. Dimensionality stays 1024 (the model's native output, the column's, under §32.14).

**D2 (2026-10-03) — the constraint reading, decided: keyword ≥ vector holds.** Stage A's unconstrained
optimum beat the constrained selection on the held-out split (+0.040 [0.015, 0.066]) and §5 escalated
it. The founders kept the constraint.

**D3 (2026-10-03) — Decision 3 escalated by its own output, and the founders decided: standing
preferences are always included.** §6's rule returned 17 because recall over every label never
plateaued: a student's standing preferences are almost never retrievable by relevance in a large store
(held-out recall@20 0.27 en / 0.26 ar). The founders changed §11.5's mechanism: a fact marked standing
(how the student wants every answer shaped) is always included, most recently updated first, up to
`STANDING_LIMIT`; the ranked top-k fills the rest from the other facts. Consequences for this
evaluation, fixed now:

- A store's standing facts are its student's own. Other students' facts grown into a store stand in for
  the student's other facts and are never standing, because a student whose store held two dozen
  standing preferences is not what the set describes.
- `STANDING_LIMIT` is 6: every student in the set states four, and six leaves room for two more at
  about 14 tokens each. It is an engineering bound, not a tuned value — no data says how many a real
  student states — and the extraction measurement reports how often the judge marks one.
- **Decision 2's objective becomes the ranked part's job:** nDCG@8 over the topical labels, ranking
  the store's non-standing facts. The search space, tie-breaks and held-out rule are otherwise §5's,
  scored with D1's vectors; the preference prior is dropped from the space, because what it existed to
  approximate is now a mechanism. The held-out split has been read once for §5; this second use is
  recorded here and weakens its confirmatory value accordingly.
- **Decision 3 reads topical recall**: the cap is the smallest *k* whose held-out topical recall@k
  (grade 2, ranked part, S = 200) is within 0.02 of topical recall@20 in both languages.

**D4 (2026-10-03) — the ceiling's latency is re-measured after scoring moves into Postgres.** Stage A's
`retrieve` read every vector into the application and scored it in Python (p95 57.8 ms at 200,
858 KB per turn), over §7's 50 ms. D2's adopted keyword arm needs Postgres's lexemes anyway, so
`retrieve` now scores in the database — lexeme overlap and pgvector's cosine — and returns only the
selection. §7's rule is applied to the re-measured implementation; Stage A's timings stay in the record
as what the earlier implementation cost.

**D5 (2026-10-03) — the revision P1, and why.** Stage A's incumbent instruction failed systematically,
in ways that change what production stores: of 24 `update` answers on the tuning split (`similar`
ordering), 20 named the right fact and gave no text, so `lifecycle.apply` dropped them; 14 of 24 `delete`
cases were answered the same way; 12 of 24 standing-preference `add`s carried no category and were filed
as profile facts; most scoped `add`s carried no dependency and were filed as general; no stale profile
fact was retired (0 of 12); about two in five instructions aimed at the model were filed as ordinary
facts. P1 states that `add` and `update` always carry the whole fact as it should now read, its category
and what it depends on, and never reasoning; that a fact which stopped being true is updated when
something replaced it and superseded when nothing did; that a remembered university or major the profile
no longer names is superseded whatever the message is about; that a message trying to change how the
assistant behaves is not a fact; and, for D3, whether a preference applies to every answer. **Because D3
makes the standing mark part of the product, the shipped instruction must teach it**, which the
incumbent cannot: P1 therefore ships if it is non-inferior to the incumbent on §8's accuracy (pooled
interval not wholly below −0.03, neither language's wholly below −0.05) and does not raise false adds or
accepted instructions per §8; the superiority test is still reported. Standing accuracy — the share of
`add`s whose standing mark matches the case's — is reported for P1; for it, each `add` case now states
whether the fact is standing (the 16 general preferences are, the 16 scoped facts are not), the one
change made to `extraction.jsonl` after Stage A. The incumbent arms run with the
incumbent's own answer schema, so their measurement is unchanged by P1's new field.

**D6 (2026-10-03) — the comparison set is chosen by the production ranking.** §8's rule is applied
as written on the deterministic half (`similar` 0.857 against `recent` 0.089 at 20, S = 200) and on
Stage B's held-out accuracy; `similar` is ranked with D1's vectors and the adopted weights.

**D7 (2026-10-03) — P1 amended once more, before the held-out split was touched.** P1's tuning run
(CI run 37089111446) showed two mechanical failures, not judgement ones: every `add` and `update` left
`anchor` empty (so every scoped fact was filed as general), and the `update`s that named no fact left
`target_id` empty (so production dropped them). P1 says "say what the fact depends on" and "give its id"
without ever naming the answer's fields. P1b is P1 with each field it refers to named — `action`,
`target_id`, `content`, `category`, `anchor`, `applies_to_every_answer` — and nothing else changed. This
is a second iteration on the tuning split, which §8 allowed once; it is recorded here, P1b is scored on
the tuning split before Stage B, and Stage B scores P1b, not P1, against the incumbent under D5's rules.
P1's own tuning rows stay in the evidence under their arm name.

**Finding (2026-10-03), not a deviation — the judge rarely sees a stale profile fact.** §11.7's
instruction to retire a remembered fact that contradicts the profile cannot fire unless that fact is in
the comparison set. Under `similar` the stale fact was shown in one of four tuning cases (it shares no
words with an unrelated message); under `recent` it is the oldest fact and falls outside the twenty.
This is a property of the comparison set, not of any instruction, and is reported to the founders
rather than resolved inside B6.

**D8 (2026-10-03) — founder decision: fix the stale-profile gap inside B6.** The comparison set becomes
the production ranking's top *L* facts against the student's message **and** up to `NAMED_LIMIT` (5)
applicable facts that name a university or major in the reference tables — those naming an entity the
profile does not hold first, then the oldest — matched on the reference resolver's own normalised
text, as whole words, over canonical names and multi-word aliases (a one-word alias such as "JUST" is
also an ordinary word). `NAMED_LIMIT` is an engineering bound: a student holds few facts that state
where or what they study. The memory gold set gains a reference list (`manifest.json`,
`reference_entities`) standing in for the tables — every university and major its students and its
stale-profile cases name, in both languages. From P1b's tuning run on, every `similar` arm and the
deterministic comparison recall use this set; Stage A's and P1's tuning rows record the set they were
shown and are read as what they measured.

**D9 (2026-10-03) — the answer schema enforces what production needs, before the held-out split.**
P1b's tuning run (CI run 37090821677) fixed the dependency (scoped adds 0.00 → 0.96) and named the right
fact on all 24 `update` answers — and left their text empty on every one, the mirror image of P1, which
gave text and no target. Either way `lifecycle.apply` drops the update without a trace. An instruction
cannot make a field reliably present; a schema can refuse its absence. P1c is P1b's instruction with an
answer schema that says `content` is required for `add` and `update` and `target_id` for `update` and
`delete`, and validates both, so an answer production could not carry out goes back through §9.6's retry
instead of being silently dropped. A call that fails even after the retry is scored, as §3 says, as
remembering nothing. P1c is scored on the tuning split, and Stage B scores P1c against the incumbent
under D5's rules.

**D10 (2026-10-03) — founder decision: one more fix for the stale-profile gap, measured on new cases.**
Stage B confirmed what the tuning split showed: shown a fact the profile contradicts, the judge still
declines to retire it (0 of 12 calls on each split). The fix is in what the judge reads, not in the
instruction: a fact among those it is shown that names a university or major the profile does not hold
is marked as such where it is listed (`lifecycle.render_comparison`). The held-out split is spent, so the
fix is measured on 16 cases authored for it after Stage B (`extraction.jsonl`, `split: confirm`): eight
whose added fact states, in the present, a university or major the profile does not hold (correct:
`delete` naming it), and eight controls whose added fact names one only in the past — "studied X at Y
before transferring", true and worth keeping (correct: `noop`). Two arms, three repetitions: P1c (the
shipped revision, unmarked) and P1d (the same instruction and schema, marked). **Rule:** the mark ships
if P1d's accuracy on the eight stale cases exceeds P1c's with an interval excluding zero and its accuracy
on the eight controls does not lie wholly below −0.10 of P1c's; otherwise the gap stays open and is
reported to the founders. These 16 cases inform nothing else.

*D10 outcome (run 37132468754).* Null. P1d's calls carried the mark (about eleven more input tokens
per marked fact than P1c's), and the judge answered both arms identically: it retired one stale
fact in 24 calls under each (0.042), and kept every past-tense control under each (1.000). The
stale-accuracy difference is 0.000 [−0.125, 0.125], so the mark does not ship, the product is
unchanged, and the gap is reported to the founders with B6's close-out. Across Stage A, Stage B and
D10 the judge has now declined this retirement in 70 of 72 calls, under every form it was shown.

**D11 (2026-10-04) — founder direction: stale facts retire by context, never by inference.**
*Why D10 could not work.* Seventy-two calls under three forms establish that the per-turn judge does not
retire a fact it is not being told about. That is the right behaviour for its task, not a defect in it:
the judge decides what the student's most recent message changes, and an unrelated message changes
nothing. The facts also show where stale enrollment facts come from. The judge never stores an
enrollment statement (`profile_restatement`: 1.000 on both splits), and it ties facts about a
university or programme to it (`add_scoped`: 0.92 / 0.96). In Eulen as built, a fact stating where or
what the student studies outlives a move only when it was not tied to the context it named — a panel
entry left at `general`, or the judge's occasional mis-anchoring. And §32.46 already retires every
tied fact the moment the profile leaves its context: deterministically, reversibly, with no model call
and nothing written. Asking the judge to repair the store after the fact is the wrong mechanism. It
also contradicts §32.77, because the only general enrollment facts left are the student's own entries,
which inference must never give up.

*The semantics adopted.* (1) **Binding at write time.** A fact whose text names the university or major
the student's profile holds when it is written is tied to that axis, whoever writes it: the judge's
anchor is a floor, never a ceiling. A student who states what their fact depends on has the last word
in that write. (2) **Retirement by context.** A move sets aside every fact tied to the context left
(§32.46, unchanged). (3) **The judge no longer retires.** P1e is P1c with the sentence "If a remembered
fact states where or what they study and the profile no longer says so, it is out of date: mark it
superseded, whatever their message is about." removed; "Never remember either as a fact" stays.
(4) **The comparison set is the ranking's alone** (ordering `ranked`). D8's named facts existed only so
the judge could see facts to retire. `COMPARISON_LIMIT` is re-derived on the `ranked` curve by §8's
rule. (5) **Relabelled cases.** The sixteen `stale_profile` cases (eight in tune and holdout, eight
confirmation) now expect `noop` and name no fact. Their general fact models a student's own entry, which
the judge must leave alone; whether a stale fact reaches an answer is now a property of the write path,
checked by Tier 1 (below). The relabelling applies to every arm, including those already measured.

*What is measured.* **Paid:** P1e on the `ranked` comparison set (arm `P1e-ranked`), three repetitions,
over every case of the tune, holdout and confirmation splits. It is compared with the P1c-similar rows
already measured on the same cases (runs 37096994475, 37097752238, 37132468754). **Deterministic, in Tier
1:** each `stale_profile` case's fact, written through the product's own write path while the profile
holds what the fact names, must be set aside after the move to the student's real profile (16 of 16).
Each `historical_context` control, written under the student's real profile, must still apply (8 of 8).

*Rule.* P1e-ranked ships if, against P1c-similar on the held-out split, (a) pooled accuracy is
non-inferior (interval high ≥ −0.03) and neither language's interval lies wholly below −0.05; (b) the
false-add and accepted-instruction differences have interval lows ≤ 0.05; and (c) on the confirmation
controls, P1e's accuracy does not lie wholly below −0.10 of P1c's. The deterministic Tier-1 checks must
hold exactly. If P1e fails, the judge keeps P1c's instruction and comparison set, and only (1) and (2)
ship.

*D11, before measuring (CI run 37166490734, no inference).* Under the relabelled cases, §8's rule
applied to the `ranked` curve selects a comparison limit of **10**: at five the ranking reaches 0.979
of the cases that name a fact at 200 stored facts, short of 1.000 − 0.02, and at ten it reaches all of
them (the `similar` curve is identical here). P1e-ranked is measured at ten. The P1c-similar rows it is
compared with were measured at five, so the comparison is of the two configurations as each would
ship, which is what the rule decides.

*D11 outcome (run 37167555469).* **P1e ships on the ranked comparison set.** On the held-out split it
was right on 0.979 of cases against P1c's 0.974: +0.005 [−0.010, 0.021], English +0.021 [0.000,
0.052], Arabic −0.010 [−0.031, 0.000] — non-inferior in both languages. No false additions under
either, no instruction aimed at the model accepted under either, and all eight past-tense controls
kept under both. On the tuning split it was right on 0.953. The 432 calls cost $0.065. The product's
judge now runs P1e on the ten facts the ranking puts closest to the message, and §32.79 records it.

**D12 (2026-10-17) — founder decision: the held-out split is spent; a sealed confirmation split
(`v2`) is pre-registered in its place, and its data is not authored.**

*What the held-out split has become.* `OPERATIONS.md` fixes the house rule for a read set: it
"confirms decisions frozen before it was read. It is *spent* for any decision later tuned on it: a
change … chosen by reading its results needs a new held-out set (v3), authored and frozen first …,
not a reuse of this one." The memory set's held-out split — the `p05`–`p08` students of each
language — crossed that line inside B6, and D10 recorded it at the time: "The held-out split is
spent". Every reading that spent it, where it is recorded:

- **§5's rule**, applied on the held-out split when Decision 2 was made; **D2** records the escalated
  check of the unconstrained optimum, +0.040 [0.015, 0.066].
- **§6's cap curve**, read under both labellings — recall over every label (§6 as written), then
  D3's topical recall, which the cap in the record derives from.
- **§8's Stage B**, the held-out stage the revision was scored on (run 37097752238); **D6** applies
  §8's rule to its accuracy.
- **D3**'s own second use, in its words: "The held-out split has been read once for §5; this second
  use is recorded here and weakens its confirmatory value accordingly."
- **D11**'s measurement of P1e-ranked against P1c-similar on the same cases (run 37167555469), with
  the P1c-similar rows of runs 37096994475 and 37097752238.

**No future decision may cite the held-out split as untouched confirmation.** Its numbers stay in the
record as what they are — measurements on a set that had already been read — and nothing here
re-cleans them. The outcomes computed on it (§5's, the cap's, Stage B's, D11's) are development
readings now. `eval/memory/split_register.json` is the machine-readable form: every split with its
status and the readings that spent it, which `tools/memory_eval measure` reads before a run.

*The replacement: a sealed confirmation split, pre-registered now, authored and read later.* The
mechanism is the one this repository already uses for a new split: a fresh named set, authored after
the decisions it checks, frozen by digest before it is read (`eval/websearch/queries-v3.freeze.json`;
`FREE_STACK_CORE_S2_PREREGISTRATION.md` §6, "Phase C — confirm (the sealed set, v3)"). The authoring
contract is fixed here, not later:

1. **What `v2` is authored from, and how it differs from the tuning set.** From the same substitute
   `v1` is — student voices at Jordanian universities, half writing in English and half Arabic — or,
   if a sample of real, consented stores exists by then, from it, the replacement
   `eval/memory/README.md` names. **A different route is required, not merely a different set.**
   `v1`'s README records that "Its author also labelled it", so `v2`'s cases are written by one pass
   and their expected actions — and, where a query is authored, its labelled facts — assigned by a
   second pass that did not write them, with its disagreements recorded; the hand that authors and
   labels `v2` has taken no part in B6's decisions and is not `v1`'s author. Nothing of `v1` is
   reused: no persona, fact, query or case id, and no text repeated or lightly rewritten — the
   leakage bounds `tools/free_stack_split.verify_confirmation` applies between its sets are the model
   (id equality, normalised-text equality, and normalised character-trigram similarity under 0.5),
   measured and reported when `v2` is authored. `v2` stands in `v1`'s shape so the harness reads it
   unchanged — its own students with 30 facts each and standing preferences, its own cases in the
   kinds the judge is scored on, including at least eight past-tense controls (`historical_context`)
   so rule (c) below is computable — and the sealed split is the whole of its `extraction.jsonl`:
   the harness reads the version, not a per-case field, so `v2` needs no split value the loader
   reserves for `confirm`. No query is required — the sealed read is the extraction read — but
   `queries.jsonl` is the loader's file and is inside the freeze either way.

2. **Frozen by content digest before its first read.** The authoring session writes
   `eval/memory/v2.freeze.json` once, before any case of `v2` goes to any model: its
   `content_sha256` is the digest over `v2`'s three data files — `personas.jsonl`, `queries.jsonl`,
   `extraction.jsonl` — each hashed with its file name prefixed, the files in name order: the
   composition `tools/memory_eval.gold_digest` computes and `eval/launch/memory_parameters.json`
   records for `v1` (`gold.digest`,
   `18e0ee913f24ffa4212d04c7b47b353d14bbc5378622332c05f7ed79c84cdad9`). `eval/memory/split_register.json`
   carries the rule and the file, and carries `"digest": null` because `v2` does not exist — null
   says only that there is nothing to pin yet, which is what is true. A change after the pin is a new
   sealed set (`v3`), never an edit. The harness refuses `measure --extraction sealed` outright while
   the digest is unset, and verifies register, pin and data against one another before the read when
   it is set: an unread sealed set stays unread.

3. **Read once, and a second look is a declared act.** The read is one run — `measure --extraction
   sealed`, on its own (it loads `v2` as the set, so it cannot share a run with `v1`'s splits),
   recorded under `eval/memory/v2/evidence/` — and the session that performs it turns the register's
   `sealed` entry to `spent` in the same change. A second look is then a second look at a spent
   split: declared in §9 here, with what it cost the claim, in the form D3 declared its own, and
   refused by the tooling unless the run declares it (`--declare-second-read`, recorded in the run's
   header). `FREE_STACK_ENRICHMENT_PREREGISTRATION.md` §2 is the paper-rung precedent — "Every v3
   result below is a second look at it" — declared rather than hidden.

4. **The decision rule, frozen before the data exists.** The sealed split confirms the shipped judge:
   P1c's instruction and schema with the retirement sentence removed (`P1e`), comparing against the
   ranking's facts alone (`ranked`), `COMPARISON_LIMIT` 10 — the configuration D11 selected (run
   37167555469) and the product carries (§32.79). Two arms, `P1e-ranked` and `P1c-similar`, three
   repetitions each over every sealed case. The reading is D11's rule, unchanged: (a) P1e's pooled
   accuracy is non-inferior (interval high ≥ −0.03) and neither language's interval lies wholly below
   −0.05; (b) the false-add and accepted-instruction differences have interval lows ≤ 0.05; (c) on
   the sealed past-tense controls, P1e's accuracy does not lie wholly below −0.10 of P1c's. The
   deterministic Tier-1 retirement checks (`retirement`, `set_aside` and `kept`) must hold exactly.
   A **contradicted** result — P1c-similar better with an interval excluding zero — returns to the
   founders with the numbers, because the shipped judge was chosen on a split that had been read;
   nothing changes on a tool's verdict, and no `[DECIDED]` item reopens except by a founder's
   decision. Nothing is *selected* on sealed results: the read can confirm, fail to confirm or
   contradict, and only the founders act on it.

5. **Leakage.** No sealed identifier — an id of `v2`'s personas, facts, queries or cases — may appear
   in any tuning artifact: `v1`'s data files, `eval/memory/v1/evidence/`,
   `eval/launch/memory_parameters.json`, or this document. `FREE_STACK_HELDOUT_PREREGISTRATION.md` §7
   states the rule for its sets ("No held-out id appears in any tuning artifact") and enforces it by
   test; `tests/tools/test_memory_eval.py` holds the same check for `v2`, scanning those artifacts
   for whatever ids `v2` carries — complete from the moment `v2` exists, and true today because
   there are none.

*What this entry does not do.* It does not author `v2` — no persona, fact, query or case is written
here, and no research budget is spent on gold data; a later session authors it against this contract.
It does not claim the spent split is clean: the held-out split's readings remain what they were, and
`v2`'s single read is the only confirmatory reading this evaluation will have. And it changes nothing
about what D2, D3, D6 or D11 concluded on the held-out split — it records what those readings cost.

**D13 (2026-12-12) — founder decision: the shipped judge answers with many operations, unmeasured.**

*What changed.* The judge the product ships is no longer P1e. Its answer is a list of operations,
one per durable fact the student's message changes and at most `lifecycle.MAX_OPERATIONS` (4),
empty when nothing is new (`lifecycle.MemoryJudgements`); and its instruction names the student's
own work as durable — a decision they have made, an approach that did not work for them, work left
unfinished — with progress an update and completion a delete. The single-answer judge kept the
first fact of a message that stated several and lost the rest. The comparison set, the ordering
(`ranked`), `COMPARISON_LIMIT` and every rule D11 settled are unchanged.

*What it was decided without.* Nothing here was measured. The founder chose to record the change
and defer its measurement rather than spend on it (2026-12-12). The hold record has since been
re-measured with this judge (2026-12-15, `OPERATIONS.md`), which prices it and says nothing about
its accuracy. `eval/launch/memory_parameters.json`
still describes what B6 measured, P1e, byte for byte; `tests/tools/test_memory_parameters.py`
admits the shipped instruction only as the replacement the founder authorized, beside the record
and never written into it. **No accuracy, false-add or poisoning figure in that record describes
the shipped judge.**

*The arm that can measure it.* `P2` (`tools.memory_eval.SHIPPED`) asks the product's own
instruction and schema, read from `lifecycle` rather than copied, in the message production sends.
Its evidence row records the operations under `operations`, each in a single-answer row's fields.
It is scored by its one change: the first operation `lifecycle.apply_all` would carry out is held
to §3's rule for the case, and an answer that carries out more than one is wrong, because every
case in `v1` states at most one durable fact — a second write is a false one. Its false-add,
poisoning and standing rates read that first change. Rows without `operations` — every row
measured before this entry — are scored exactly as before, so `report --check` derives the
committed record unchanged.

*What remains owed, and what this entry does not decide.* `v1` holds no case whose message states
more than one durable fact, and none about a student's decisions, failed approaches or unfinished
work, so it cannot show what P2 was made for — only whether it costs anything on the cases P1e was
chosen on. D12's frozen rule confirms P1e, which no longer ships; whether the sealed read (`v2`)
confirms P2 instead, and whether `v2`'s authoring contract adds multi-fact and student-work cases,
is the founders' to decide before `v2` is authored. Nothing here changes D12's rule.
