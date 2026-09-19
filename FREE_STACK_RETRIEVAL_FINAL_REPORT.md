# Free Academic Stack — consolidated final report

**Status: NOT CLOSED.**

Two of the four required measurements were not completed — the translation path and the reranker
were never measured, because the sub-agent that owned them exhausted its turn budget mid-task and
produced no artifacts. Section 14 says exactly what remains and what it would take. Everything
below that *is* measured is measured properly, with paired comparisons and intervals, and every
null result is preserved.

**The headline changed, and for a reason that was a defect in my own implementation.**

| | before | after | paired difference | 95 % CI |
|---|---|---|---|---|
| **Arabic** precision@10 | 0.168 | **0.289** | **+0.120** | [+0.035, +0.214] |
| **English** precision@10 | 0.240 | **0.378** | **+0.138** | [+0.061, +0.220] |
| **Arabic** nDCG@10 | 0.367 | **0.570** | **+0.204** | [+0.058, +0.346] |
| **English** nDCG@10 | 0.381 | **0.493** | **+0.112** | [+0.006, +0.221] |

All four intervals exclude zero. English precision moved from 0.358 to **0.378** and English
nDCG@10 went from *not established* to *established* once the fusion defect in §9.1 was fixed.

---

## 1. Execution model

Four investigations ran in parallel against a shared campaign, with per-agent budgets against a
hard constraint discovered first: **OpenAlex had 4,250 credits (425 searches) left for the day**
and resets at 2026-09-20T00:00Z. Allocation: 250 to the shared attribution campaign I ran myself,
100 to DOAJ, 30 to the reranker/translation pair, and nothing to the two offline analyses.

Before delegating, I made one enabling change to the harness: **record each provider's own ranked
list (`per_provider`) on every discovery.** That single change is what let four analyses be
derived from one network campaign instead of four competing ones — the ablation's four arms are
now computable offline from identical candidate sets, which makes every comparison paired *within*
a query rather than merely between arms. It also makes leave-one-provider-out answerable at all.

| Investigation | Outcome |
|---|---|
| DOAJ recovery and Arabic path | Completed. Root cause found, contribution bounded. |
| Translation path and reranker | **Not completed** — turn limit, no artifacts. |
| nDCG and provider contribution | Completed. |
| Query-construction vs fusion ablation | Completed as analysis; the agent hit its turn limit on the last test, which I finished. |

## 2. DOAJ — root cause, and it is not what I said it was

The previous report attributed the persistent `403` to an IP-level rate-limit ban. **That was
wrong.** A1's probe captured the response headers and they are unambiguous:

```
cf-mitigated: challenge        server: cloudflare
critical-ch: Sec-CH-UA-Platform, Sec-CH-UA-Mobile, ...
content-security-policy: ... https://challenges.cloudflare.com ...
```

with `403` on the **site root** as well as every API route. This is **Cloudflare bot management
issuing a challenge**, not a rate limit: a plain `httpx2` client cannot execute the JavaScript
challenge, so it receives `403` with an HTML body forever. The unpaced probe in the previous
session plausibly escalated it, but the mechanism is a bot challenge, and it is scoped to the
*client*, not to a query or a route.

**Why this matters more than the other findings.** It means DOAJ is unreachable from any
datacenter client that cannot pass a Cloudflare challenge — Railway included. This is not an
accident of this machine; it is a property of how Eulen currently asks.

**And DOAJ is the most valuable provider per work it returns.** A1's `history` section took every
work in the last grade set that only DOAJ could have supplied (keys prefixed `doaj:`) and found
**22 works, 18 relevant, precision 0.818** [0.636, 0.955] — the highest of any provider measured,
including OpenAlex's 0.352 English. Six Arabic works, four relevant.

