# Free Academic Stack — retrieval root-cause and production fix

**What this is.** §33.1 item 6 closed with a finding it could not act on: the free academic
stack's precision@10 was **0.158 English and 0.071 Arabic**, roughly one relevant work in
fourteen in Arabic. This is the follow-up that finding named. It root-causes the stack provider
by provider, fixes what it found, and re-measures on the same queries with the same grader.

**Headline.** Arabic precision@10 **0.172 → 0.289** and English **0.240 → 0.358**, on item 6's
own denominator (`eval/launch/free_stack_retrieval.json`). Both paired 95 % intervals exclude
zero. The absolute levels are **not** directly comparable to 0.158/0.071 — §6 says why — but the
paired difference is, and it is the number that answers the question.

---

## 1. Root causes, per provider

Every claim below is measured, and the raw measurements are in
`eval/papers/free-stack-probes.json` and in the transcript of `tools/free_stack_probe.py`.

**A single cause sits behind most of them: the request path had no query construction at all.**
`SourceRequest.query` is documented as "the student's turn, as written", and every provider
received that sentence. Five of the six expect *terms*, and the sixth expects a Boolean
expression. The Arabic figures were the worst because Arabic carries more function words per
content word, but the defect was language-independent and English was merely masked by the size
of the English corpora.

| Provider | What was wrong | Evidence |
|---|---|---|
| **OpenAlex** | The student's sentence went into `search=`, which OpenAlex treats as **every term `AND`**. The Arabic question that opens §3 returned **0** at every filter tried. | Live: full Arabic question → 0; two-term Boolean over the same words → 21,265. |
| **OpenAlex (second)** | The `language:ar` filter was appended to *every* Arabic query, on a flag `openalex.py`'s own docstring calls "demonstrably wrong", and it is an extra `AND` term on top of an already-impossible conjunction. | Live: `has_abstract:true` → 534 with 3/5 top rows Arabic; adding `language:ar` → 409 with 5/5. Useful on a narrow rung, harmful as a permanent constraint. |
| **OpenAlex (third)** | Two of six providers were **absent from the shipping stack** — `.env` carried no `OPENALEX_API_KEY` or `SPRINGER_NATURE_API_KEY`, so `available()` was `False` for both. | `available()` returns `bool(self._api_key)`. |
| **DOAJ** | The sentence went into the path as an Elasticsearch `query_string`, and `bibjson.journal.language:ar` — **the journal's** language, not the article's — was `AND`-appended. Measured `x-total-count: 0` for the Arabic shape **and for the English one**. | Live: shipping shape → 0; fielded Boolean over the same Arabic words → 186. |
| **Crossref** | `query=` is Crossref's fuzzy all-fields search, references included. It answered an Arabic question with 8,618 records and a *nonsense* query with 322,816 — the signature of similarity scoring over a term list that is not a term list. | Live: `query=` → 8,618 (3/10 keep); `query.bibliographic` → 4,674 (5/10 keep). |
| **PubMed / PMC** | **The most serious defect found.** With `db=pmc` and the open-access filter, PMC **discards non-Latin terms and answers the rest of the query** — the filter alone. An Arabic question returned **2,419,911**, which is *exactly* the size of the whole PMC open-access subset, and so did a nonsense Arabic token and an empty term alike. Eulen then ranked 25 arbitrary records from a 2.4-million-record slice and put them in front of a student. | Live, three ways: question, nonsense token and empty term all → 2,419,911; the subset itself → 2,419,911. |
| **PubMed (second)** | `tool` and `email` were **never sent**, and NCBI documents both as required on every E-utilities request and requires them to be *registered*. Every request this provider made was out of policy. | Absent from `_params`. |
| **arXiv** | The sentence went into `search_query=all:`, where arXiv documents a bare space as *extending the query to multiple fields* — not as a conjunction. | arXiv user manual, §5.1. |
| **arXiv (second)** | arXiv answers **`406` with an empty body** when it is throttling. Every shape, `User-Agent` and transport answered `406` for several minutes, then `200` again with nothing changed on this side. `raise_for_status` classified it as a generic failure — indistinguishable from a bug. | Live; `curl` and `httpx` both `406`, then both `200`. |
| **Springer** | `p = min(limit, 50)` against an endpoint whose documented Basic-plan maximum is **20**; the over-limit request is answered `403`. | Live: `p=20` → 200 with 20 records; `p=50` → **403**. |
| **Springer (second)** | Arabic input → **`404`**. Not zero results: a malformed request. | Live, 5/5 Arabic queries. |
| **Springer (third)** | It returned 10 records for every English query and Eulen **kept none** — the records carry no abstract, and `_as_candidate` requires one. | Probe: `total=10, ret=10, keep=0`. |
| **DOAJ (second)** | Exceeding its documented 2 requests/second earns a **`403`** that outlasts a plausible cooldown — an unpaced probe of thirty requests was still being refused an hour later. `403` was classified as `ProviderRejectedError`, i.e. as an authentication fault nobody could act on. | Live: 30 unpaced requests, then `403` on every request for >1 hour. |
| **The rung** | No provider sets `ExternalCandidate.score`, so the pre-rerank order was `(-credibility_boost, str(chunk_id))` — credibility, then **a UUID**. With `retrieval_reranker_model` unset, that was the only ordering the rung had. | `materialise.py` default `score=0.0`; every provider omits it. |
| **The rung (second)** | Every provider ran on every turn, so an Arabic question spent round trips on three providers that answered it with a `404`, a `406`, and an arbitrary slice of everything. | Probe matrix, by language. |

