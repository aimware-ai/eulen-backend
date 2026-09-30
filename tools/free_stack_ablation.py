"""Four-arm ablation of §33.1 item 6's free-academic-stack change.

**The question this answers.** The published result reports precision@10 rising Arabic
**0.172 → 0.289** and English **0.240 → 0.358** under a change that bundled two separate
things: *provider-specific query construction* (the student's sentence is analysed into
Boolean/fielded expressions per provider) and *reciprocal rank fusion* (provider rank lists
are merged by rank-sum instead of concatenated). Which of the two carries the gain is not
determined by the published before/after, because both moved in the same step.

**Why one campaign answers it.** `tools/free_stack_retrieval.py`'s `Discovery.per_provider`
records each provider's own ranked list *before* merging. That is enough to rebuild all four
arms of the 2×2 — construction (legacy or improved) crossed with ordering (concatenate or
fuse) — offline, with no additional network:

| Arm | Construction | Ordering |
|---|---|---|
| `L0` | legacy (raw sentence) | concatenate in declaration order - the published `before` |
| `L1` | legacy | fused with the production weights and k=60 |
| `L2` | improved (per-provider Boolean/fielded) | concatenate in declaration order |
| `L3` | improved | fused — the published `after` |

`L0` and `L1` rank the *same* candidates, so `L1 - L0` isolates fusion with construction
held fixed; `L2` and `L3` likewise. `L0` and `L2` differ in construction and therefore in
candidate set — that is what "query construction carrying the gain" means — but the
comparison is still paired by query, because the hidden-variable apparatus is otherwise
identical. The arms are not *all* the same candidate set across the grid; stating the
distinction rather than eliding it is the reason this paragraph exists.

**Fusion is the production `fusion.fuse`, not a reimplementation.** A reconstruction that
substituted its own rank-sum would be measuring the ablation tool rather than the shipped
rung, so `L1` and `L3` call `eulen.knowledge.external.fusion.fuse` with the weights
`plans.plans_for(language)` declares. `L3` must therefore reproduce the recorded `after`
arm's order exactly, and that check is reported: if it fails, every derived arm is suspect
and the failure is the finding.

**Degeneracy is reported rather than papered over.** Fusing the legacy shapes' output is a
meaningful counterfactual in English, where OpenAlex answers the sentence with results.
In Arabic the legacy OpenAlex shape returned **zero** works for every query, and DOAJ
served `403`, so `L1`'s Arabic input is the arbitrary PMC slice and Crossref's fuzzy
all-fields search — a fusion of noise. The arm is computed and reported, and flagged
degenerate with the evidence, because a number exists and "we did not run it" would be
false.

```
uv run --env-file .env python -m tools.free_stack_ablation report
```
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from eulen.knowledge.external.fusion import fuse
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.models import DocumentKind
from tools import free_stack_plans_v1 as plans
from tools.free_stack_retrieval import (
    LIMIT,
    RAW,
    RELEVANT_AT,
    SEED,
    Discovery,
    to_works,
)
from tools.paper_retrieval_comparison import Work, paired
from tools.paths import REPOSITORY_ROOT, recorded

OUTPUT: Final = REPOSITORY_ROOT / "eval/launch/free_stack_ablation.json"
"""The ablation record: four arms, the decomposition, and the reconstruction check."""

RECORDS: Final = 200
"""Discoveries in a complete campaign — 100 queries times two recorded arms."""

LANGUAGES: Final = ("ar", "en")
"""Reported separately throughout, and in this order because Arabic is the staked claim."""

LEGACY_ORDER: Final = ("openalex", "doaj", "crossref", "pubmed", "arxiv", "springer")
"""The order the legacy stack concatenated providers in.

`discover_before` builds its provider dict in exactly this order and concatenates its values,
and `AcademicSource._deduplicate` preserved it, so this is the ordering the `before` arm
shipped with — not an order this ablation chose for convenience. `L0` and `L2` both use it so
that "ordering held at legacy" means one thing rather than two.
"""

ZERO_GAIN_GRADE: Final = -1
"""An ungraded `(query, work)` pair, as `grade_batch` records a missing grade.

