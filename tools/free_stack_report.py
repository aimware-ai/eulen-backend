"""The v2 campaign's report: pre-registered tests, estimates, coverage and latency (C4).

```
uv run python -m tools.free_stack_report --split heldout
```

Deterministic and network-free: it reads the committed calls, grades, router decisions and ranked
orders, and writes `eval/launch/free-stack-v2/<split>.json`. `tests/tools/test_free_stack_v2_
reproduction.py` regenerates the committed record and compares it byte for byte, and the CI
`evidence` job regenerates it in the gate's own environment.

**The confirmatory family is fixed in advance** (`CONFIRMATORY`, and
`eval/papers/FREE_STACK_HELDOUT_PREREGISTRATION.md` §3): seven contrasts, each stated as
"`a` beats `b`" on nDCG@10, each read as *confirmed* (the Holm-adjusted test rejects, in the
predicted direction), *not confirmed* (it does not — and the record carries the minimum effect the
sample could have detected, so a null is not mistaken for an absence), or *contradicted* (it rejects
in the other direction, which reopens a decision and is the founders' to reopen, not this tool's).
Nothing outside that family is called confirmatory; everything else is an estimate with its
interval, labelled as one.

**A provider that was not asked is missing, not zero.** A leave-one-out contribution is computed on
the queries where the provider was measured, says how many those were, and is marked `estimable`
only when the provider was measured on at least `MEASURED_FLOOR` of the queries it was planned for.

**Sensitivity is reported beside the headline, never instead of it**: the discipline-clustered
interval, the same contrast restricted to queries where every planned provider answered, and every
metric of the four this campaign reads.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from eulen.knowledge.rerank import ORDERED_OUTCOMES
from tools import free_stack_data as data
from tools import free_stack_split as split
from tools import free_stack_stats as stats
from tools.free_stack_metrics import (
    METRICS,
    PRIMARY,
    WEIGHTS,
    Arms,
    Grades,
    UngradedError,
    fully_measured,
)
from tools.free_stack_trace import MEASURED, Outcome
from tools.paths import REPOSITORY_ROOT, fingerprint

OUTPUT_DIRECTORY: Final = REPOSITORY_ROOT / "eval/launch/free-stack-v2"

AD_HOC_TERMS: Final = REPOSITORY_ROOT / "eval/papers/free-stack-translation-terms.json"
"""The tuning campaign's English term sets for the 50 Arabic tuning questions, produced by a prompt
of the harness's own outside `MeteredInference.Turn` — what the shipping router is compared with."""

LATENCY_RESAMPLES: Final = 2_000
"""Resamples for the quantile intervals. A quantile's bootstrap re-sorts each resample, so it costs
several times a mean's; two thousand keep a percentile interval's ends stable to a few per cent of
its width, and the report is not read to a hundredth of a millisecond."""

MEASURED_FLOOR: Final = 0.9
"""The share of planned queries a provider must be measured on for its contribution to be read as
an estimate of the provider rather than of the sweep that failed to reach it."""

NON_INFERIORITY_MARGIN: Final = 0.03
"""How much nDCG@10 the English plan may lose to the tuning-era `before` arm and still be called no
worse. Three hundredths is a third of the smallest tuning effect the decisions rest on."""

LANGUAGES: Final[tuple[str, ...]] = ("en", "ar")


@dataclass(frozen=True, slots=True)
class Contrast:
    """One pre-registered test: does arm `a` beat arm `b` in `language`?"""

    id: str
    language: str
    a: str
    b: str
    claim: str


CONFIRMATORY: Final[tuple[Contrast, ...]] = (
    Contrast(
        "T1",
        "ar",
        "production",
        "before",
        "The Arabic production plan (OpenAlex + DOAJ + Crossref on the router's terms) beats the "
        "stack as it shipped before the query-construction work.",
    ),
    Contrast(
        "T2",
        "en",
        "production",
        "before",
        "The English production plan beats the stack as it shipped, and is no worse than it by "
        "more than the non-inferiority margin.",
    ),
    Contrast(
        "T3",
        "ar",
        "production",
        "openalex_only",
        "Adding DOAJ and translated Crossref to OpenAlex improves the Arabic page.",
    ),
    Contrast(
        "T4",
        "ar",
        "production",
        "production_plus_translated",
        "Asking PubMed, Springer and arXiv on translated terms as well, which the tuning campaign "
        "removed from the Arabic plan, makes the page worse.",
    ),
    Contrast(
        "T5",
        "en",
        "production",
        "production_plus_pubmed",
        "Leaving PubMed out of the English plan, as decided on the tuning set, improves the page.",
    ),
    Contrast(
        "T6",
        "ar",
        "reranked",
        "baseline",
        "The shipping hosted reranker, over the shipping shortlist, improves the Arabic page.",
    ),
    Contrast(
        "T7",
        "en",
        "reranked",
        "baseline",
        "The shipping hosted reranker, over the shipping shortlist, improves the English page.",
    ),
)
"""The family, fixed before any held-out result was read. Holm-adjusted together."""