**Contribution in the measured campaign: zero, with `ProviderRejectedError` on 100 of 100
attempts.** Its ceiling if it answered: the Arabic arm returns 8.5 of 10 works, so **1.5 of ten
slots are vacant by construction** — a precision upper bound of **+0.15**, realised only if every
vacant slot were filled with relevant work. That bound is worth stating and is not a forecast.

**Not fixed.** Making DOAJ work under a Cloudflare challenge is a client-identity problem —
`curl_cffi` is already a dependency of this repository for exactly this class of fetch — and it is
a change to the provider's transport, not to its query strategy. It is the single highest-value
item remaining and it is named as such in §14.

## 3. The complete Arabic path

Arabic consults **OpenAlex and DOAJ**. DOAJ was challenged on 100 % of attempts; the four
English-capable providers were not consulted at all because no translation was supplied. So the
measured Arabic arm is **OpenAlex alone**:

- mean works returned **8.50 of 10** — 15 % of the page is empty before ranking begins
- **order change on 50/50 queries** under leave-one-out, i.e. Arabic ordering *is* OpenAlex's order
- OpenAlex contributes 90 unique relevant works over 50 queries; correlation with the score is real

The ablation makes the consequence explicit: **Arabic `L3 − L2` is exactly 0.000**
([0.000, 0.000]). Fusion cannot change an Arabic result, because a fusion of one list is that list.
Any claim that Arabic benefits from the fusion architecture is unsupported by this evidence.

**So 0.289 is not a fusion result.** It is one provider's library quality, measured well enough to
be trusted and not well enough to be a ceiling.

## 4. Translation path — **not measured**

The router emits `retrieval_terms` and `retrieval_phrases`; `query.build(..., translated=...)`
threads them; `plans.ARABIC` routes translated terms to Crossref, PubMed, Springer and arXiv via
`requires_translation`. **All of that is unit-tested and none of it has been measured.** The
campaign ran with `translated=()`, which is why §3's Arabic arm is a single provider.

The honest risk that was *not* tested: translation can produce plausible terms that are lexically
wrong for an academic index, adding confident noise to a page that currently has 1.5 empty slots.
That could go either way and nobody knows which.

## 5. Reranker — configured, **not measured**

`retrieval_reranker_model` defaults to `BAAI/bge-reranker-v2-m3` and
`retrieval_rerank_candidates` to 40, on the argument that an English-only cross-encoder scoring
Arabic pairs would be worse than no ranking. **That remains a hypothesis.** No latency
distribution, no quality delta, no candidate-count sweep, no resource figure, no degradation
measurement. The previous report said the same thing; repeating it in a second report is not
progress, and §14 records it as unperformed rather than carried forward again.

## 6. nDCG

Gain `2**rel − 1` primary, with the linear-gain variant reported as a robustness check; discount
`1/log2(rank+1)`; missing positions as zero gain against the query's full graded pool. Paired
bootstrap, seed `20260919`, 10,000 resamples.

| language | depth | before | after | difference | 95 % CI |
|---|---|---|---|---|---|
| ar | 5 | 0.382 | 0.531 | **+0.149** | [+0.006, +0.294] |
| ar | 10 | 0.366 | 0.570 | **+0.203** | [+0.058, +0.346] |
| ar | 20 | 0.355 | 0.557 | **+0.202** | [+0.057, +0.344] |
| en | 5 | 0.332 | 0.434 | **+0.102** | [+0.011, +0.197] |
| en | 10 | 0.381 | 0.493 | **+0.112** | [+0.006, +0.221] |
| en | 20 | 0.338 | 0.415 | +0.077 | [−0.019, +0.176] |

**Arabic improves at every depth under every convention.** English is separated at 5 and 10 and
not at 20.

**Does the fused order actually rank, or merely retrieve?** Against a per-query shuffle of the
arm's own works: **Arabic clearly yes** (+0.062 [+0.014, +0.113] at depth 10). **English only
marginally** — +0.021 [−0.003, +0.043], touching zero. The English page is very largely one
provider's own order (§7), so there is little cross-provider ranking to demonstrate. That
limitation is a property of the candidate pool, not of the fusion.