Scored as gain zero here and as not-relevant for precision, which is the harness's own rule
(`grades.get(..., -1) >= RELEVANT_AT`): a pair with no grade is evidence that does not exist,
and inventing a grade for it would move every arm in whichever direction the invention leaned.
"""


@dataclass(frozen=True, slots=True)
class Arm:
    """One cell of the 2×2: a construction crossed with an ordering."""

    name: str
    source: str
    """Which recorded arm's `per_provider` supplies the candidates: `before` or `after`."""

    ordering: str
    """`concatenate` for the legacy merge, `fused` for production reciprocal-rank fusion."""

    description: str


ARMS: Final[tuple[Arm, ...]] = (
    Arm("L0", "before", "concatenate", "legacy construction, legacy ordering (published before)"),
    Arm("L1", "before", "fused", "legacy construction, production fusion"),
    Arm("L2", "after", "concatenate", "improved construction, legacy ordering"),
    Arm("L3", "after", "fused", "improved construction, production fusion (published after)"),
)
"""The four arms, in the order the decomposition reads them."""

ARM_BY_NAME: Final[dict[str, Arm]] = {arm.name: arm for arm in ARMS}

COMPARISONS: Final[tuple[tuple[str, str], ...]] = (
    ("L1", "L0"),
    ("L2", "L0"),
    ("L3", "L0"),
    ("L3", "L1"),
    ("L3", "L2"),
    ("L2", "L1"),
)
"""Every paired contrast the decomposition needs, as `(a, b)` meaning `a - b`."""

PUBLISHED_PRECISION: Final[dict[str, dict[str, float]]] = {
    "ar": {"before": 0.172, "after": 0.289, "difference": 0.116, "low": 0.030, "high": 0.211},
    "en": {"before": 0.240, "after": 0.358, "difference": 0.118, "low": 0.037, "high": 0.200},
}
"""The published precision@10 before/after, as `FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §4 states it.

Carried as data rather than assumed in prose, so the report can show that this module's `L0` and
`L3` *are* the published arms and not merely claimed to be. A derived `L3 - L0` that disagrees
with these would be a finding about the ablation, not about the change — which is exactly the
failure mode the reconstruction check exists to catch.
"""


class CampaignNotReadyError(RuntimeError):
    """The raw file is absent or still being written, so no arm may be derived from it."""


@dataclass(frozen=True, slots=True)
class Campaign:
    """The parsed raw evidence, grouped for the ablation rather than for the published report."""

    header: dict[str, Any]
    records: list[Discovery]

    def for_query(self, query_id: str) -> dict[str, Discovery]:
        """The records for one query, keyed by recorded arm (`before` or `after`)."""
        return {record.arm: record for record in self.records if record.query_id == query_id}

    @property
    def query_ids(self) -> list[str]:
        """Every query id, sorted so every per-query sequence in the report is reproducible."""
        return sorted({record.query_id for record in self.records})

    def language_of(self, query_id: str) -> str:
        """The query's language, taken from the record rather than re-derived from its id."""
        return next(record.language for record in self.records if record.query_id == query_id)

    def query_ids_for(self, language: str) -> list[str]:
        """The query ids of one language, sorted."""
        return [qid for qid in self.query_ids if self.language_of(qid) == language]


def now() -> datetime:
    """The clock the record is stamped with — one seam, so a reproduction can hold it still."""
    return datetime.now(UTC)


def load_campaign(path: Path = RAW) -> Campaign:
    """Read the raw evidence, refusing a file that is missing or mid-write.

    **The count and the shape are both checked, because either alone can pass on a partial
    file.** A writer that has flushed the header and a few records has the right shape on
    every line it has written; a writer that has flushed its last record but not the trailing
    newline has the right count. Requiring exactly `RECORDS + 1` non-blank lines *and* a
    non-empty `per_provider` on every record is what makes "the campaign finished" a fact
    rather than an inference from the clock — and analysing a half-written file would produce
    four arms' worth of numbers over a partial query set without any of them looking wrong.
    """
    if not path.exists():
        raise CampaignNotReadyError(f"{path} does not exist")
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(lines) != RECORDS + 1:
        raise CampaignNotReadyError(
            f"{path} has {len(lines) - 1} discoveries, expected {RECORDS}; "
            "the campaign is still running or was truncated"
        )
    header = json.loads(lines[0])
    records: list[Discovery] = []
    for line in lines[1:]:
        payload = json.loads(line)
        per_provider = payload.get("per_provider")
        if not per_provider:
            raise CampaignNotReadyError(
                f"{path} carries a record for {payload.get('query_id')!r} with no per_provider; "
                "the ablation has no candidates to fuse"
            )
        records.append(
            Discovery(
                arm=payload["arm"],
                query_id=payload["query_id"],
                language=payload["language"],
                works=[Work(**work) for work in payload["works"]],
                calls=payload["calls"],
                errors=payload["errors"],
                latency_ms=payload["latency_ms"],
                per_provider={
                    name: [Work(**work) for work in works] for name, works in per_provider.items()
                },
                failures=dict(payload.get("failures") or {}),
            )
        )
    return Campaign(header=header, records=records)