def now() -> datetime:
    """The instant a report of a split with no recorded run is stamped with.

    A report is otherwise stamped with the latest run it was computed from (`stamp`), and read
    at the year its runs recorded (`Corpus.now_year`), so regenerating it from the same evidence
    gives the same bytes without holding time still."""
    return datetime.now(UTC)


def output_path(split_: data.Split) -> Path:
    return OUTPUT_DIRECTORY / f"{split_.value}.json"


def rounded(value: float, places: int = 4) -> float:
    return round(value, places)


def interval(result: stats.Paired) -> dict[str, Any]:
    return {
        "n": result.n,
        "difference": rounded(result.difference),
        "low": rounded(result.low),
        "high": rounded(result.high),
        "p_value": rounded(result.p_value, 5),
        "sd": rounded(result.sd),
        "minimum_detectable": rounded(result.minimum_detectable),
        "separated": result.separated,
    }


def close_out_runs(split_: data.Split) -> set[str]:
    """The runs that produced the language-agnostic close-out's evidence, not the round's.

    The close-out appended an arm to the round's calls file and added grades and ranked orders of
    its own; this report describes the round, so their runs are not among the ones it lists and do
    not move its stamp (a ranking run of the language-agnostic family is recognised by the
    configurations it names, so one that wrote nothing is still its own). They are in
    `tools.free_stack_decide`'s provenance.
    """
    appended = {
        str(e["run"])
        for e in data.load_events(data.calls_path(split_))
        if e.get("kind") == "call" and e.get("arm") not in data.DEFAULT_ARMS
    }
    closed = {
        str(e["run"])
        for path in (
            data.close_out_grades_path(split_),
            data.lattice_ranked_path(split_),
            data.added_grades_path(split_),
            data.added_ranked_path(split_),
        )
        for e in data.load_events(path)
        if "run" in e
    }
    ranked_family = {
        str(e["run"])
        for e in data.load_events(data.runs_path())
        if e.get("kind") == "run" and "configs" in (e.get("inputs") or {})
    }
    return appended | closed | ranked_family


class Corpus:
    """Everything a report reads about one split, loaded once."""

    def __init__(self, split_: data.Split) -> None:
        self.split = split_
        self.calls = data.load_calls(data.calls_path(split_))
        self.grades = Grades(data.load_grades(data.grades_path(split_)))
        closed_out = close_out_runs(split_)
        self.runs = [
            e
            for e in data.load_events(data.runs_path())
            if e.get("split") == split_.value and e.get("run") not in closed_out
        ]
        self.router = [
            e for e in data.load_events(data.router_path(split_)) if e.get("kind") == "decision"
        ]
        self.ranked = {
            str(e["query_id"]): e
            for e in data.load_events(data.ranked_path(split_))
            if e.get("kind") == "ranked"
        }
        self.queries = {q.id: q for q in split.queries_of(split_.value)}
        self.query_digest = split.digest(split.queries_of(split_.value))
        # The year the discovery ran in. A split whose discovery left no run of its own (the
        # tuning split's only run is its router's) is read at the year its other runs recorded:
        # read at the clock's, its committed report stopped being reproduced when the year turned.
        years = [int(r["now_year"]) for r in self.runs if r.get("stage") == "discover"] or [
            int(r["now_year"]) for r in self.runs if "now_year" in r
        ]
        self.now_year = max(years) if years else now().year
        self.arms = {
            query_id: Arms(record, now_year=self.now_year, language_gate=True)
            for query_id, record in sorted(self.calls.items())
            if record.cells("after") or record.cells("before")
        }
        self.incomplete = self.grades.incomplete()
        self.producing = {
            str(e["run"])
            for e in data.load_events(data.calls_path(split_))
            if e.get("kind") == "call" and e.get("arm") in data.DEFAULT_ARMS
        }
        """The runs whose calls are in the calls file — an attempt aborted before it wrote one
        left only its header in the log, and is not part of what the report describes."""

    def discovered(self, language: str) -> list[str]:
        """Every query the sweep asked, whether or not its pool was fully graded."""
        return sorted(q for q in self.arms if self.queries[q].language == language)

    def ids(self, language: str) -> list[str]:
        """The queries a score may be computed on: discovered, with every pooled work graded."""
        return [q for q in self.discovered(language) if q not in self.incomplete]

    def clusters(self, ids: Sequence[str]) -> list[str]:
        return [self.queries[q].discipline for q in ids]


# ----------------------------------------------------------------------- pages ---