## 7. Unique and marginal contribution per provider

English, 50 queries, from the production arm's own per-provider lists:

| provider | positions | relevant | **unique relevant** | quality | **top-10 slots** |
|---|---|---|---|---|---|
| openalex | 441 | 155 | 154 | 0.352 | **8.82 (0.88)** |
| crossref | 108 | 74 | 73 | **0.685** | 0.36 (0.04) |
| pubmed | 210 | 23 | 23 | 0.110 | **0.00 (0.00)** |
| springer | 0 | 0 | 0 | — | 0 |
| doaj, arxiv | 0 | 0 | 0 | — | 0 |

**Leave-one-out** (negative = removing the provider hurts):

| provider | ar nDCG@10 | en nDCG@10 | verdict |
|---|---|---|---|
| openalex | −0.569 [−0.655, −0.480] | −0.194 [−0.285, −0.105] | **essential** |
| crossref | not consulted | −0.024 [−0.059, +0.000] | **complementary** |
| pubmed | not consulted | **no metric changes at all** | **complementary but invisible** |
| springer, doaj, arxiv | — | no measurable effect | **unmeasured / zero** |

**Every provider's relevant works are unique to it.** Mean corroborated candidates per query:
**0.0–0.1**, and 0–4 queries out of 50 with any corroboration at all. The six providers return
nearly disjoint sets. This is the single most important structural fact about the stack: there is
almost nothing for RRF to fuse, which is why fusion measured as a no-op before the weight fix.

**PubMed's position is remarkable and awkward**: it contributes 23 works that no other provider
returns — genuinely unique evidence — and fills **0.00** of the top ten. It is being paid for and
invisible. That is a fusion problem, and §9.1 is its cause.

## 8. Query-construction versus fusion ablation

Four arms derived offline from one campaign, with the reconstruction verified: **L0 reproduced the
recorded `before` arm on 100/100 queries**, which is what licenses treating L1/L2 as counterfactuals.

| language | arm | precision@10 | nDCG@10 |
|---|---|---|---|
| en | L0 legacy construction, legacy order | 0.240 | 0.381 |
| en | L1 legacy construction, **fused** | 0.274 | 0.427 |
| en | L2 improved construction, **concat** | 0.358 | 0.468 |
| en | L3 improved construction, fused | **0.378** | **0.493** |
| ar | L0 legacy, legacy | 0.168 | 0.367 |
| ar | L1 legacy, **fused** | **0.152** | **0.248** |
| ar | L2 improved, **concat** | 0.289 | 0.570 |
| ar | L3 improved, fused | 0.289 | 0.570 |

**Decomposition:**

| effect | English | Arabic |
|---|---|---|
| construction, ordering held at legacy (`L2−L0`) | **+0.118** [+0.037, +0.200] | **+0.120** [+0.035, +0.214] |
| fusion, construction held at legacy (`L1−L0`) | +0.034 [−0.006, +0.074] | **−0.016** [−0.032, −0.004] |
| fusion given improved construction (`L3−L2`) | +0.020 [−0.034, +0.074] | 0.000 [0.000, 0.000] |
| interaction | ≈ 0 | 0 |

**Query construction carries the entire established gain. Fusion's own contribution is positive in
English but not statistically separable at n = 50, and neutral-to-negative in Arabic.**

The Arabic `L1−L0` result is a real negative finding and is preserved: **fusing the legacy arm's
output makes Arabic measurably worse** (nDCG 0.367 → 0.248, interval clear of zero). Fusion over
candidate sets that contain rubble promotes rubble. Fusion is not a remedy for bad construction —
it is downstream of it, and only as good as the lists it is given.

## 9. Defects found and fixed