def load_grades(path: Path) -> dict[tuple[str, str], int]:
    """Every graded `(query, work)` pair, as the grader recorded it."""
    grades: dict[tuple[str, str], int] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            stored = json.loads(line)
            grades[(stored["query_id"], stored["key"])] = stored["grade"]
    return grades


def as_candidate(work: Work) -> ExternalCandidate:
    """One recorded `Work` back as the `ExternalCandidate` `fusion.fuse` consumes.

    `canonical_id` is set to the recorded `key`, which is `key_of`'s own output. That is the
    only faithful choice: the provider's raw identifier was not recorded, and `key_of` is the
    canonicalising step that made two providers' copies of one work one work. Re-deriving an
    identity here would be a second identity scheme, which is exactly what the measurement
    must not have — so the recorded key *is* the identity and `key_of` re-applied to it is a
    no-op.

    The remaining fields are carried because `fuse` merges duplicates by their longest text
    and `to_works` reads title, text, URL and language from the survivor; leaving them empty
    would change which copy of a shared work survives, and therefore the recorded titles a
    reader checks the reconstruction against.
    """
    return ExternalCandidate(
        canonical_id=work.key,
        title=work.title,
        text=work.abstract,
        language=work.language,
        kind=DocumentKind.PAPER,
        url=work.url,
    )


def declared_weights(language: str) -> dict[str, float]:
    """The production per-provider weights `plans` declares for a language.

    Read from the table rather than written out here: the ablation must fuse with the weights
    the rung ships, and a second copy of the numbers would be a second place for them to drift.
    """
    return {plan.provider: plan.weight for plan in plans.plans_for(language)}


def rank(record: Discovery, ordering: str) -> tuple[Work, ...]:
    """The arm's ranked output: the recorded candidates under one ordering rule.

    `concatenate` is the legacy merge — every provider's list in declaration order,
    deduplicated and cut at `LIMIT`, which is what `AcademicSource` did. `fused` is
    `fusion.fuse` over the same lists with the production weights, which is what the rung does
    now. Both go through the harness's own `to_works`, so the arm's identity rule, dedup rule
    and depth are the harness's rather than this module's.
    """
    if ordering == "concatenate":
        flat = [
            as_candidate(work)
            for name in LEGACY_ORDER
            for work in record.per_provider.get(name, ())
        ]
        return tuple(to_works(tuple(flat)))
    ranked = {
        name: tuple(as_candidate(work) for work in works)
        for name, works in record.per_provider.items()
    }
    return tuple(to_works(fuse(ranked, weights=declared_weights(record.language))))


def candidate_pool(campaign: Campaign) -> dict[str, tuple[str, ...]]:
    """Every work key any derived arm could rank for a query, in a stable order.

    The union of both recorded arms' per-provider lists — the same widest set
    `tools.free_stack_retrieval.grade` pools and grades, which is why an nDCG ideal built from
    it is the ideal over judged candidates rather than over an arm's private view.
    """
    pool: dict[str, dict[str, None]] = {}
    for record in campaign.records:
        keys = pool.setdefault(record.query_id, {})
        for works in record.per_provider.values():
            for work in works:
                keys.setdefault(work.key, None)
    return {query_id: tuple(keys) for query_id, keys in pool.items()}