def was_reranked(ranked: Mapping[str, Any]) -> bool:
    """Whether the hosted reranker actually reordered this query's shortlist.

    A call that degraded — a timeout, an error, a refused route — returns the order it was given,
    so its `reranked` page equals its `baseline` page by construction. Scoring that pair would file
    a failed call as "the reranker changed nothing", which is a finding about the reranker that no
    measurement supports. Such a query is missing from the contrast, not a zero in it.
    """
    calls = ranked.get("rerank_calls") or ()
    return bool(calls) and all(call["outcome"] in ORDERED_OUTCOMES for call in calls)


def pages_for(corpus: Corpus, arm: str, ids: Sequence[str]) -> dict[str, list[str]]:
    """The page under `arm` for each query in `ids` that has the cells the arm needs."""
    pages: dict[str, list[str]] = {}
    for query_id in ids:
        arms = corpus.arms[query_id]
        page: list[str] | None
        if arm == "before":
            page = arms.before
        elif arm == "production":
            page = arms.production if arms.planned else None
        elif arm == "production_unrefined":
            page = arms.page(arms.planned, refine=False) if arms.planned else None
        elif arm == "openalex_only":
            page = arms.page(["openalex"]) if arms.measured("openalex") else None
        elif arm == "direct_only":
            page = arms.page(["openalex", "doaj"]) if arms.planned else None
        elif arm == "production_plus_pubmed":
            page = arms.with_("pubmed") if "pubmed" in arms.extras else None
        elif arm == "production_plus_springer":
            page = arms.with_("springer") if "springer" in arms.extras else None
        elif arm == "production_plus_translated":
            page = (
                arms.with_("pubmed", "springer", "arxiv")
                if {"pubmed", "springer", "arxiv"} & set(arms.extras)
                else None
            )
        elif arm in ("baseline", "reranked"):
            ranked = corpus.ranked.get(query_id)
            page = list(ranked[arm])[: data.PAGE] if ranked and was_reranked(ranked) else None
        else:
            raise KeyError(arm)
        if page is not None:
            pages[query_id] = page
    return pages


def vectors(
    corpus: Corpus, pages: Mapping[str, list[str]], ids: Sequence[str]
) -> dict[str, list[float]]:
    """Each metric's per-query values for `ids`, in order."""
    scored = [corpus.grades.score(query_id, pages[query_id]) for query_id in ids]
    return {metric: [item.get(metric) for item in scored] for metric in METRICS}


def contrast_block(
    corpus: Corpus,
    a: Mapping[str, list[str]],
    b: Mapping[str, list[str]],
    ids: Sequence[str],
) -> dict[str, Any]:
    """`a - b` on every metric, over the queries both arms have, with the sensitivity readings."""
    shared = [q for q in ids if q in a and q in b]
    if not shared:
        return {"n": 0}
    left, right = vectors(corpus, a, shared), vectors(corpus, b, shared)
    results = stats.paired_bootstrap_many(
        {metric: (left[metric], right[metric]) for metric in METRICS}
    )
    block: dict[str, Any] = {
        "n": len(shared),
        "metrics": {metric: interval(results[metric]) for metric in METRICS},
        "means": {
            metric: {
                "a": rounded(statistics.fmean(left[metric])),
                "b": rounded(statistics.fmean(right[metric])),
            }
            for metric in METRICS
        },
    }
    clustered = stats.clustered_bootstrap(left[PRIMARY], right[PRIMARY], corpus.clusters(shared))
    block["clustered"] = interval(clustered)
    return block


def strict(corpus: Corpus, ids: Sequence[str]) -> list[str]:
    """The queries where every provider the plan asked answered."""
    return [q for q in ids if fully_measured(corpus.arms[q].cells)]


# ----------------------------------------------------------------- confirmatory ---


def recorded_production(
    corpus: Corpus, b: Mapping[str, list[str]], ids: Sequence[str]
) -> dict[str, Any]:
    """The same contrast with `production` read from the shipping ranking stage, not the replay.

    The replay reproduces the order offline from the recorded lists and signals; the rank stage ran
    the real `candidate_ranking.rank` over the works' text, which can drop a work the recorded
    `verified` flag kept. Where the two pages differ the contrast is recomputed on the recorded one,
    so the headline is shown not to depend on the replay.
    """
    recorded = {
        q: list(corpus.ranked[q]["baseline"])[: data.PAGE] for q in ids if q in corpus.ranked
    }
    return contrast_block(corpus, recorded, b, [q for q in ids if q in recorded])