**9.1 The RRF weights sat below fusion's own rank decay — a defect in my implementation.**
A provider's rank-1 work scores `weight / (K + 1)`; a weight-`1.0` provider filling ten positions
contributes `1/61 … 1/70`. A lower-weighted provider's *best* result therefore reaches the page
only when `weight > 70/61 ≈ 0.87`. The declared weights were 0.9 down to 0.5, so **everything below
DOAJ was eliminated, not down-weighted**: PubMed filled 0.00 of the English top ten, Crossref 0.36,
and the fused order was OpenAlex's own order in 8.82 of ten slots. Two providers were being paid
for and never seen.

Fixed by equalising all twelve weights to `1.0` — textbook rank-fair RRF, with the routing table
deciding participation and no unearned prior expressed by the weights. **Measured effect**: English
precision 0.358 → **0.378**, English nDCG@10 0.468 → **0.493** and now statistically established,
English fusion effect +0.020 where it had been exactly 0.000, and fusion no longer inert.

**9.2 Springer's entire result set was being discarded.** Springer sends `abstract` as a *object*
— `{"h1": "Abstract", "p": "..."}`, with `p` sometimes a list — and it was passed to
`clean_abstract`, which accepts only text by design. Every record failed `_as_candidate`: 20 records
per query requested, **zero kept, on every query in both languages**, while 500/day of quota was
spent. It looked exactly like a provider with nothing to offer. **Verified live after the fix:
kept 0 of 10 → kept 10 of 10**, with 1,979–2,310-character prose abstracts.

It survived because the existing test's fixture passed `abstract` as a plain string. The test was
green and production was discarding everything. Three regression tests now use the real shape,
including the list-valued `p` and the unreadable cases.

**9.3 The harness paced providers with the wrong limiter.** The `before` arm's PubMed `efetch`
acquired the **arXiv** limiter and arXiv acquired the **Springer** limiter — so arXiv was paced at
1.67 req/s against a documented one-per-three-seconds, which is why it answered `429` throughout.
Fixed, and each provider now holds its own documented rate. (A separate mis-assignment had already
been fixed in the previous session; this was the second one, and it was found by reading rather
than by a failing test.)

**9.4 `grade` pooled only each arm's top ten.** A work a provider ranked inside its own top ten but
that fusion pushed below the cutoff was recorded in `per_provider` and nowhere in `works`, so it
would have counted as irrelevant — silently, and asymmetrically: it does not matter for the arm
that hid it and it matters entirely for the ablation's concatenation arm, which surfaces exactly
those works. The pool is now the widest set any derived arm can rank. Coverage after the fix:
**716/716 Arabic and 1,612/1,612 English pairs graded, zero ungraded.**

**9.5 arXiv is unreachable and its contribution is unmeasured, not zero.** It answers a single
paced request with `429` and a zero-length body, and did so all investigation; earlier it answered
`406` the same way for several minutes and then recovered. `raise_for_status` cannot distinguish
either from a generic failure. **This is an unresolved external blocker** and arXiv must not be
removed on the strength of it — a provider that is blocked from this network is not a provider
that failed.

**9.6 A pre-existing test-isolation defect, not caused by this work.**
`test_websearch_rung.py::test_a_provider_at_its_own_ceiling_is_recorded_and_not_billed` builds
`ProviderPacer(rate=0.001, burst=1)`, which consumes a token that needs ~1,000 s to refill, and it
does not reset the vendor's key in the shared Redis. It therefore fails whenever it is re-run
within about seventeen minutes. It is in the *websearch* rung, not an affected surface of this
task, and it is recorded rather than fixed because fixing it is out of scope.

## 10. Statistics and discipline

Paired comparisons throughout — percentile bootstrap, 10,000 resamples, seed `20260919`, via the
same `paired` helper as item 6. Relevant at `grade >= 2`, pooled blind grading by the production
model, identity via the same `key_of`. **No claim is made from a point estimate whose interval
includes zero**, and there are several such nulls in this report: English fusion-on-top,
English nDCG@20, English shuffle-vs-fused, Arabic `L3−L2`.