def precision_at_10(works: tuple[Work, ...], grades: dict[tuple[str, str], int], qid: str) -> float:
    """Item 6's precision@10, divided by the works the arm *returned*.

    The registered rule, kept so this ablation's `L0` and `L3` are the published numbers rather
    than a third denominator's worth of new ones. `0.0` for an arm that returned nothing: the
    alternative is an undefined ratio, and "returned nothing" is not a retrieval success.
    """
    if not works:
        return 0.0
    relevant = sum(
        1 for work in works if grades.get((qid, work.key), ZERO_GAIN_GRADE) >= RELEVANT_AT
    )
    return relevant / len(works)


def _gain(grade: int) -> float:
    """Exponential gain, which is the standard nDCG gain and the one grades 0–3 assume.

    Exponential rather than linear because the grader's 3 ("directly answers") against 2
    ("materially useful") is a difference of kind, not of degree, and a linear gain would score
    the ordering of a 3 above a 2 as a tenth of a rank position.
    """
    return float(2 ** max(grade, 0) - 1)


def ndcg_at_10(
    works: tuple[Work, ...],
    grades: dict[tuple[str, str], int],
    qid: str,
    ideal_keys: tuple[str, ...],
) -> float:
    """nDCG@10 against an explicit ideal, so the ideal is a stated choice rather than an accident.

    `ideal_keys` is normally the query's whole judged pool (`candidate_pool`); the ideal is
    that pool's best `LIMIT` works by graded gain, so it does not depend on the order the pool
    happened to be assembled in. That is the textbook construction and the one that makes the
    four arms comparable: the denominator is a property of the query's judged candidates,
    identical for every arm, so the metric moves only with what the arm ranked and in what
    order. The degenerate reading — an arm that returned one relevant work out of one scoring
    1.0 — is reported separately as `ndcg_self_ideal`, whose ideal is the arm's own returned
    list.
    """
    dcg = sum(
        _gain(grades.get((qid, work.key), ZERO_GAIN_GRADE)) / math.log2(rank + 2)
        for rank, work in enumerate(works[:LIMIT])
    )
    ideal = sorted(
        (_gain(grades.get((qid, key), ZERO_GAIN_GRADE)) for key in ideal_keys),
        reverse=True,
    )[:LIMIT]
    idcg = sum(gain / math.log2(rank + 2) for rank, gain in enumerate(ideal))
    return dcg / idcg if idcg > 0 else 0.0


def interval(values: list[float]) -> dict[str, float]:
    """The point mean and a percentile-bootstrap interval for it, via item 6's own `paired`.

    A single arm's interval is the paired routine against a zero baseline: `paired(a, 0s)`
    resamples `a - 0`, which is a plain percentile bootstrap of the mean. Borrowing `paired`
    rather than writing a second resampler keeps the resample count, the percentile rule and
    the seed identical to every other interval in this programme — and a second implementation
    of the bootstrap is exactly the kind of quiet divergence the identity rule is guarded
    against, one layer up.
    """
    result = paired(values, [0.0] * len(values), random.Random(SEED))
    return {"mean": result["difference"], "low": result["low"], "high": result["high"]}


def difference(a: list[float], b: list[float]) -> dict[str, float]:
    """The paired mean difference `a - b` with a 95 % percentile-bootstrap interval.

    A fresh `random.Random(SEED)` per call, which is what `tools.free_stack_retrieval.report`
    itself does per language — so each interval is reproducible independently of how many
    comparisons ran before it, and `L3 - L0` reproduces the published interval exactly rather
    than depending on the order the report happened to be assembled in.
    """
    result = paired(a, b, random.Random(SEED))
    return {
        "difference": result["difference"],
        "low": result["low"],
        "high": result["high"],
        "n": result["n"],
    }


def excludes_zero(interval: dict[str, float]) -> bool:
    """Whether the interval separates `a` from `b` — the pre-registered materiality rule."""
    return interval["low"] > 0.0 or interval["high"] < 0.0


def _arm_rank_outputs(
    campaign: Campaign,
) -> dict[str, dict[str, tuple[Work, ...]]]:
    """Arm name → query id → that arm's ranked works."""
    out: dict[str, dict[str, tuple[Work, ...]]] = {arm.name: {} for arm in ARMS}
    for record in campaign.records:
        for arm in ARMS:
            if arm.source == record.arm:
                out[arm.name][record.query_id] = rank(record, arm.ordering)
    return out