def confirmatory(corpus: Corpus) -> dict[str, Any]:
    """The seven pre-registered tests, Holm-adjusted as one family."""
    results: dict[str, dict[str, Any]] = {}
    for test in CONFIRMATORY:
        ids = corpus.ids(test.language)
        a = pages_for(corpus, test.a, ids)
        b = pages_for(corpus, test.b, ids)
        block = contrast_block(corpus, a, b, ids)
        entry: dict[str, Any] = {
            "language": test.language,
            "claim": test.claim,
            "contrast": f"{test.a} - {test.b}",
            **block,
        }
        if block.get("n"):
            shared = [q for q in ids if q in a and q in b]
            full = strict(corpus, shared)
            entry["strict_coverage"] = (
                contrast_block(corpus, a, b, full) if len(full) >= 10 else {"n": len(full)}
            )
            if test.a == "production":
                entry["production_as_recorded"] = recorded_production(corpus, b, shared)
        results[test.id] = entry

    testable = {tid: e for tid, e in results.items() if e.get("n")}
    adjusted = stats.holm(
        {tid: float(e["metrics"][PRIMARY]["p_value"]) for tid, e in testable.items()}
    )
    for tid, entry in results.items():
        if tid not in adjusted:
            entry["decision"] = "not measured"
            continue
        outcome = adjusted[tid]
        primary = entry["metrics"][PRIMARY]
        entry["holm"] = {"adjusted": rounded(outcome.adjusted, 5), "rejected": outcome.rejected}
        if not outcome.rejected:
            entry["decision"] = "not confirmed"
        elif primary["difference"] > 0:
            entry["decision"] = "confirmed"
        else:
            entry["decision"] = "contradicted"
    t2 = results.get("T2", {})
    if t2.get("n"):
        low = t2["metrics"][PRIMARY]["low"]
        half_width = (t2["metrics"][PRIMARY]["high"] - low) / 2
        t2["non_inferior"] = {
            "margin": NON_INFERIORITY_MARGIN,
            "holds": low > -NON_INFERIORITY_MARGIN,
            "interval_half_width": rounded(half_width),
            "could_be_established": half_width < NON_INFERIORITY_MARGIN,
        }
    return {"family": "T1-T7", "alpha": stats.ALPHA, "tests": results}


# -------------------------------------------------------------------- estimation ---


def arm_summary(corpus: Corpus, arm: str) -> dict[str, Any]:
    """Each language's mean metrics for one arm, with an interval on each mean."""
    summary: dict[str, Any] = {}
    for language in LANGUAGES:
        ids = corpus.ids(language)
        pages = pages_for(corpus, arm, ids)
        shared = [q for q in ids if q in pages]
        if not shared:
            continue
        values = vectors(corpus, pages, shared)
        entry: dict[str, Any] = {"n": len(shared)}
        for metric in METRICS:
            entry[metric] = {"mean": rounded(statistics.fmean(values[metric]))}
        mean, low, high = stats.mean_interval(values[PRIMARY])
        entry[PRIMARY] = {"mean": rounded(mean), "low": rounded(low), "high": rounded(high)}
        summary[language] = entry
    return summary


ARM_NAMES: Final[tuple[str, ...]] = (
    "before",
    "production",
    "production_unrefined",
    "direct_only",
    "openalex_only",
    "production_plus_springer",
    "production_plus_pubmed",
    "production_plus_translated",
    "baseline",
    "reranked",
)


def contribution(corpus: Corpus, language: str, provider: str) -> dict[str, Any]:
    """What `provider` adds to the production page, on the queries where it was measured.

    A planned provider's contribution is the production page against the page without it; an extra
    provider's (PubMed in English, and the translated three in Arabic) is the page with it against
    the production page. Both are signed so that **positive means the provider helps the page**.
    """
    ids = corpus.discovered(language)
    measured = [q for q in ids if corpus.arms[q].measured(provider)]
    planned_for = [q for q in ids if provider in corpus.arms[q].planned]
    extra_for = [q for q in ids if provider in corpus.arms[q].extras]
    asked = len(planned_for) or len(extra_for)
    entry: dict[str, Any] = {
        "role": "planned" if planned_for else ("extra" if extra_for else "not asked"),
        "queries_asked": asked,
        "queries_measured": len(measured),
    }
    if not asked:
        return entry
    rate, low, high = stats.wilson(len(measured), asked)
    entry["measured_rate"] = {"rate": rounded(rate), "low": rounded(low), "high": rounded(high)}
    entry["estimable"] = rate >= MEASURED_FLOOR
    scored = set(corpus.ids(language))
    entry["queries_scored"] = len([q for q in measured if q in scored])
    measured = [q for q in measured if q in scored]
    if not measured:
        return entry

    with_provider: dict[str, list[str]] = {}
    without_provider: dict[str, list[str]] = {}
    for query_id in measured:
        arms = corpus.arms[query_id]
        if planned_for:
            with_provider[query_id] = arms.production
            without_provider[query_id] = arms.without(provider)
        else:
            with_provider[query_id] = arms.with_(provider)
            without_provider[query_id] = arms.production
    block = contrast_block(corpus, with_provider, without_provider, measured)
    entry.update(block)
    changed = sum(
        1 for q in measured if with_provider[q][: data.PAGE] != without_provider[q][: data.PAGE]
    )
    entry["queries_where_the_page_changes"] = changed
    relevant_only_with = 0
    for query_id in measured:
        graded = corpus.grades
        extra_keys = set(with_provider[query_id]) - set(without_provider[query_id])
        relevant_only_with += sum(1 for key in extra_keys if graded.page(query_id, [key])[0] >= 2)
    entry["relevant_works_only_with_it"] = relevant_only_with
    return entry


