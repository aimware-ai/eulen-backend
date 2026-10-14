# Deep Research independent validation protocol

Status: preparation. On 2026-10-14 the user confirmed that acceptance questions must remain human-authored and that generated cases may be used only for development. No held-out corpus, independent labels, provider workload result or safety acceptance is claimed by this document. `eval/stop/v1` and every previous stop-calibration case are development data and cannot enter this validation set.

## Freeze and isolate

Before collection, commit a registration identifying the sampling frame, population, domain/language weights, case-family rules, model identifiers, provider settings, stopping code SHA, thresholds, baselines, scoring rubrics, sample size and spending cap. A changed policy requires a new untouched confirmation set; results already inspected remain development evidence. Run the frozen lexical, semantic and hybrid candidates on development cases only and select the production candidate before opening validation outcomes.

Use independently authored study/research questions sampled before finding answer sources. Cover factual synthesis, comparison, mechanisms, conflicting evidence, limitations, chronology, numerical reconciliation, negative findings and questions requiring an explicit “insufficient evidence” answer. Include both Arabic-original and English-original questions across the stated academic sampling frame. Do not manufacture independent trials by translating or permuting the same question. Declare the sampling frame and its limits; an academic benchmark cannot prove all production traffic is represented.

Hold out questions, concept families, authorship templates and source documents from calibration. Record source provenance, content digests and family identifiers. Review semantic near-duplicates and cross-language equivalence independently; exact hash disjointness alone cannot establish isolation. Register all selected cases before scoring, including hard or unanswerable cases. Collection or adjudication failures remain visible and prevent acceptance rather than silently shrinking the denominator.

## Blind independent labels

Reviewers receive the question and source text in randomized order, without retrieval rank, chosen policy, threshold, development labels, stop round, expected answer or another reviewer's opinion. First derive the necessary answer clauses from the question. Then annotate supporting and contradicting spans, alternatives, evidence strength, independence, agreement, unresolved conflicts and completeness. Source counts and cosine similarity are not sufficiency labels. Deduplicated copies and two passages of the same work cannot establish independent agreement.

Two independent reviewers score each case. Resolve disagreements through a separately recorded adjudication, with span-level reasons and retained original verdicts. Never union the original curated source into a label automatically. Freeze adjudicated clauses and alternative supporting sources before exposing stopping outcomes. The user selected two blinded independent model judges and a separate third model adjudicator on 2026-10-14. Use different model families, conceal each initial judge's verdict from the other, and preserve both before adjudication. Model-only review must be identified as such and cannot claim human validity. For answer judging, conceal arm and stopping status and randomize paired answer order.

## Sampling and statistical claims

The safety event is a saturation decision that ends research while adjudicated necessary evidence remains missing, contradictory or insufficient. Score missing facets and premature synthesis even when the evidence contains many topically relevant sources. Separately report insufficient final answers caused by batch/search/credit limits; these are not successful safe stopping.

Cluster shared questions, translations, source families, templates, retries and arrival variants. A cluster fails if any prespecified dependent run fails. The inference unit is an independently sampled cluster; repeat runs do not increase the sample size. Audit the proposed independence before computing bounds. `tools.stop_safety` computes one-sided exact Clopper–Pearson bounds and Bonferroni-adjusted simultaneous bounds for Arabic and English. This calculation assumes the registered independent sampling and valid labels; it cannot prove them.

With zero failures, 1,197 independent units are needed for a marginal one-sided 95% bound at 0.25%, and 1,474 per language for a simultaneous 95% Arabic/English claim. These are minimum zero-failure counts, not a promise to pass. Fix the confirmation sample size in advance and do not repeatedly inspect the bound and stop when it passes. If failures make the registered bound fail, report failure and improve on development data before collecting a new confirmation set. Report both the all-cluster bound and the conditional-on-stopping bound. No or negligible useful stopping is an efficiency failure, even if the unconditional error bound is small.

References: [SciPy exact binomial interval](https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats.binomtest.html), [NIST exact binomial limits](https://itl.nist.gov/div898/software/dataplot/refman2/auxillar/exacbino.htm).

## Real provider workload and paired baseline

Use the actual production research loop, retrieval hierarchy, admission, metering, synthesis and cancellation behavior. The baseline uses identical settings and research ceilings with early stopping disabled solely for comparison. The candidate retains useful stopping. Randomize/interleave paired execution to reduce provider load and cache-order bias; save ordering and seeds. Run complex evaluation and integration work exclusively in scoped GitHub Actions.

Persist raw requests after secret redaction, evidence shown by round, model/served-model identifiers, provider request IDs, returned input/cached-input/output usage, embedding usage, retries, failures, queue time and end-to-end wall-clock timestamps. Price measured usage using the effective catalog version and retain provider price evidence. If usage or billing evidence is missing, mark that cost unverified; do not replace it with character estimates. Distinguish runtime provider costs from annotation/evaluation spend, runner charges and provider invoice reconciliation.

Report per-language and paired case-cluster distributions: premature stops and bounds; clause coverage; supported claims; conflict handling; blinded answer quality; early-stop frequency; missed saturation; rounds saved; input/cached/output/embedding tokens; embedding call count and latency; total provider cost; P50/P95 end-to-end latency; failures and retries. Report uncertainty at the independent-cluster level and include all registered cases. Baseline budget exhaustion is not the definition of saturation. Do not tune thresholds, remove difficult cases, relabel after seeing policy results or suppress failures to improve these numbers.

## Acceptance and reproducibility

Require resolved independent labels and isolation audits; frozen policy and sampling; passing simultaneous safety bounds; verified paired quality/coverage and useful efficiency; accounted provider costs; complete raw evidence; and passing affected tests and scoped CI on the final implementation SHA. A green mechanics suite or a computed binomial interval alone cannot establish quality acceptance. Publish the exact commands, registration, manifests, label audit, raw measured workload evidence, analysis version, CI links and limitations. Keep the branch clean and pushed without merging, rebasing, deploying or touching other branches.