def _metric_values(
    campaign: Campaign,
    outputs: dict[str, dict[str, tuple[Work, ...]]],
    pool: dict[str, tuple[str, ...]],
    grades: dict[tuple[str, str], int],
    language: str,
    metric: str,
) -> dict[str, list[float]]:
    """One metric, arm name → the per-query values in `campaign.query_ids_for(language)` order."""
    query_ids = campaign.query_ids_for(language)
    values: dict[str, list[float]] = {arm.name: [] for arm in ARMS}
    for arm in ARMS:
        for qid in query_ids:
            works = outputs[arm.name][qid]
            if metric == "precision":
                values[arm.name].append(precision_at_10(works, grades, qid))
            elif metric == "ndcg":
                values[arm.name].append(ndcg_at_10(works, grades, qid, pool[qid]))
            else:
                raise ValueError(f"unknown metric {metric!r}")
    return values


def _contributions(campaign: Campaign) -> dict[str, Any]:
    """Per recorded arm, language and provider: was it asked, did it answer, did it fail.

    This is the table that keeps a *failure* from reading as a *construction property*. Both
    are "the provider contributed nothing", and they have opposite remedies: one is a rung that
    should not ask that provider for that language, the other is a provider that was down.
    """
    out: dict[str, Any] = {}
    for record in campaign.records:
        for provider in LEGACY_ORDER:
            bucket = (
                out.setdefault(record.arm, {})
                .setdefault(record.language, {})
                .setdefault(
                    provider, {"queries": 0, "with_works": 0, "empty": 0, "failed": 0, "works": 0}
                )
            )
            bucket["queries"] += 1
            if provider in record.failures:
                bucket["failed"] += 1
                continue
            works = record.per_provider.get(provider, [])
            bucket["works"] += len(works)
            if works:
                bucket["with_works"] += 1
            else:
                bucket["empty"] += 1
    return out


def _failure_classes(campaign: Campaign) -> dict[str, Any]:
    """Per recorded arm, language and provider: how many queries each exception class took out."""
    out: dict[str, Any] = {}
    for record in campaign.records:
        for provider, class_name in record.failures.items():
            counts = (
                out.setdefault(record.arm, {})
                .setdefault(record.language, {})
                .setdefault(provider, {})
            )
            counts[class_name] = counts.get(class_name, 0) + 1
    return out


def _fusion_effect(
    campaign: Campaign, outputs: dict[str, dict[str, tuple[Work, ...]]]
) -> dict[str, Any]:
    """How far fusion moved the top ten, and the mechanism that decides how far it could.

    Reported because "fusion carried no gain" is only credible beside the reason it could not.
    Two facts decide it, and both are recorded here rather than argued:

    - **How often a work is corroborated** — returned by two or more providers. Reciprocal rank
      fusion only re-orders *relative to a concatenation* when a work's contributions are summed
      onto one candidate, or when a lower-weighted provider's top result out-scores the leading
      provider's tail. Corroboration is the first of those and the one the design is built
      around.
    - **The weight-and-`k` geometry.** With `RRF_K = 60`, a second provider's rank-0
      contribution is `w / 60`, while the leading provider's rank-9 contribution is `1 / 69`.
      Any declared weight below `60 / 69 ≈ 0.87` puts *every* result of that provider below the
      leading provider's tenth, so a leading provider that fills ten slots keeps its own ten
      unless a work is corroborated. The English plan declares `openalex = 1.0` and every other
      provider at or below `0.9`, which is exactly that geometry.
    """
    out: dict[str, Any] = {}
    for language in LANGUAGES:
        query_ids = campaign.query_ids_for(language)
        if not query_ids:
            continue
        cells: dict[str, Any] = {}
        for left, right in (("L0", "L1"), ("L2", "L3")):
            cells[f"{left}->{right}"] = {
                "queries": len(query_ids),
                "identical_order": sum(
                    1
                    for qid in query_ids
                    if [work.key for work in outputs[left][qid]]
                    == [work.key for work in outputs[right][qid]]
                ),
                "identical_top_ten_set": sum(
                    1
                    for qid in query_ids
                    if {work.key for work in outputs[left][qid]}
                    == {work.key for work in outputs[right][qid]}
                ),
            }
        for source in ("before", "after"):
            distinct: list[int] = []
            corroborated: list[int] = []
            for record in campaign.records:
                if record.arm != source or record.language != language:
                    continue
                counts: Counter[str] = Counter(
                    work.key for works in record.per_provider.values() for work in works
                )
                distinct.append(len(counts))
                corroborated.append(sum(1 for count in counts.values() if count >= 2))
            cells[source] = {
                "mean_distinct_candidates": round(statistics.fmean(distinct), 4),
                "mean_corroborated_candidates": round(statistics.fmean(corroborated), 4),
                "queries_with_corroboration": sum(1 for count in corroborated if count),
            }
        out[language] = cells
    return out