def contributions(corpus: Corpus) -> dict[str, Any]:
    return {
        language: {
            provider: contribution(corpus, language, provider) for provider in data.PROVIDERS
        }
        for language in LANGUAGES
    }


# ----------------------------------------------------------------------- coverage ---


def coverage(corpus: Corpus) -> dict[str, Any]:
    """How every provider's calls ended, per language and arm, and how often it measured."""
    tally: dict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
    reinterpreted: Counter[tuple[str, str, str]] = Counter()
    for query_id, arms in corpus.arms.items():
        language = corpus.queries[query_id].language
        for arm in data.DEFAULT_ARMS:
            for provider, cell in arms.record.cells(arm).items():
                tally[(language, arm, provider)][cell.outcome.value] += 1
                reinterpreted[(language, arm, provider)] += cell.reinterpreted
    table: dict[str, Any] = {}
    for (language, arm, provider), counts in sorted(tally.items()):
        asked = sum(counts.values()) - counts[Outcome.UNAVAILABLE.value]
        measured = sum(counts[o.value] for o in MEASURED)
        entry: dict[str, Any] = {"outcomes": dict(sorted(counts.items())), "asked": asked}
        if reinterpreted[(language, arm, provider)]:
            entry["cells_read_as_an_answer"] = reinterpreted[(language, arm, provider)]
        if asked:
            rate, low, high = stats.wilson(measured, asked)
            entry["measured"] = {
                "count": measured,
                "rate": rounded(rate),
                "low": rounded(low),
                "high": rounded(high),
            }
        table.setdefault(language, {}).setdefault(arm, {})[provider] = entry
    return table


# ------------------------------------------------------------------------ latency ---


def latency(corpus: Corpus) -> dict[str, Any]:
    """Per-provider latency, from the `after` arm's calls: the vendor's time and Eulen's wait.

    Split by outcome, because a refusal's latency is how long it took to be told no. The answer
    time is the last attempt's, since a retry after a `429` is a second question.
    """
    calls: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    waits: dict[str, list[float]] = defaultdict(list)
    exchanges: dict[str, list[float]] = defaultdict(list)
    for arms in corpus.arms.values():
        for provider, cell in arms.record.cells("after").items():
            if cell.call_ms is not None:
                calls[provider][cell.outcome.value].append(float(cell.call_ms))
            if cell.attempts:
                waits[provider].append(float(cell.wait_ms))
                for exchange in cell.attempts[-1].get("exchanges") or ():
                    exchanges[provider].append(float(exchange["elapsed_ms"]))
    report: dict[str, Any] = {}
    for provider in data.PROVIDERS:
        if provider not in calls:
            continue
        entry: dict[str, Any] = {"by_outcome": {}}
        for outcome, values in sorted(calls[provider].items()):
            block: dict[str, Any] = {"n": len(values), "mean": rounded(statistics.fmean(values), 1)}
            for label, q in (("p50", 0.5), ("p90", 0.9), ("p99", 0.99)):
                estimate, low, high = stats.quantile_interval(
                    values, q, resamples=LATENCY_RESAMPLES
                )
                block[label] = {
                    "value": rounded(estimate, 1),
                    "low": rounded(low, 1),
                    "high": rounded(high, 1),
                }
            entry["by_outcome"][outcome] = block
        answered = [
            v for o in (Outcome.ANSWERED.value, Outcome.EMPTY.value) for v in calls[provider][o]
        ]
        if answered:
            entry["measured_call_ms"] = {
                "n": len(answered),
                "p50": rounded(stats.quantile(answered, 0.5), 1),
                "p90": rounded(stats.quantile(answered, 0.9), 1),
            }
        if waits[provider]:
            entry["wait_ms"] = {
                "mean": rounded(statistics.fmean(waits[provider]), 1),
                "p90": rounded(stats.quantile(waits[provider], 0.9), 1),
            }
        if exchanges[provider]:
            entry["http_exchange_ms"] = {
                "n": len(exchanges[provider]),
                "p50": rounded(stats.quantile(exchanges[provider], 0.5), 1),
                "p90": rounded(stats.quantile(exchanges[provider], 0.9), 1),
            }
        report[provider] = entry
    return report


# -------------------------------------------------------------------- credibility ---