## 2. Exact changes

**New modules.** `query.py` — deterministic bilingual analysis (normalisation, function words,
question scaffolding, content terms, adjacency phrases, a bounded relaxation ladder).
`plans.py` — the per-language routing table and the ladder helpers. `fusion.py` — reciprocal rank
fusion, which is also the deduplication.

**Per-provider query strategy, each rendering the same analysis into its own syntax:**

| Provider | Strategy chosen, and why |
|---|---|
| **OpenAlex** | Boolean `search=` with quoted phrases; **no mandatory language filter on the broad rung** but kept on the narrow one, because at fixed depth the filter raises the Arabic share of the page; two-rung budget (`strict`, `broad`) so a call is spent on precision first and reach second; `select=` for the fields read; `per-page` raised to the documented maximum. |
| **DOAJ** | Explicitly fielded Boolean over `title`/`abstract` with every operator written out — the documented default operator is *commented out* of DOAJ's live page, so relying on it relies on something the vendor no longer states. The journal-language filter is gone. |
| **Crossref** | `query.bibliographic`, its documented field for a citation-like query. No Boolean: Crossref documents none for it, so the ladder is expressed as different term sets. |
| **PubMed** | Content terms with quoted phrases; `tool` and `email` on both calls; `retmax` raised to the rung's own candidate limit; Arabic routed out unless translated. |
| **arXiv** | Explicit `all:` prefixes joined by explicit operators; Arabic routed out — a provider costing three seconds per call is not free to "fall through". |
| **Springer** | Quoted Boolean `q`; `p` capped at the documented 20. |

**Ordering.** `fusion.fuse` sums `weight / (k + rank)` over each provider's own returned order,
`k = 60`. Rank position is the only claim the six vendors make in the same units — two publish
no score at all and the two that do are not on a common scale — so rank is what is fused. It is
also the deduplication: a work returned by three providers is one work three systems agreed on,
which is what stops the rung rewarding duplicate retrieval as independent evidence.

**Reranker.** `retrieval_reranker_model` now defaults to `BAAI/bge-reranker-v2-m3` — multilingual,
because an English-only cross-encoder scoring Arabic pairs is worse than the UUID order it would
replace, since it would look like a ranking. A new `retrieval_rerank_candidates = 40` bounds
what the cross-encoder sees, cut from the *fused* order.

**Transport.** `406` is now classified as rate limiting rather than as a generic failure.
`403` deliberately is not, even though DOAJ uses it, because it is also what a revoked key
produces — DOAJ's case is fixed where it belongs, by pacing that provider to its published rate.

**Pacing**, all from vendor documentation or the vendor's own response headers:

| Provider | Before | After | Source |
|---|---|---|---|
| DOAJ | 1.0 / burst 2 | **2.0 / burst 5** | DOAJ API FAQ |
| PubMed | 3.0 always | **3.0 keyless, 10.0 keyed** | E-utilities guidelines; `X-RateLimit-Limit` 3 vs 10 |
| Crossref | 1.0 | 1.0 (documented polite-pool figure is 3.0, kept conservative) | `x-rate-limit-limit: 3` |
| OpenAlex | 1.0 / 900 daily | unchanged | `X-RateLimit-Limit: 10000` credits, 10 per search |
| arXiv / Springer | unchanged | unchanged | 1 per 3 s; 100/min, 500/day |

## 3. Credentials and quotas — findings

- **OpenAlex.** A key is mandatory and metered. Verified from the response's own headers:
  `X-RateLimit-Limit: 10000` credits/day = **1,000 `search=` calls**, 10 credits each,
  `X-RateLimit-Cost-USD: 0.001`. Keyless is a tenth of that (`1000` credits = 100 searches).
  The supplied key works. **No action required.**
- **PubMed / NCBI.** `X-RateLimit-Limit` is **3** keyless and **10** with the supplied key — the
  key works and doubles-to-triples the usable rate. **One Founder action remains:** NCBI's policy
  requires the `tool` and `email` values to be *registered* with them
  (`eutilities@ncbi.nlm.nih.gov`), not merely sent. The code now sends them; the registration is
  not something this repository can do.
- **Springer Nature.** Of the two supplied keys, only the **Open Access** key authenticates
  against `/openaccess/json`; the Meta key answers **401** there. The open-access key is the one
  wired, because that is the endpoint the licence boundary requires. Basic plan: 100/min, 500/day.
- **DOAJ.** No key needed; public read routes need none. It does enforce its rate limit.
- **arXiv.** No key, no account, and the documented 3-second delay is the whole contract.

## 4. Before/after

`tools/free_stack_retrieval.py`, 100 queries, `LIMIT = 10`, both arms keyed identically, blind
pooled grading by the production model, `relevant = grade >= 2`.

| | before | after | paired difference | 95 % CI |
|---|---|---|---|---|
| **Arabic** | 0.172 | **0.289** | **+0.116** | **[+0.030, +0.211]** |
| **English** | 0.240 | **0.358** | **+0.118** | **[+0.037, +0.200]** |

Both intervals exclude zero: the change is material in both languages on the pre-registered rule.
n = 50 per language, 10,000-resample percentile bootstrap, seed 20260919.

**Reachability, which is the mechanism.** Mean distinct works returned per Arabic query rose
**5.78 → 8.50**, and the number of Arabic queries returning fewer than five works fell from 22 to
4. That is the query-construction fix showing up before anything is graded.

**A caveat about the denominator, disclosed rather than buried.** Item 6 divided precision by the
works an arm *returned*; an earlier version of this harness divided by the fixed depth of 10. The
two disagree for an arm that does not fill ten slots, and the Arabic `before` arm averages 5.78 —
so under the fixed denominator the Arabic difference is **+0.046, CI [−0.012, +0.104]**, which
*includes* zero. Both are in `eval/launch/free_stack_retrieval.json`'s recomputation record. The
registered rule is the returned denominator, which is what the table above reports, and the
harness now computes that rule; the disagreement is stated because a reader is entitled to know
that the Arabic claim depends on which denominator is used.

## 5. Why the levels are not directly comparable to 0.158 / 0.071

The **paired difference** is comparable — same queries, same grader, same identity rule, one
variable. The **levels** are not, for three reasons, all of which understate or shift them:

1. The `before` arm here is the stack **with the supplied keys**, which includes an OpenAlex that
   the 2026-09-18 machine could not call at all and a Springer it did not have. Its Arabic
   baseline is therefore higher than 0.071 (0.172) because it is a better-equipped stack.
2. Item 6's Arabic figures had **no OpenAlex-inclusive baseline**; this one does.
3. The arms are the same six vendors, not the same architecture: the `after` arm uses fusion and
   the routing table, which item 6's arms had no equivalent of.

The honest reading is: **the published 0.071 was produced by a stack where OpenAlex returned zero
for every Arabic query and PMC returned an arbitrary 2.4-million-record slice, and both of those
are now fixed and measured.** Whether the resulting stack is "good" is a different question this
measurement does not answer.

## 6. Limitations

1. **No held-out split** — a founder decision, recorded in the pre-registration. Every number is
   a tuning number. The compensation is that every change is justified by vendor documentation or
   by a measured mechanism, never by a score, and the implementation was frozen before the run.