def _degeneracy(
    campaign: Campaign,
    outputs: dict[str, dict[str, tuple[Work, ...]]],
    pool: dict[str, tuple[str, ...]],
    grades: dict[tuple[str, str], int],
) -> dict[str, Any]:
    """Which arms are computable but not meaningful, with the evidence rather than a label.

    An arm is flagged degenerate for a language on one stated rule: **more than half its
    queries return no works at all, or more than half its queries have an empty fusion input.**
    The rest of the block is the mechanism, so a reader can judge the flag rather than take it:
    how much each provider contributed to the arm's input, and how relevant the arm's output
    turned out to be. The two together are what distinguishes "this arm is small" from "this
    arm is fusing noise", and only the second makes the arm's number misleading.
    """
    out: dict[str, Any] = {}
    for arm in ARMS:
        recorded = {
            record.query_id: record for record in campaign.records if record.arm == arm.source
        }
        for language in LANGUAGES:
            query_ids = campaign.query_ids_for(language)
            if not query_ids:
                continue
            returned = [len(outputs[arm.name][qid]) for qid in query_ids]
            inputs = [
                sum(len(recorded[qid].per_provider.get(name, ())) for name in LEGACY_ORDER)
                for qid in query_ids
            ]
            grades_seen = [
                grades.get((qid, work.key), ZERO_GAIN_GRADE)
                for qid in query_ids
                for work in outputs[arm.name][qid]
            ]
            zero_share = sum(1 for n in returned if n == 0) / len(query_ids)
            empty_input_share = sum(1 for n in inputs if n == 0) / len(query_ids)
            out.setdefault(arm.name, {})[language] = {
                "queries": len(query_ids),
                "mean_returned": round(statistics.fmean(returned), 4),
                "queries_returning_nothing": sum(1 for n in returned if n == 0),
                "queries_with_empty_input": sum(1 for n in inputs if n == 0),
                "mean_input_works": round(statistics.fmean(inputs), 4),
                "mean_grade_of_returned": (
                    round(statistics.fmean(grades_seen), 4) if grades_seen else None
                ),
                "degenerate": zero_share > 0.5 or empty_input_share > 0.5,
            }
    return out


def _reconstruction(
    campaign: Campaign, outputs: dict[str, dict[str, tuple[Work, ...]]]
) -> dict[str, Any]:
    """Whether the derived arms reproduce the two recorded ones, key for key and in order.

    Two checks, and they are not the same claim. `L3` reproducing `after` is a *correctness*
    check on this module: it recomputes the published arm through the production `fuse`, so a
    mismatch means the recorded `key`s lost the information fusion grouped on and every derived
    arm is suspect. `L0` reproducing `before` is the same check on the concatenation path.
    `L1` and their counterparts have no recorded arm to match, which is the point — they are
    the counterfactuals — so they carry no check and that absence is stated rather than implied.
    A query with no record for the arm being compared is counted rather than assumed: a campaign
    that lost one arm's records would otherwise report a perfect match over the records that
    survived.
    """
    recorded: dict[str, dict[str, tuple[str, ...]]] = {}
    for record in campaign.records:
        recorded.setdefault(record.arm, {})[record.query_id] = tuple(
            work.key for work in record.works
        )
    out: dict[str, Any] = {}
    for arm_name, source in (("L0", "before"), ("L3", "after")):
        expected_by_query = recorded.get(source, {})
        mismatches: list[dict[str, Any]] = []
        compared = 0
        for qid in campaign.query_ids:
            expected = expected_by_query.get(qid)
            if expected is None:
                continue
            compared += 1
            got = tuple(work.key for work in outputs[arm_name][qid])
            if expected != got:
                mismatches.append(
                    {
                        "query_id": qid,
                        "recorded": len(expected),
                        "derived": len(got),
                        "first_difference": next(
                            (
                                index
                                for index, (left, right) in enumerate(
                                    zip(expected, got, strict=False)
                                )
                                if left != right
                            ),
                            min(len(expected), len(got)),
                        ),
                    }
                )
        out[arm_name] = {
            "compared_against": source,
            "queries_in_campaign": len(campaign.query_ids),
            "queries_compared": compared,
            "exact_matches": compared - len(mismatches),
            "mismatches": mismatches,
        }
    return out