def credibility(corpus: Corpus) -> dict[str, Any]:
    """What §10.7's signals do to the page, replayed from the signals the campaign recorded.

    The tuning campaign recorded no signals, so the tie order production produces could only be
    bounded. Here it is computed: the production page against the same fusion with the signals
    ignored, and against the best and worst order over every exact tie.
    """
    report: dict[str, Any] = {}
    for language in LANGUAGES:
        ids = [q for q in corpus.ids(language) if corpus.arms[q].planned]
        if not ids:
            continue
        refined = pages_for(corpus, "production", ids)
        plain = pages_for(corpus, "production_unrefined", ids)
        block = contrast_block(corpus, refined, plain, ids)
        differing = sum(1 for q in ids if refined[q] != plain[q])
        best: list[float] = []
        worst: list[float] = []
        actual: list[float] = []
        tie_groups = 0
        for query_id in ids:
            arms = corpus.arms[query_id]
            ordered = arms.replay.order(arms.planned, WEIGHTS, language_gate=arms.language_gate)
            groups: dict[float, list[str]] = defaultdict(list)
            for item in ordered:
                groups[item.score].append(item.key)
            tie_groups += sum(1 for keys in groups.values() if len(keys) > 1)
            grades = {
                item.key: corpus.grades.page(query_id, [item.key])[0] for item in ordered[:40]
            }
            best.append(corpus.grades.score(query_id, arrange(groups, grades, best=True)).ndcg)
            worst.append(corpus.grades.score(query_id, arrange(groups, grades, best=False)).ndcg)
            actual.append(corpus.grades.score(query_id, refined[query_id]).ndcg)
        signals = _signal_coverage(corpus, language)
        report[language] = {
            "queries": len(ids),
            "queries_where_signals_change_the_page": differing,
            "exact_tie_groups": tie_groups,
            "refined_minus_unrefined": block,
            "nDCG@10_tie_envelope": {
                "worst": rounded(statistics.fmean(worst)),
                "production": rounded(statistics.fmean(actual)),
                "best": rounded(statistics.fmean(best)),
            },
            "signals": signals,
        }
    return report


def arrange(
    groups: Mapping[float, list[str]], grades: Mapping[str, int], *, best: bool
) -> list[str]:
    """The fused order with every exact-score tie group sorted by grade — best or worst first.

    Bounds what *any* refinement of ties could do; production's own refinement is the signals'.
    """
    ordered: list[str] = []
    for score in sorted(groups, reverse=True):
        ordered.extend(sorted(groups[score], key=lambda key: grades.get(key, 0), reverse=best))
    return ordered


def _signal_coverage(corpus: Corpus, language: str) -> dict[str, Any]:
    """How often each provider reported each credibility signal."""
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for query_id in corpus.discovered(language):
        for provider, cell in corpus.arms[query_id].cells.items():
            for work in cell.works:
                bucket = counts[provider]
                bucket["works"] += 1
                if work.signals is None:
                    continue
                bucket["with_signals"] += 1
                bucket["citation_count"] += work.signals.citation_count is not None
                bucket["year"] += work.signals.year is not None
                bucket["in_doaj_true"] += work.signals.in_doaj is True
                bucket["in_doaj_false"] += work.signals.in_doaj is False
                bucket["retracted"] += bool(work.signals.retracted)
                bucket["language_check_failed"] += not work.verified
    return {provider: dict(sorted(c.items())) for provider, c in sorted(counts.items())}


# ----------------------------------------------------------------------- reranker ---


def reranker(corpus: Corpus) -> dict[str, Any]:
    """The shipping reranker over the shipping shortlist: quality, and what each call cost."""
    if not corpus.ranked:
        return {"measured": False}
    report: dict[str, Any] = {"measured": any(was_reranked(r) for r in corpus.ranked.values())}
    for language in LANGUAGES:
        ids = [q for q in corpus.ids(language) if q in corpus.ranked]
        if not ids:
            continue
        base = pages_for(corpus, "baseline", ids)
        after = pages_for(corpus, "reranked", ids)
        block = contrast_block(corpus, after, base, ids)
        calls = [call for q in ids for call in corpus.ranked[q].get("rerank_calls") or ()]
        outcomes = Counter(str(call["outcome"]) for call in calls)
        latencies = [float(call["latency_ms"]) for call in calls if call["outcome"] == "reordered"]
        entry: dict[str, Any] = {
            "queries": len(ids),
            "queries_reranked": sum(1 for q in ids if was_reranked(corpus.ranked[q])),
            "reranked_minus_baseline": block,
            "outcomes": dict(sorted(outcomes.items())),
            "candidates_without_text": sum(
                int(corpus.ranked[q].get("candidates_without_text") or 0) for q in ids
            ),
        }
        if latencies:
            entry["latency_ms"] = {
                label: {"value": rounded(est, 1), "low": rounded(low, 1), "high": rounded(high, 1)}
                for label, q in (("p50", 0.5), ("p90", 0.9), ("p99", 0.99))
                for est, low, high in [
                    stats.quantile_interval(latencies, q, resamples=LATENCY_RESAMPLES)
                ]
            }
        tokens = [int(c["input_tokens"]) for c in calls if c.get("input_tokens") is not None]
        if tokens:
            entry["input_tokens_mean"] = rounded(statistics.fmean(tokens), 1)
        agreement = 0
        for query_id in ids:
            replay = corpus.arms[query_id].production
            recorded = list(corpus.ranked[query_id]["baseline"])[: data.PAGE]
            agreement += replay == recorded
        entry["replay_matches_recorded_baseline"] = {"queries": agreement, "of": len(ids)}
        report[language] = entry
    return report