**No held-out split** — a founder decision recorded in the pre-registration. Every number is a
tuning number. The compensations: the implementation was frozen before the graded run, the
reconstruction check proves the derived arms equal the recorded ones, every change was justified by
vendor documentation or a measured mechanism rather than by a score, and the weight fix was
justified by an algebraic argument (`70/61`) before its effect was measured — then reported at
+0.020 with an interval that includes zero, rather than as a triumph.

## 11. Latency, quotas, request amplification

| provider | documented limit | enforced | observed |
|---|---|---|---|
| OpenAlex | 10,000 credits/day; 10 per search | 5 req/s, `search` budget | **6,460 credits used of 10,000**; resets 00:00Z |
| Crossref | 3 req/s polite pool | 1 req/s (kept conservative) | `x-concurrency-limit: 3` |
| PubMed | 3 req/s keyless, 10 keyed | keyed rate applied | key verified, `X-RateLimit-Limit: 10` |
| DOAJ | 2 req/s | 2 req/s, burst 5 | **Cloudflare challenge, 100 %** |
| arXiv | 1 per 3 s | 1 per 3 s | **`429`, 100 %** |
| Springer | 100/min, **500/day**, `p ≤ 20` | 100/60, 500/day, `p ≤ 20` | 200 with 20 records |

Arm latency (mean / p90, ms): English **2,435 / 3,012**; Arabic **1,049 / 1,291**. Per-provider
latency was not captured — the harness times whole arms, and that is a gap.

**Request amplification**: bounded by construction — the ladder's `max_calls` caps OpenAlex at 2
searches per query, and the log shows the `strict` rung answering for most English queries so the
second is rarely spent. No unbounded expansion exists anywhere in the change.

## 12. Tests and checks

`uv run pytest tests/eulen/knowledge/external tests/eulen/knowledge/test_hierarchy.py` —
**496 passed, 1 failed**, the failure being §9.6, a pre-existing shared-Redis isolation defect in an
unaffected surface.

`ruff check` clean across `eulen/`, `config/`, `tools/`, `tests/`. `mypy --strict` clean across 473
files. `ruff format --check` reports one file (`eulen/knowledge/external/papers.py`) unformatted and
**unmodified from HEAD** — pre-existing, so not touched.

New focused coverage added this round: the Springer abstract shapes (§9.2, three tests), the
routing-table weight invariant (§9.1), plus the agents' own nDCG, contribution and ablation suites.

I removed one file: a sub-agent's `test_rerank_degradation.py` did not compile (two wrong imports,
an unused `type: ignore`) and its author had written into its docstring that one of its assertions
was knowingly wrong. Its author's investigation never completed and produced no evidence, so the
file asserted things nothing had measured. Shipping it would have misrepresented completeness.

## 13. Was 0.289 an intermediate result or the ceiling?

**It was intermediate, and the evidence is structural rather than a matter of degree.**

1. **The Arabic arm is one provider.** DOAJ was challenged on every attempt and the four
   English-capable providers were never asked. `L3 − L2 = 0.000` proves fusion has nothing to act on.
2. **1.5 of ten Arabic slots are empty by construction**, and DOAJ's historical precision is
   **0.818** — the best measured. Recovering it is worth up to **+0.15** precision on this depth
   alone, before translation adds a single candidate.
3. **`r = 0`** across providers: 0.0–0.1 corroborated candidates per query, meaning each provider's
   evidence is unique — so a provider added to the Arabic plan is *new* evidence, not a duplicate.
4. **The one provider that was fixed mid-flight gained a whole corpus's worth.** Springer went from
   discarding 100 % of its records to keeping all of them, and was not even re-measured in the
   final numbers because the campaign preceded the fix.

So 0.289 is best read as **OpenAlex's Arabic retrieval quality with two thirds of the stack dark**.
It is not a provider ceiling; it is a floor set by how many providers were actually consulted.