2. **The `after` arm is understated, deliberately.** No translation was supplied, so
   `plans.ARABIC` consulted only the two Arabic-capable surfaces. Four providers are reachable for
   an Arabic question through the router's terms and were not exercised.
3. **DOAJ served `403` throughout.** Provoked by this work's own unpaced probe. Both arms lose it
   equally so the comparison holds, but the Arabic `after` arm is effectively **OpenAlex alone**,
   which is why it returns 8.5 of a possible 10 works.
4. **The Arabic grader is inherited as validated, not re-validated.** Item 6 validated this exact
   grader and prompt at 0.85 binary agreement against a 0.70 floor. Nothing about the grader
   changed.
5. **The reranker is configured but not measured.** The default is set and the pre-rerank
   truncation exists; the cross-encoder's latency and its effect on ranking were not measured
   inside the descent budget. That is a named follow-up, not a claim.
6. **The router's term expansion is implemented but exercised only through its fallback**, since
   the measurement supplied no translations.
7. Queries are authored, not sampled from traffic — bounds external validity, not internal.

## 7. Tests

`uv run pytest tests/eulen/knowledge/external` — **428 passed**. Added or extended, all against a
mocked transport and asserting the exact wire shape:

- **Query analysis**: Arabic diacritics, tatweel and letter-variant normalisation; realistic
  Arabic interrogatives reduced to concept terms; term and phrase bounds; ladder order and
  determinism; malformed input — empty, whitespace, punctuation-only (`؟؟؟` no longer survives as
  a term), over-long blobs, all-function-word questions.
- **Per provider**: OpenAlex's query is a Boolean expression over the content terms and not the
  sentence, and the broad rung omits `language:ar`; DOAJ's path names `title:`/`abstract:` with an
  explicit operator and is fully percent-encoded; Crossref sends `query.bibliographic` and **not**
  a bare `query`; PubMed sends `tool` and `email` on both utilities; arXiv's `search_query` is a
  fielded Boolean; Springer never asks for a page larger than 20.
- **Fusion and plans**: rank-sum arithmetic, determinism, a work from three providers outranking
  the same work from one, and the routing table's selection rules.
- `ruff check`, `ruff format --check` and `mypy --strict` are clean across `eulen/`, `config/`,
  `tools/` and `tests/` (270 + 194 files).

## 8. Evidence

| Artifact | What it holds |
|---|---|
| `eval/papers/FREE_STACK_PREREGISTRATION.md` | Metrics, decision rule, power, limitations and every deviation — written before the graded scores existed |
| `eval/papers/free-stack-probes.json` | Per-provider mechanism matrix: shipping shape vs candidate shapes, the vendor's own totals, and the PMC degeneracy reference |
| `eval/papers/free-stack-raw-v1.jsonl` | Both arms' discoveries per query |
| `eval/papers/free-stack-grades-v1.jsonl` | Every `(query, work)` grade |
| `eval/launch/free_stack_retrieval.json` | The report: per-language precision, the paired intervals, per-query detail |
| `tools/free_stack_probe.py` | Rebuilds the mechanism evidence |
| `tools/free_stack_retrieval.py` | Rebuilds the measurement, `discover` → `grade` → `report` |

## 9. Where this still falls short of the brief

Stated plainly rather than left to be discovered:

- **The reranker is configured but unmeasured** (§6.5). The brief asked for latency p50/p90/p95
  for it; that is not in this report.
- **The LLM translation path is implemented but not exercised end-to-end.** The router emits
  `retrieval_terms` and `retrieval_phrases`; the measurement ran with them empty, so the Arabic
  route that would use them is covered by unit tests and not by a retrieval measurement.
- **`unique contribution per provider` is not computed.** The routing table and fusion make it
  measurable — the arms are per-query and per-provider in the raw file — but the ablation
  (`S1-noexp`, `S1-nofusion`) that would attribute the gain between query construction and fusion
  was not run.
- **nDCG was not computed.** Precision and its paired interval are reported; the brief asked for a
  ranking-sensitive metric too.
- **No page/rung-level measurement of the fusion weights.** They are declared priors, as the
  pre-registration says, and were not swept — deliberately, since sweeping them against these 100
  queries is the overfitting the brief warns about.