# -------------------------------------------------------------------------- router ---


def router(corpus: Corpus) -> dict[str, Any]:
    """The router's decisions and what each call cost, as metered."""
    if not corpus.router:
        return {"measured": False}
    report: dict[str, Any] = {"measured": True}
    for language in LANGUAGES:
        events = [e for e in corpus.router if e["language"] == language]
        if not events:
            continue
        decisions = [e["decision"] for e in events]
        latencies = [float(e["latency_ms"]) for e in events]
        usage = [u for e in events for u in e["usage"]]
        agree = sum(
            1
            for d in decisions
            if (d.get("detected_language") or "").casefold().startswith(language)
        )
        latin = sum(
            1
            for d in decisions
            if d["retrieval_terms"]
            and all(all(ord(ch) < 0x250 for ch in term) for term in d["retrieval_terms"])
        )
        entry: dict[str, Any] = {
            "queries": len(events),
            "degraded": sum(1 for e in events if e["degraded"]),
            "detected_language_matches": {"count": agree, "of": len(events)},
            "needs_retrieval_false": sum(1 for d in decisions if not d["needs_retrieval"]),
            "academic_rung_reachable": sum(
                1
                for d in decisions
                if d["needs_retrieval"] and (not d.get("sources") or "academic" in d["sources"])
            ),
            "with_scope_hint": sum(1 for d in decisions if d.get("scope_hint")),
            "terms_per_query": rounded(
                statistics.fmean(len(d["retrieval_terms"]) for d in decisions), 2
            ),
            "phrases_per_query": rounded(
                statistics.fmean(len(d["retrieval_phrases"]) for d in decisions), 2
            ),
            "queries_with_terms": sum(1 for d in decisions if d["retrieval_terms"]),
            "queries_with_latin_only_terms": latin,
            "latency_ms": {
                label: {"value": rounded(est, 1), "low": rounded(low, 1), "high": rounded(high, 1)}
                for label, q in (("p50", 0.5), ("p90", 0.9))
                for est, low, high in [
                    stats.quantile_interval(latencies, q, resamples=LATENCY_RESAMPLES)
                ]
            },
        }
        if usage:
            entry["tokens_per_call"] = {
                "input": rounded(statistics.fmean(u["input_tokens"] for u in usage), 1),
                "cached_input": rounded(
                    statistics.fmean(u["cached_input_tokens"] for u in usage), 1
                ),
                "output": rounded(statistics.fmean(u["output_tokens"] for u in usage), 1),
            }
        entry["calls_per_query"] = rounded(len(usage) / len(events), 3)
        report[language] = entry
    comparison = ad_hoc_comparison(corpus)
    if comparison is not None:
        report["compared_with_the_ad_hoc_prompt"] = comparison
    return report


def ad_hoc_comparison(corpus: Corpus) -> dict[str, Any] | None:
    """The shipping router's term sets against the ad hoc prompt's, question for question.

    The tuning campaign's translated-arm result rested on the ad hoc terms. If the shipping router
    produces materially different terms for the same questions, that result described a system
    nobody ships; if it produces the same ones, the result stands. Only the tuning split has both.
    """
    if corpus.split is not data.Split.TUNING or not corpus.router or not AD_HOC_TERMS.exists():
        return None
    stored = json.loads(AD_HOC_TERMS.read_text(encoding="utf-8"))
    ad_hoc = {str(item["query_id"]): item for item in stored["items"]}

    def tokens(*groups: Sequence[str]) -> set[str]:
        return {word.casefold() for group in groups for term in group for word in term.split()}

    overlaps: list[float] = []
    same_yield = 0
    for event in corpus.router:
        item = ad_hoc.get(str(event["query_id"]))
        if item is None:
            continue
        decision = event["decision"]
        theirs = tokens(item["terms"], item["phrases"])
        ours = tokens(decision["retrieval_terms"], decision["retrieval_phrases"])
        overlaps.append(len(theirs & ours) / len(theirs | ours) if theirs | ours else 1.0)
        same_yield += bool(theirs) == bool(ours)
    if not overlaps:
        return None
    mean, low, high = stats.mean_interval(overlaps)
    return {
        "queries": len(overlaps),
        "mean_token_overlap": {"mean": rounded(mean), "low": rounded(low), "high": rounded(high)},
        "both_produced_terms_or_both_did_not": same_yield,
        "reading": (
            "Jaccard overlap of the lower-cased word sets of the terms and phrases the two "
            "produced for the same question. 1.0 is the same vocabulary; the ad hoc prompt is "
            "`tools.free_stack_translation.TERM_PROMPT`."
        ),
    }