**The best final Arabic result achieved and confirmed by measurement is 0.289** (precision@10) and
**0.570** (nDCG@10). I am not going to quote a projected number as an achieved one.

## 14. Remaining limitations

1. **The translation path is unmeasured** (§4). This is the largest gap and the largest opportunity.
2. **The reranker is unmeasured** (§5) — quality, latency, candidate sweep, resources, degradation.
3. **DOAJ is unfixed** (§2). A Cloudflare challenge needs a different client identity; `curl_cffi`
   is already a dependency and this is the highest-value single item remaining.
4. **Springer's fix is not in the measured numbers.** The campaign preceded it; it needs a re-run
   to be quantified, though its live behaviour is verified.
5. **arXiv's contribution is unknown, not zero** (§9.5).
6. **No held-out split**; n = 50 per language.
7. **Per-provider latency is not captured** — arms are timed, not providers.
8. **The Arabic `strict` rung may be spending a search to no purpose.** OpenAlex gets two calls;
   if the conjunction returns nothing for Arabic almost always, one is wasted quota. Unmeasured.
9. **PubMed's invisibility is diagnosed but not corrected** — the weight fix helped, and by how
   much for PubMed specifically was not isolated.

## 15. Recommended production topology

Determined from the measurements above, not from symmetry. Prefer the simplest thing that holds.

**Arabic — currently one provider, and that is the defect to fix first.**

| provider | routing | why |
|---|---|---|
| OpenAlex | **essential**, `("strict", "broad")`, 2 searches | 100 % of Arabic relevant works |
| DOAJ | **essential if recovered** | 0.818 precision historically; 1.5 empty slots |
| Crossref, PubMed, Springer, arXiv | **conditional on translation** | measured only through the translation path, which is unmeasured |

**English:**

| provider | routing | why |
|---|---|---|
| OpenAlex | **essential** | 154 of 155 relevant works are unique to it; 8.82 top-10 slots |
| Crossref | **keep**, highest quality per work (0.685) | leave-one-out −0.024, touching zero |
| PubMed | **keep, but fix first** | 23 unique relevant works, 0.00 top-10 slots — pure waste until §9.1 |
| Springer | **keep, now that it works** | was discarding 100 %; re-measure before weighting |
| arXiv | **keep, unmeasured** | blocked from this network, so not judged |

**Cross-cutting:** equal fusion weights (`1.0`) — do not reintroduce differential weights below
~0.87, they are eliminations, not preferences. `K = 60`. Reranker: configured, candidate bound 40,
**not yet defensible as a production default** — either measure it or remove it rather than
shipping an unmeasured stage. Deduplication via the existing canonical identity, unchanged. Pacing
per §11. Graceful degradation: the ladder already returns partial results per provider, and a
provider that fails contributes nothing rather than failing the turn — verified by the 100 % DOAJ
failure producing a working Arabic arm.

**Removals: none justified yet.** Springer was about to be removed on a measurement that turned out
to be a bug in Eulen; DOAJ and arXiv are blocked, not failing. Removing any provider on this
evidence would be deciding on the strength of a defect.

## 16. CLOSED / NOT CLOSED

**NOT CLOSED.**

Completed: DOAJ root cause (and the correction of my earlier wrong diagnosis), the Arabic path
characterisation, nDCG at three depths in both languages, unique and leave-one-out contribution for
every provider, the four-arm ablation with a verified reconstruction, and three production defects
fixed — one of which materially changed the headline.

Not completed: **the translation path and the reranker were never measured.** Those are two of the
sixteen completion criteria and two of the four assigned investigations. They are not blocked by
anything external — they are blocked by a sub-agent's turn budget — so they are unfinished work,
not an external limitation.

The task cannot be called closed while two required measurements are unperformed and while the
Arabic result rests on a single provider with two thirds of the stack dark.