def build_report(campaign: Campaign, grades: dict[tuple[str, str], int]) -> dict[str, Any]:
    """The whole ablation record: arms, intervals, decomposition, checks, degeneracy, failures."""
    outputs = _arm_rank_outputs(campaign)
    pool = candidate_pool(campaign)
    summary: dict[str, Any] = {}
    differences: dict[str, Any] = {}
    decomposition: dict[str, Any] = {}
    per_query: dict[str, Any] = {}

    for language in LANGUAGES:
        query_ids = campaign.query_ids_for(language)
        if not query_ids:
            continue
        precision = _metric_values(campaign, outputs, pool, grades, language, "precision")
        ndcg = _metric_values(campaign, outputs, pool, grades, language, "ndcg")
        self_ndcg: dict[str, list[float]] = {arm.name: [] for arm in ARMS}
        for arm in ARMS:
            for qid in query_ids:
                works = outputs[arm.name][qid]
                self_ndcg[arm.name].append(
                    ndcg_at_10(works, grades, qid, tuple(work.key for work in works))
                )

        summary[language] = {
            arm.name: {
                "precision": _rounded(interval(precision[arm.name])),
                "ndcg": _rounded(interval(ndcg[arm.name])),
                "ndcg_self_ideal": _rounded(interval(self_ndcg[arm.name])),
                "mean_returned": round(
                    statistics.fmean(len(outputs[arm.name][qid]) for qid in query_ids), 4
                ),
            }
            for arm in ARMS
        }

        differences[language] = {}
        for metric, values in (("precision", precision), ("ndcg", ndcg)):
            for left, right in COMPARISONS:
                differences[language].setdefault(f"{left}-{right}", {})[metric] = _rounded(
                    difference(values[left], values[right])
                )

        interaction = {
            metric: _rounded(
                interval(
                    [
                        values["L3"][index]
                        - values["L1"][index]  # construction, given fusion
                        - values["L2"][index]  # minus construction, given legacy ordering
                        + values["L0"][index]
                        for index in range(len(query_ids))
                    ]
                )
            )
            for metric, values in (("precision", precision), ("ndcg", ndcg))
        }
        decomposition[language] = {
            "construction_at_legacy_ordering": differences[language]["L2-L0"],
            "fusion_at_legacy_construction": differences[language]["L1-L0"],
            "both": differences[language]["L3-L0"],
            "construction_given_fusion": differences[language]["L3-L1"],
            "fusion_given_improved_construction": differences[language]["L3-L2"],
            "interaction": interaction,
        }

    for query_id in campaign.query_ids:
        per_query[query_id] = {
            "language": campaign.language_of(query_id),
            "pool": len(pool.get(query_id, ())),
            "arms": {
                arm.name: {
                    "returned": len(outputs[arm.name][query_id]),
                    "precision": round(
                        precision_at_10(outputs[arm.name][query_id], grades, query_id), 6
                    ),
                    "ndcg": round(
                        ndcg_at_10(outputs[arm.name][query_id], grades, query_id, pool[query_id]), 6
                    ),
                    "keys": [work.key for work in outputs[arm.name][query_id]],
                }
                for arm in ARMS
            },
        }

    ungraded = [
        {"query_id": qid, "key": work.key, "arm": arm.name}
        for qid in campaign.query_ids
        for arm in ARMS
        for work in outputs[arm.name][qid]
        if (qid, work.key) not in grades
    ]

    coverage: dict[str, Any] = {}
    for language in sorted({campaign.language_of(qid) for qid in campaign.query_ids}):
        query_ids = campaign.query_ids_for(language)
        pool_pairs = [key for qid in query_ids for key in pool.get(qid, ())]
        coverage[language] = {
            "queries": len(query_ids),
            "candidate_pairs": len(pool_pairs),
            "graded_pairs": sum(
                1 for qid in query_ids for key in pool.get(qid, ()) if (qid, key) in grades
            ),
            "ungraded_pairs": sum(
                1 for qid in query_ids for key in pool.get(qid, ()) if (qid, key) not in grades
            ),
        }

    published_check: dict[str, Any] = {
        language: {
            "published": PUBLISHED_PRECISION[language],
            "derived_L0": summary[language]["L0"]["precision"],
            "derived_L3": summary[language]["L3"]["precision"],
            "derived_difference": differences[language]["L3-L0"]["precision"],
        }
        for language in LANGUAGES
        if language in summary
    }

    document = {
        "_set": "free-stack-ablation-v1",
        "_at": now().isoformat(),
        "_what": (
            "A four-arm ablation of §33.1 item 6's free-academic-stack change, derived offline "
            "from one recorded campaign: legacy or improved query construction, crossed with "
            "legacy concatenation or production reciprocal-rank fusion. L0 and L3 are the "
            "published before and after arms."
        ),
        "_evidence": recorded(RAW),
        "_derivation": (
            "L0/L1 rank the recorded `before` arm's per_provider lists; L2/L3 rank the "
            "recorded `after` arm's. L0 and L2 concatenate in the legacy declaration order and "
            "cut at 10; L1 and L3 call the production `eulen.knowledge.external.fusion.fuse` "
            "with the weights `plans.plans_for(language)` declares and k=60."
        ),
        "_metrics": (
            "precision@10 with the works returned as the denominator (item 6's registered "
            "rule), and nDCG@10 with the query's judged candidate pool as the ideal; "
            "`ndcg_self_ideal` uses the arm's own returned list instead and is reported as the "
            "degenerate reading the pool ideal exists to avoid."
        ),
        "_relevant_at": RELEVANT_AT,
        "_bootstrap": {"resamples": 10_000, "seed": SEED},
        "_arms": {
            arm.name: {"source": arm.source, "ordering": arm.ordering, "what": arm.description}
            for arm in ARMS
        },
        "reconstruction": _reconstruction(campaign, outputs),
        "published_check": published_check,
        "coverage": coverage,
        "summary": summary,
        "differences": differences,
        "decomposition": decomposition,
        "fusion_effect": _fusion_effect(campaign, outputs),
        "degeneracy": _degeneracy(campaign, outputs, pool, grades),
        "provider_contribution": _contributions(campaign),
        "failures": _failure_classes(campaign),
        "ungraded": {"count": len(ungraded), "pairs": ungraded[:200]},
        "per_query": per_query,
    }
    return document


def _rounded(block: dict[str, float]) -> dict[str, float]:
    """Round an interval block for the record, keeping the keys intact."""
    return {key: round(value, 6) for key, value in block.items()}


def report(argv: list[str] | None = None) -> int:
    """Build and write the ablation record, refusing a campaign that is not complete."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, default=RAW)
    parser.add_argument(
        "--grades", type=Path, default=REPOSITORY_ROOT / "eval/papers/free-stack-grades-v1.jsonl"
    )
    parser.add_argument("--out", type=Path, default=OUTPUT)
    arguments = parser.parse_args(argv)
    campaign = load_campaign(arguments.raw)
    grades = load_grades(arguments.grades)
    document = build_report(campaign, grades)
    arguments.out.parent.mkdir(parents=True, exist_ok=True)
    arguments.out.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(  # noqa: T201 — this is a CLI
        json.dumps(
            {
                language: {
                    arm: {
                        "precision": round(values["precision"]["mean"], 4),
                        "ndcg": round(values["ndcg"]["mean"], 4),
                    }
                    for arm, values in document["summary"][language].items()
                }
                for language in LANGUAGES
            },
            indent=2,
        )
    )
    return 0


def main() -> int:
    """Entry point for `python -m tools.free_stack_ablation`."""
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