# --------------------------------------------------------------------- assembly ---


def stamp(corpus: Corpus) -> str:
    """When the evidence this report reads was last produced: the latest run's start."""
    started = [str(run["started_at"]) for run in corpus.runs]
    return max(started) if started else now().isoformat()


def analysis_set(corpus: Corpus) -> dict[str, Any]:
    """Which queries the scores rest on, and why the others are not among them.

    A query is scored only if every work pooled for it was graded (`Grades.incomplete`). Grading
    stopped when the inference account ran out of balance, in ascending query order, so the
    exclusions are set by the order of the ids and by nothing about how any arm did — but they are
    not spread evenly across disciplines, and `scored_disciplines` says which ones remain.
    """
    languages: dict[str, Any] = {}
    for language in LANGUAGES:
        found = corpus.discovered(language)
        scored = corpus.ids(language)
        if not found:
            continue
        languages[language] = {
            "queries_discovered": len(found),
            "queries_scored": len(scored),
            "queries_left_out_for_ungraded_pairs": len(found) - len(scored),
            "pairs_ungraded": sum(len(corpus.grades.ungraded(q)) for q in found),
            "scored_disciplines": dict(
                sorted(Counter(corpus.queries[q].discipline for q in scored).items())
            ),
        }
    return {
        "rule": "a query is scored only if every work pooled for it has a grade; an ungraded "
        "pair is missing evidence and is never scored as irrelevant",
        "languages": languages,
    }


def provenance(corpus: Corpus) -> dict[str, Any]:
    """The fingerprints of every input and the runs that produced them."""
    discover = [
        r for r in corpus.runs if r.get("stage") == "discover" and r["run"] in corpus.producing
    ]
    digests = sorted({str(r["retrieval_code_sha256"]) for r in discover})
    commits = sorted({str((r.get("git") or {}).get("commit")) for r in discover})
    files = {
        "calls": data.calls_path(corpus.split),
        "grades": data.grades_path(corpus.split),
        "router": data.router_path(corpus.split),
        "ranked": data.ranked_path(corpus.split),
    }
    return {
        "queries_sha256": corpus.query_digest,
        "inputs": {name: fingerprint(path) for name, path in files.items() if path.exists()},
        "runs": [
            {"run": r["run"], "stage": r["stage"], "at": r["started_at"], "network": r["network"]}
            for r in corpus.runs
        ],
        "retrieval_code_sha256": digests,
        "retrieval_code_consistent": len(digests) <= 1,
        "commits": commits,
        "now_year": corpus.now_year,
    }


def build(split_: data.Split) -> dict[str, Any]:
    """The whole report for one split."""
    corpus = Corpus(split_)
    held_out = split_ is data.Split.HELD_OUT
    document: dict[str, Any] = {
        "_set": "free-stack-v2-report",
        "_at": stamp(corpus),
        "split": split_.value,
        "_what": (
            "Held-out evaluation of the free academic stack: pre-registered tests (Holm-adjusted), "
            "estimates with uncertainty, provider coverage and latency, credibility replay."
            if held_out
            else "Tuning-set refresh of the free academic stack on the corrected harness. "
            "Exploratory: these queries chose the decisions, so nothing here confirms one."
            if corpus.calls
            else "Tuning-split router measurement: the shipping router, inside its turn, against "
            "the tuning campaign's ad hoc term prompt. No provider sweep and no grading was run "
            "on this split. Exploratory: these queries chose the decisions, so nothing here "
            "confirms one."
        ),
        "provenance": provenance(corpus),
        "queries": {lang: len(corpus.ids(lang)) for lang in LANGUAGES},
        "analysis_set": analysis_set(corpus),
        "arms": {name: arm_summary(corpus, name) for name in ARM_NAMES},
        "coverage": coverage(corpus),
        "latency": latency(corpus),
        "contribution": contributions(corpus),
        "credibility": credibility(corpus),
        "reranker": reranker(corpus),
        "router": router(corpus),
    }
    if held_out:
        document["confirmatory"] = confirmatory(corpus)
    return document


def write(split_: data.Split) -> Path:
    path = output_path(split_)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(build(split_), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=[s.value for s in data.Split], required=True)
    arguments = parser.parse_args(argv)
    try:
        path = write(data.Split(arguments.split))
    except UngradedError as error:
        print(f"the pool missed a work a page holds: {error}")  # noqa: T201 — this is a CLI
        return 1
    print(f"wrote {path}")  # noqa: T201 — this is a CLI
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
