"""The language-agnostic decision: contrasts, selection, operations and capacity (C4 close-out).

```
uv run python -m tools.free_stack_decide --split heldout
```

Deterministic and network-free. It reads the committed calls, grades and ranked orders and writes
`eval/launch/free-stack-v2/decision.json`. Every threshold and rule below is the one written in
`eval/papers/FREE_STACK_LANGUAGE_AGNOSTIC_PREREGISTRATION.md` before any score of these pages
existed; changing one here is a deviation recorded there.

**What it decides, in the order it decides it.** Operational gates (§9) remove sources that cannot
ship. The confirmatory family (§4) is five paired contrasts against the plan as shipped, Holm
adjusted. The lattice (§4) is every primary subset of the six English-language sources crossed with
two fallbacks, and §6 selects from it: the fewest sources among those non-inferior to the best, with
leave-one-discipline-out cross-validation reporting how much of the selection is the data and how
much is the same queries being read twice. The secondary decisions (§7) — the reranker's query,
credibility refinement, topic routing — follow from the reranked pages.

**Nothing here is imputed.** A query is scored only if every work on every page it is scored on
has a grade; a page that does not exist for a query is missing, not zero.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol

from eulen.knowledge.external import pacing
from eulen.knowledge.rerank import ORDERED_OUTCOMES
from tools import free_stack_data as data
from tools import free_stack_lattice as lattice
from tools import free_stack_split as split
from tools import free_stack_stats as stats
from tools.free_stack_lattice import Config
from tools.free_stack_metrics import PRIMARY, Grades
from tools.free_stack_trace import MEASURED
from tools.paths import REPOSITORY_ROOT, fingerprint, text_sha256

OUTPUT: Final = REPOSITORY_ROOT / "eval/launch/free-stack-v2/decision.json"
PREREGISTRATION: Final = (
    REPOSITORY_ROOT / "eval/papers/FREE_STACK_LANGUAGE_AGNOSTIC_PREREGISTRATION.md"
)

DELTA: Final = 0.02
"""§6: a configuration is non-inferior to the best if the upper 95 % bound of (best minus it) is
below this, and the chosen configuration must be no worse than the plan as shipped by more than
this."""

REFINEMENT_MINIMUM: Final = 0.005
"""§7 D5: credibility refinement is kept only if its lower 95 % bound is at least this."""

ROUTING_MINIMUM: Final = 0.03
"""§7 D3: a provider is routed by discipline only if its home-discipline lower bound clears this."""

AGREEMENT_FLOOR: Final = 0.70
"""§6 step 4: the share of leave-one-discipline-out folds that must select the same one."""

LATENCY_CEILING_MS: Final = 4_000
"""§9: half the 8-second descent."""

AVAILABILITY_FLOOR: Final = 0.90
"""§9: the lower 95 % Wilson bound of a provider's first-attempt measured rate."""

TEXT_CHARACTERS: Final = 300
"""§9: an abstract this long can support a citation quote."""

FALLBACK_ONLY_TEXT_SHARE: Final = 0.30
"""§9: a provider with a smaller share of citable works is fallback-only."""

PARTICIPATION_FLOOR: Final = 0.90
"""§9: the share of turns a provider must be allowed to participate in at the planning load."""

TARGET_QUERIES_PER_DAY: Final = 10_000
LOADS: Final[tuple[int, ...]] = (1_000, 10_000, 100_000)
PEAK_FACTOR: Final = 10
"""A burst of this many times the mean rate, for the peak reading of a per-second ceiling."""

PRODUCTION_ARMS: Final[tuple[str, ...]] = ("after", "english")
"""The arms shaped like a production request; the `before` arm is the legacy shape and is not what
any availability or capacity figure should describe."""

HOME_DISCIPLINES: Final[Mapping[str, tuple[str, ...]]] = {
    "pubmed": ("medicine_health",),
    "arxiv": ("engineering_cs", "mathematics_statistics", "natural_sciences"),
    "springer": (),
}
"""§7 D3: where each provider's corpus would justify routing to it."""

COST_PER_CALL_USD: Final[Mapping[str, float]] = {"openalex": 0.001}
"""Providers that bill per call, at the catalogued price (`pacing.py`, `analytics/vendors.py`)."""


def rounded(value: float, places: int = 4) -> float:
    return round(value, places)


# ------------------------------------------------------------------------ evidence ---


@dataclass(slots=True)
class Evidence:
    """Everything the decision reads, loaded once."""

    part: data.Split
    calls: dict[str, data.QueryRecord]
    events: list[dict[str, Any]]
    grades: Grades
    queries: dict[str, split.Query]
    now_year: int
    shipped: dict[str, dict[str, Any]]
    """The held-out round's ranking stage, per query: A0's reranked page, measured under the
    language check production had."""
    ranked: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)
    """The language-agnostic ranking stage, latest line per `(config, variant, query)`."""
    added: bool = False
    """Whether the later close-out's grades and ranked pages are included (`load_evidence`)."""
    enriched: bool = False
    """Whether the enrichment work's are included as well."""

    def ids(self, language: str) -> list[str]:
        return sorted(q for q in self.calls if self.calls[q].language == language)

    def discipline(self, query_id: str) -> str:
        return self.queries[query_id].discipline


class HasGrades(Protocol):
    """What the analysis-set rule reads: the grades."""

    @property
    def grades(self) -> Grades: ...


class HasDisciplines(Protocol):
    """What a clustered interval reads: which discipline a query belongs to."""

    def discipline(self, query_id: str) -> str: ...


class HasRankings(Protocol):
    """What the reranked pages are read from: the grades, the held-out round's ranking stage, and
    the language-agnostic one."""

    @property
    def grades(self) -> Grades: ...

    @property
    def shipped(self) -> Mapping[str, Mapping[str, Any]]: ...

    @property
    def ranked(self) -> Mapping[tuple[str, str, str], Mapping[str, Any]]: ...


def load_evidence(split_: data.Split, *, added: bool = False, enriched: bool = False) -> Evidence:
    """Everything the decision reads. `added` includes the later close-out's grades and ranked
    pages (the CORE / Semantic Scholar work) and `enriched` the enrichment work's; the
    language-agnostic decision includes neither."""
    calls = data.load_calls(data.calls_path(split_))
    events = [e for e in data.load_events(data.calls_path(split_)) if e.get("kind") == "call"]
    years = [
        int(e["now_year"])
        for e in data.load_events(data.runs_path())
        if e.get("stage") == "discover" and e.get("split") == split_.value
    ]
    ranked: dict[tuple[str, str, str], dict[str, Any]] = {}
    for path in data.lattice_ranked_paths(split_, added=added, enriched=enriched):
        for event in data.load_events(path):
            if event.get("kind") == "ranked":
                key = (str(event["config"]), str(event["variant"]), str(event["query_id"]))
                ranked[key] = event
    return Evidence(
        part=split_,
        calls=calls,
        events=events,
        grades=Grades(data.load_all_grades(split_, added=added, enriched=enriched)),
        queries={q.id: q for q in split.queries_of(split_.value)},
        now_year=max(years) if years else 0,
        shipped={
            str(e["query_id"]): e
            for e in data.load_events(data.ranked_path(split_))
            if e.get("kind") == "ranked"
        },
        ranked=ranked,
        added=added,
        enriched=enriched,
    )


# ---------------------------------------------------------------------------- pages ---


def fused_pages(
    evidence: Evidence, ids: Sequence[str], configs: Sequence[Config]
) -> dict[str, dict[str, list[str] | None]]:
    """`config -> query -> page` for every query in `ids`, replayed from the recorded lists."""
    pages: dict[str, dict[str, list[str] | None]] = {config.name: {} for config in configs}
    for query_id in ids:
        found = lattice.pages(evidence.calls[query_id], configs, now_year=evidence.now_year)
        for name, page in found.items():
            pages[name][query_id] = page
    return pages


def gradable(grades: Grades, query_id: str, page: Sequence[str] | None) -> bool:
    """Whether every work on `page` has a grade — a page nobody could score is not a zero."""
    return page is not None and all(grades.known(query_id, key) for key in page[: data.PAGE])


def analysis_set(
    evidence: HasGrades, ids: Sequence[str], pages: Mapping[str, Mapping[str, list[str] | None]]
) -> tuple[list[str], dict[str, int]]:
    """The queries a score may be computed on, and why the others are not among them.

    §5: a query is scored only if every work pooled for it has a grade (`Grades.incomplete`) and
    every configuration has a page for it whose works are all graded. The rule reads the grades and
    the pages alone, so what is left out cannot depend on how any configuration performed.
    """
    incomplete = evidence.grades.incomplete()
    kept: list[str] = []
    left_out: Counter[str] = Counter()
    for query_id in ids:
        if query_id in incomplete:
            left_out["pool_has_ungraded_pair"] += 1
        elif any(not gradable(evidence.grades, query_id, pages[name][query_id]) for name in pages):
            left_out["a_configurations_page_has_an_ungraded_work"] += 1
        else:
            kept.append(query_id)
    return kept, dict(sorted(left_out.items()))


def vector(
    evidence: Evidence,
    ids: Sequence[str],
    pages: Mapping[str, list[str] | None],
    metric: str = PRIMARY,
) -> list[float]:
    """One configuration's metric for every query in `ids`, in order."""
    values: list[float] = []
    for query_id in ids:
        page = pages[query_id]
        assert page is not None
        scored = evidence.grades.score(query_id, page)
        values.append(float(scored.get(metric)))
    return values


# ---------------------------------------------------------------------- statistics ---


def interval(result: stats.Paired) -> dict[str, Any]:
    return {
        "n": result.n,
        "difference": rounded(result.difference),
        "low": rounded(result.low),
        "high": rounded(result.high),
        "p_value": rounded(result.p_value, 5),
        "sd": rounded(result.sd),
        "minimum_detectable": rounded(result.minimum_detectable),
    }


def confirmatory(
    vectors: Mapping[str, Sequence[float]], ids: Sequence[str], evidence: HasDisciplines
) -> dict[str, Any]:
    """The five pre-registered contrasts against A0, Holm-adjusted as one family (§4)."""
    baseline = vectors["A0"]
    results = stats.paired_bootstrap_many(
        {name: (vectors[name], baseline) for name in lattice.CONFIRMATORY}
    )
    adjusted = stats.holm({name: result.p_value for name, result in results.items()})
    tests: dict[str, Any] = {}
    for name in lattice.CONFIRMATORY:
        result = results[name]
        clustered = stats.clustered_bootstrap(
            vectors[name], baseline, [evidence.discipline(q) for q in ids]
        )
        if not adjusted[name].rejected:
            verdict = "not confirmed"
        else:
            verdict = "confirmed" if result.difference > 0 else "contradicted"
        tests[name] = {
            "contrast": f"{name} - A0",
            **interval(result),
            "clustered": interval(clustered),
            "holm": {
                "adjusted": rounded(adjusted[name].adjusted, 5),
                "rejected": adjusted[name].rejected,
            },
            "verdict": verdict,
            "means": {
                "config": rounded(statistics.fmean(vectors[name])),
                "A0": rounded(statistics.fmean(baseline)),
            },
        }
    return {"family": "A5,A1,A2,A3,A4 against A0", "alpha": stats.ALPHA, "tests": tests}


# ------------------------------------------------------------------------ selection ---


@dataclass(frozen=True, slots=True)
class Selection:
    """What §6 steps 2–3 pick from one set of queries."""

    best: str
    non_inferior: tuple[str, ...]
    chosen: str


def tie_break(config: Config, operations: Mapping[str, Mapping[str, Any]]) -> tuple[float, float]:
    """§6 step 3: the slowest source's p90, then the calls a query costs."""
    providers = {source.rsplit("-", 1)[0] for source in config.primary}
    slowest = max(
        (operations[p]["p90_call_ms"] or 0.0 for p in providers if p in operations), default=0.0
    )
    calls = sum(operations[p]["calls_per_query"] or 0.0 for p in providers if p in operations)
    return (slowest, calls)


def select(
    vectors: Mapping[str, Sequence[float]],
    configs: Mapping[str, Config],
    operations: Mapping[str, Mapping[str, Any]],
    *,
    delta: float = DELTA,
    resamples: int = stats.BOOTSTRAP,
) -> Selection:
    """The fewest-source configuration among those non-inferior to the best (§6 steps 2–3).

    Non-inferior means the upper 95 % bound of the paired difference (best minus configuration) is
    below `delta`. Ties on size go to the lower p90 of the slowest source, then the lower quota
    burn, then the higher mean, then the name — a total order, so the selection is deterministic.
    """
    means = {name: statistics.fmean(values) for name, values in vectors.items()}
    best = min(means, key=lambda name: (-means[name], name))
    others = {name: (vectors[best], vectors[name]) for name in vectors if name != best}
    results = stats.paired_bootstrap_many(others, resamples=resamples) if others else {}
    qualified = [best, *[name for name, result in results.items() if result.high < delta]]

    def order(name: str) -> tuple[Any, ...]:
        config = configs[name]
        return (config.size, *tie_break(config, operations), -means[name], name)

    return Selection(
        best=best, non_inferior=tuple(sorted(qualified)), chosen=min(qualified, key=order)
    )


def cross_validated(
    vectors: Mapping[str, Sequence[float]],
    ids: Sequence[str],
    disciplines: Sequence[str],
    configs: Mapping[str, Config],
    operations: Mapping[str, Mapping[str, Any]],
    *,
    resamples: int = stats.BOOTSTRAP,
) -> dict[str, Any]:
    """Leave one discipline out (§6 step 4): select on the rest, score on the one left out.

    The cross-validated vector holds, for every query, the score of the configuration selected
    *without* its discipline — the honest estimate of the selection procedure, since selecting and
    scoring on the same queries flatters whatever was selected.
    """
    folds: dict[str, str] = {}
    cv_scores: dict[str, float] = {}
    for held_out in sorted(set(disciplines)):
        train = [i for i, d in enumerate(disciplines) if d != held_out]
        test = [i for i, d in enumerate(disciplines) if d == held_out]
        chosen = select(
            {name: [values[i] for i in train] for name, values in vectors.items()},
            configs,
            operations,
            resamples=resamples,
        ).chosen
        folds[held_out] = chosen
        for i in test:
            cv_scores[ids[i]] = vectors[chosen][i]
    return {
        "folds": dict(sorted(folds.items())),
        "by_query": [cv_scores[q] for q in ids],
    }


# ------------------------------------------------------------------- operations ---


def scorecard(events: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per provider: availability on the first attempt, latency, citable text and calls per query.

    Read from every recorded event of the production-shaped arms, **including each attempt of each
    call**, so first-attempt behaviour is not hidden behind the retry passes that completed the
    sweep. A provider that answers only after being asked three times is a provider that refused on
    the first, and that is what a student's turn would have met.
    """
    first: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    answered_ms: dict[str, list[float]] = defaultdict(list)
    exchanges: dict[str, list[int]] = defaultdict(list)
    works: Counter[str] = Counter()
    citable: Counter[str] = Counter()
    for event in events:
        if event.get("arm") not in PRODUCTION_ARMS:
            continue
        provider = str(event["provider"])
        cell = (str(event["arm"]), str(event["query_id"]), provider)
        first.setdefault(cell, event)
        if event["outcome"] in {o.value for o in MEASURED}:
            if event.get("call_ms") is not None:
                answered_ms[provider].append(float(event["call_ms"]))
            attempts = event.get("attempts") or ()
            if attempts:
                exchanges[provider].append(len(attempts[-1].get("exchanges") or ()))
            for work in event.get("works") or ():
                works[provider] += 1
                citable[provider] += int(work["chars"]) >= TEXT_CHARACTERS
    asked: Counter[str] = Counter()
    measured_first: Counter[str] = Counter()
    for (_arm, _query, provider), event in first.items():
        attempts = event.get("attempts") or ()
        if not attempts or event["outcome"] == "unavailable":
            continue
        asked[provider] += 1
        measured_first[provider] += attempts[0]["outcome"] in {o.value for o in MEASURED}
    card: dict[str, dict[str, Any]] = {}
    for provider in sorted(asked):
        rate, low, high = stats.wilson(measured_first[provider], asked[provider])
        latencies = answered_ms.get(provider, [])
        card[provider] = {
            "cells_asked": asked[provider],
            "first_attempt_measured": {
                "count": measured_first[provider],
                "rate": rounded(rate),
                "low": rounded(low),
                "high": rounded(high),
            },
            "p50_call_ms": rounded(stats.quantile(latencies, 0.5), 1) if latencies else None,
            "p90_call_ms": rounded(stats.quantile(latencies, 0.9), 1) if latencies else None,
            "calls_per_query": rounded(statistics.fmean(exchanges[provider]), 3)
            if exchanges.get(provider)
            else None,
            "works_returned": works[provider],
            "citable_text_share": rounded(citable[provider] / works[provider])
            if works[provider]
            else None,
        }
    return card


def capacity(card: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The share of turns each provider's pacing policy lets it take part in, at three loads.

    `pacing.POLICIES` refuses a call the moment its token is spent — nothing waits inside a turn —
    so a provider that cannot keep up is not slow, it is *absent* from that fraction of turns.
    The daily allowance and the per-second rate are read separately, and the peak reading assumes a
    burst at `PEAK_FACTOR` times the mean. A ceiling money removes is reported with what lifting it
    costs (`COST_PER_CALL_USD`).
    """
    table: dict[str, Any] = {}
    for provider, row in card.items():
        policy = pacing.POLICIES.get(provider)
        calls = row["calls_per_query"]
        if policy is None or not calls:
            continue
        rate = policy.keyed_rate_per_second or policy.rate_per_second
        per_call = max(1, policy.requests_per_call)
        entry: dict[str, Any] = {
            "policy": {
                "rate_per_second": rate,
                "requests_per_call": per_call,
                "daily_calls": policy.daily_calls,
                "burst": policy.burst,
                "single_flight": policy.single_flight,
            },
            "loads": {},
        }
        for load in LOADS:
            wanted_per_second = load / 86_400 * calls * per_call
            sustained = min(1.0, rate / wanted_per_second) if wanted_per_second else 1.0
            peak = min(1.0, rate / (wanted_per_second * PEAK_FACTOR)) if wanted_per_second else 1.0
            daily = min(1.0, policy.daily_calls / (load * calls)) if policy.daily_calls else 1.0
            cell: dict[str, Any] = {
                "sustained_participation": rounded(min(sustained, daily)),
                "peak_participation": rounded(min(peak, daily)),
            }
            unit = COST_PER_CALL_USD.get(provider)
            if unit is not None:
                cell["daily_cost_usd"] = rounded(load * calls * unit, 2)
            entry["loads"][str(load)] = cell
        table[provider] = entry
    return table


def gates(
    card: Mapping[str, Mapping[str, Any]], capacities: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """§9's four gates, per provider, and what failing each means."""
    verdicts: dict[str, dict[str, Any]] = {}
    for provider, row in card.items():
        availability = row["first_attempt_measured"]["low"] >= AVAILABILITY_FLOOR
        latency = row["p90_call_ms"] is not None and row["p90_call_ms"] <= LATENCY_CEILING_MS
        text = (row["citable_text_share"] or 0.0) >= FALLBACK_ONLY_TEXT_SHARE
        planned = capacities.get(provider, {}).get("loads", {}).get(str(TARGET_QUERIES_PER_DAY))
        participates = (
            planned is not None and planned["sustained_participation"] >= PARTICIPATION_FLOOR
        )
        verdicts[provider] = {
            "availability": availability,
            "latency": latency,
            "citable_text": text,
            "capacity_at_target": participates,
            "eligible": availability and latency,
            "sole_capable": availability and latency and participates,
            "fallback_only": not text or not participates,
        }
    return verdicts


def eligible_sources(verdicts: Mapping[str, Mapping[str, Any]]) -> frozenset[str]:
    """The sources that pass the availability and latency gates (§6 step 1)."""
    return frozenset(
        source
        for source in lattice.SOURCES
        if verdicts.get(source.rsplit("-", 1)[0], {}).get("eligible", False)
    )


# --------------------------------------------------------------------------- report ---


def provenance(evidence: Evidence) -> dict[str, Any]:
    files = {
        "calls": data.calls_path(evidence.part),
        "ranked": data.ranked_path(evidence.part),
        **{
            f"ranked_lattice{i or ''}": path
            for i, path in enumerate(
                data.lattice_ranked_paths(
                    evidence.part, added=evidence.added, enriched=evidence.enriched
                )
            )
        },
        "router": data.router_path(evidence.part),
    }
    files.update(
        {
            f"grades{i}": path
            for i, path in enumerate(
                data.grades_paths(evidence.part, added=evidence.added, enriched=evidence.enriched)
            )
        }
    )
    files.update(
        {
            f"works{path.stem.removeprefix('works-heldout').removesuffix('.jsonl')}": path
            for path in data.works_paths(evidence.part, enriched=evidence.enriched)
        }
    )
    return {
        "preregistration_sha256": text_sha256(PREREGISTRATION),
        "inputs": {
            name: fingerprint(path) for name, path in sorted(files.items()) if path.exists()
        },
        "now_year": evidence.now_year,
    }


def write(document: Mapping[str, Any], path: Path | None = None) -> Path:
    path = path if path is not None else OUTPUT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


# ----------------------------------------------------------------------- secondary ---


def contribution_by_discipline(
    evidence: Evidence,
    ids: Sequence[str],
    chosen: Config,
    catalogue: Mapping[str, Config],
    pages: Mapping[str, Mapping[str, list[str] | None]],
) -> dict[str, Any]:
    """§7 D3: what PubMed, arXiv and Springer each add to the chosen configuration, by discipline.

    The page with the provider against the page without it, both configurations taken from the
    lattice by their primary sources, so neither is a configuration nobody scored. Descriptive
    except where a provider's pre-declared home disciplines give it a rule; a provider inside the
    chosen configuration is measured by removing it, one outside by adding it, and both are signed
    so that positive means the provider helps.
    """
    if any(source.endswith("-ar") for source in chosen.primary):
        return {"measured": False, "reason": "the chosen configuration has an Arabic-native source"}
    by_primary = {
        (config.primary, config.fallback): config
        for config in catalogue.values()
        if config.name.startswith("L")
    }
    report: dict[str, Any] = {"measured": True, "providers": {}}
    for provider in ("pubmed", "arxiv", "springer"):
        source = f"{provider}-en"
        inside = source in chosen.primary
        other_primary = chosen.primary - {source} if inside else chosen.primary | {source}
        other = by_primary.get((other_primary, chosen.fallback))
        if other is None:
            continue
        with_provider, without_provider = (chosen, other) if inside else (other, chosen)
        rows: dict[str, Any] = {}
        groups: dict[str, list[str]] = defaultdict(list)
        for query_id in ids:
            groups[evidence.discipline(query_id)].append(query_id)
        home = HOME_DISCIPLINES[provider]
        for label, members in (
            ("overall", list(ids)),
            ("home", [q for d in home for q in groups[d]]),
        ):
            if len(members) < 2:
                continue
            with_v = vector(evidence, members, {q: pages[with_provider.name][q] for q in members})
            without_v = vector(
                evidence, members, {q: pages[without_provider.name][q] for q in members}
            )
            rows[label] = interval(stats.paired_bootstrap(with_v, without_v))
        report["providers"][provider] = {
            "inside_the_chosen_configuration": inside,
            "home_disciplines": list(home),
            **rows,
            "routed_by_discipline": bool(
                "home" in rows
                and rows["home"]["low"] > ROUTING_MINIMUM
                and rows.get("overall", {}).get("difference", 1.0) <= 0.0
            ),
        }
    return report


def effective_fallback(config: Config) -> list[str]:
    """What stands in when no primary source was measured.

    Nothing, when the primary set already holds an Arabic-native source: that one is asked whether
    or not English terms exist."""
    if any(source.endswith("-ar") for source in config.primary):
        return []
    return sorted(config.fallback)


def reranked_vectors(
    evidence: HasRankings, ids: Sequence[str], config: str, variant: str
) -> dict[str, list[str]] | None:
    """A configuration's reranked page for each query in `ids` that has one, all works graded.

    A page whose reranker call degraded is missing. A page with no candidates to rerank is the
    empty page the configuration produced (a provider that found nothing), and scores zero.
    """
    pages: dict[str, list[str]] = {}
    for query_id in ids:
        if config == "A0" and variant == "question":
            line = evidence.shipped.get(query_id)
        else:
            line = evidence.ranked.get((config, variant, query_id))
        if line is None:
            continue
        calls = line.get("rerank_calls") or ()
        if line.get("candidates") != 0 and (
            not calls or any(call["outcome"] not in ORDERED_OUTCOMES for call in calls)
        ):
            continue
        page = list(line["reranked"])[: data.PAGE]
        if all(evidence.grades.known(query_id, key) for key in page):
            pages[query_id] = page
    return pages or None


def reranked_section(evidence: HasRankings, ids: Sequence[str], chosen: str) -> dict[str, Any]:
    """§5 and §7: the reranked pages of every configuration the ranking stage was run for.

    Each configuration and variant is scored on the queries that have a reranked page whose works
    are all graded, contrasted with A0's reranked page (the held-out round's own ranking stage) on
    the queries both have. D4 contrasts the English representation with the question as the
    reranker's query on the chosen configuration; D5 contrasts the credibility signals withheld
    with production.
    """
    runs = sorted({(config, variant) for config, variant, _q in evidence.ranked})
    pages: dict[tuple[str, str], dict[str, list[str]]] = {}
    for key in [("A0", "question"), *runs]:
        found = reranked_vectors(evidence, ids, *key)
        if found:
            pages[key] = found
    if ("A0", "question") not in pages:
        return {"measured": False}

    def score(key: tuple[str, str], members: Sequence[str]) -> list[float]:
        return [float(evidence.grades.score(q, pages[key][q]).get(PRIMARY)) for q in members]

    def contrast(a: tuple[str, str], b: tuple[str, str]) -> dict[str, Any] | None:
        shared = [q for q in ids if q in pages.get(a, {}) and q in pages.get(b, {})]
        if len(shared) < 2:
            return None
        return {
            **interval(stats.paired_bootstrap(score(a, shared), score(b, shared))),
            "queries": len(shared),
        }

    section: dict[str, Any] = {"measured": True, "configurations": {}}
    for (config, variant), by_query in sorted(pages.items()):
        members = sorted(by_query)
        section["configurations"][f"{config}/{variant}"] = {
            "queries": len(members),
            "mean_ndcg": rounded(statistics.fmean(score((config, variant), members))),
            "against_A0": contrast((config, variant), ("A0", "question")),
        }
    d4 = contrast((chosen, "english"), (chosen, "question"))
    d5 = contrast((chosen, "question"), (chosen, "unrefined"))
    section["D4_english_query_minus_question"] = d4
    section["D5_refined_minus_unrefined"] = d5
    section["D4_switch"] = bool(d4 and d4["low"] > 0.0)
    section["D5_keep_refinement"] = bool(d5 and d5["low"] >= REFINEMENT_MINIMUM)
    return section


def reranked_selection(
    evidence: HasRankings,
    ids: Sequence[str],
    disciplines: Sequence[str],
    catalogue: Mapping[str, Config],
    allowed: frozenset[str],
    operations: Mapping[str, Mapping[str, Any]],
    *,
    resamples: int = stats.BOOTSTRAP,
) -> dict[str, Any] | None:
    """§6 applied to the reranked pages, which is the page a student sees and so governs.

    The configurations the ranking stage was run for, on the queries every one of them has a
    reranked page for (and A0's, from the held-out round's own ranking stage): the fewest sources
    among those non-inferior to the best, with leave-one-discipline-out cross-validation beside it
    and the chosen configuration's difference from A0 on the same page. A configuration with a
    source the operational gates removed is scored but not selectable, as on the fused page.
    """
    names = sorted({config for config, variant, _q in evidence.ranked if variant == "question"})
    pages = {name: reranked_vectors(evidence, ids, name, "question") for name in names}
    baseline = reranked_vectors(evidence, ids, "A0", "question")
    if not baseline or not names or any(found is None for found in pages.values()):
        return None
    shared = [q for q in ids if q in baseline and all(q in (pages[n] or {}) for n in names)]
    if len(shared) < 2:
        return None
    grades = evidence.grades
    vectors = {
        name: [float(grades.score(q, (pages[name] or {})[q]).get(PRIMARY)) for q in shared]
        for name in names
    }
    vectors["A0"] = [float(grades.score(q, baseline[q]).get(PRIMARY)) for q in shared]
    selectable = {
        name: catalogue[name]
        for name in names
        if name != "A5" and catalogue[name].sources <= allowed
    }
    if not selectable:
        return None
    picked = select(
        {n: vectors[n] for n in selectable}, selectable, operations, resamples=resamples
    )
    folds_disciplines = [disciplines[list(ids).index(q)] for q in shared]
    cv = cross_validated(
        {n: vectors[n] for n in selectable},
        shared,
        folds_disciplines,
        selectable,
        operations,
        resamples=resamples,
    )
    agreement = sum(1 for name in cv["folds"].values() if name == picked.chosen) / len(cv["folds"])
    chosen = picked.chosen
    if agreement < AGREEMENT_FLOOR:
        agreed = Counter(name for name in cv["folds"].values() if name in picked.non_inferior)
        if agreed:
            chosen = min(agreed, key=lambda name: (-agreed[name], selectable[name].size, name))
    versus = stats.paired_bootstrap(vectors[chosen], vectors["A0"], resamples=resamples)
    return {
        "queries": len(shared),
        "best": picked.best,
        "non_inferior": list(picked.non_inferior),
        "chosen": chosen,
        "agreement": rounded(agreement),
        "fold_selections": cv["folds"],
        "chosen_minus_A0": interval(versus),
        "means": {
            name: rounded(statistics.fmean(values)) for name, values in sorted(vectors.items())
        },
        "against_A0": {
            name: interval(stats.paired_bootstrap(values, vectors["A0"], resamples=resamples))
            for name, values in sorted(vectors.items())
            if name != "A0"
        },
    }


def english_guard(
    evidence: Evidence,
    catalogue: Mapping[str, Config],
    chosen: str,
    allowed: frozenset[str],
    operations: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """§8: does the chosen plan leave English students worse off, and can the data say?

    The chosen configuration is scored on the English questions beside the English plan as shipped
    (A3) and the best English configuration in the lattice, on the fused page, over the English
    questions whose pages are all graded. **The pre-registered trigger:** if the upper 95 % bound of
    (best English configuration minus chosen) is at least `DELTA`, the data cannot rule out that the
    chosen plan is materially worse for English, and the remaining English questions are to be
    graded; otherwise the English questions stay as they are and the report says how many that is.
    """
    configs = list(catalogue.values())
    ids = evidence.ids("en")
    pages = fused_pages(evidence, ids, configs)
    scored, left_out = analysis_set(evidence, ids, pages)
    report: dict[str, Any] = {
        "discovered": len(ids),
        "scored": len(scored),
        "left_out": left_out,
    }
    if len(scored) < 2:
        return {
            **report,
            "trigger": True,
            "reason": "fewer than two English questions are scoreable",
        }
    vectors = {name: vector(evidence, scored, pages[name]) for name in pages}
    selectable = {
        name: config
        for name, config in catalogue.items()
        if name not in {"A0", "A5"} and config.sources <= allowed
    }
    best = select({n: vectors[n] for n in selectable}, selectable, operations).best
    chosen_vector = vectors[chosen]
    against_best = stats.paired_bootstrap(vectors[best], chosen_vector)
    against_shipped = stats.paired_bootstrap(chosen_vector, vectors["A3"])
    shown: dict[str, dict[str, list[str]]] = {
        name: reranked_vectors(evidence, scored, name, "question") or {} for name in (chosen, "A3")
    }
    together = [q for q in scored if all(q in found for found in shown.values())]
    reranked: dict[str, Any] = {"measured": False}
    if len(together) >= 2:
        mine = [float(evidence.grades.score(q, shown[chosen][q]).get(PRIMARY)) for q in together]
        theirs = [float(evidence.grades.score(q, shown["A3"][q]).get(PRIMARY)) for q in together]
        reranked = {
            "measured": True,
            "queries": len(together),
            "chosen_minus_the_english_plan_as_shipped": interval(
                stats.paired_bootstrap(mine, theirs)
            ),
            "means": {
                "chosen": rounded(statistics.fmean(mine)),
                "shipped_english_plan_A3": rounded(statistics.fmean(theirs)),
            },
        }
    return {
        **report,
        "reranked": reranked,
        "best_english_configuration": best,
        "best_minus_chosen": interval(against_best),
        "chosen_minus_the_english_plan_as_shipped": interval(against_shipped),
        "means": {
            "chosen": rounded(statistics.fmean(chosen_vector)),
            "best": rounded(statistics.fmean(vectors[best])),
            "shipped_english_plan_A3": rounded(statistics.fmean(vectors["A3"])),
        },
        "disciplines": dict(sorted(Counter(evidence.discipline(q) for q in scored).items())),
        "trigger": bool(against_best.high >= DELTA),
    }


def replication_v1() -> dict[str, Any]:
    """R1 (§7): OpenAlex asked in English against in Arabic, on the 50 Arabic tuning questions.

    From the retained v1 evidence and grades, complete-case, descriptive: the terms there came from
    the tuning campaign's ad hoc prompt and the lists predate the provider fixes, so it informs no
    rule. It is the one place the central contrast can be read on data collected independently of
    the held-out round.
    """
    root = REPOSITORY_ROOT / "eval/papers"
    raw = root / "free-stack-raw-v1.jsonl"
    translated = root / "free-stack-translated-raw-v1.jsonl"
    graded = root / "free-stack-grades-v1.jsonl"
    if not (raw.exists() and translated.exists() and graded.exists()):
        return {"measured": False}

    def rows(path: Path) -> list[dict[str, Any]]:
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ][1:]

    grades = Grades({(str(r["query_id"]), str(r["key"])): int(r["grade"]) for r in rows(graded)})
    arabic = {
        str(r["query_id"]): [w["key"] for w in r["per_provider"].get("openalex", [])][: data.PAGE]
        for r in rows(raw)
        if r["arm"] == "after" and r["language"] == "ar"
    }
    english = {
        str(r["query_id"]): [w["key"] for w in r["per_provider"].get("openalex", [])][: data.PAGE]
        for r in rows(translated)
    }
    members = sorted(
        q
        for q in arabic.keys() & english.keys()
        if all(grades.known(q, k) for k in (*arabic[q], *english[q]))
    )
    if len(members) < 2:
        return {"measured": False}
    if all(arabic[q] == english[q] for q in members):
        return {
            "measured": False,
            "reason": (
                "the v1 translated arm's OpenAlex list is the `after` arm's Arabic one "
                "(`tools/free_stack_translation.py`: the campaign's own OpenAlex Arabic results "
                "plus four providers asked live in translated terms), so OpenAlex was never asked "
                "in English in v1 and the contrast has nothing to compare"
            ),
            "queries": len(members),
        }
    en_v = [float(grades.score(q, english[q]).get(PRIMARY)) for q in members]
    ar_v = [float(grades.score(q, arabic[q]).get(PRIMARY)) for q in members]
    return {
        "measured": True,
        "queries": len(members),
        "english_minus_arabic": interval(stats.paired_bootstrap(en_v, ar_v)),
        "means": {
            "english": rounded(statistics.fmean(en_v)),
            "arabic": rounded(statistics.fmean(ar_v)),
        },
    }


# ------------------------------------------------------------------------- assembly ---


def build(split_: data.Split) -> dict[str, Any]:
    """The whole decision, from the committed evidence."""
    evidence = load_evidence(split_)
    catalogue = {config.name: config for config in lattice.everything()}
    configs = list(catalogue.values())
    card = scorecard(evidence.events)
    capacities = capacity(card)
    verdicts = gates(card, capacities)
    allowed = eligible_sources(verdicts)

    ids = evidence.ids("ar")
    pages = fused_pages(evidence, ids, configs)
    scored, left_out = analysis_set(evidence, ids, pages)
    document: dict[str, Any] = {
        "_set": "free-stack-v2-decision",
        "split": split_.value,
        "operations": {"scorecard": card, "capacity": capacities, "gates": verdicts},
        "analysis_set": {
            "arabic": {"discovered": len(ids), "scored": len(scored), "left_out": left_out},
        },
        "provenance": provenance(evidence),
        "replication_v1": replication_v1(),
    }
    if len(scored) < 2:
        document["decision"] = {
            "decided": False,
            "reason": "fewer than two Arabic queries are scoreable",
        }
        return document

    vectors = {config.name: vector(evidence, scored, pages[config.name]) for config in configs}
    document["confirmatory"] = confirmatory(vectors, scored, evidence)

    selectable = {
        name: config
        for name, config in catalogue.items()
        if name not in {"A0", "A5"} and config.sources <= allowed
    }
    if not selectable:
        document["decision"] = {
            "decided": False,
            "reason": "no configuration is made only of sources that pass the operational gates",
        }
        return document
    operations = {
        p: {"p90_call_ms": row["p90_call_ms"], "calls_per_query": row["calls_per_query"]}
        for p, row in card.items()
    }
    chosen_selection = select({n: vectors[n] for n in selectable}, selectable, operations)
    disciplines = [evidence.discipline(q) for q in scored]
    cv = cross_validated(
        {n: vectors[n] for n in selectable}, scored, disciplines, selectable, operations
    )
    folds = cv["folds"]
    agreement = sum(1 for name in folds.values() if name == chosen_selection.chosen) / len(folds)
    chosen = chosen_selection.chosen
    if agreement < AGREEMENT_FLOOR:
        agreed = Counter(name for name in folds.values() if name in chosen_selection.non_inferior)
        if agreed:
            chosen = min(agreed, key=lambda name: (-agreed[name], selectable[name].size, name))
    cv_versus_a0 = stats.paired_bootstrap(cv["by_query"], vectors["A0"])
    versus_a0 = stats.paired_bootstrap(vectors[chosen], vectors["A0"])
    ranked = sorted(selectable, key=lambda n: (-statistics.fmean(vectors[n]), n))
    document["selection"] = {
        "best": chosen_selection.best,
        "non_inferior": list(chosen_selection.non_inferior),
        "chosen": chosen,
        "sources": sorted(selectable[chosen].primary),
        "fallback": sorted(selectable[chosen].fallback),
        "cross_validation": {
            "fold_selections": folds,
            "agreement": rounded(agreement),
            "agreement_floor": AGREEMENT_FLOOR,
            "cross_validated_minus_A0": interval(cv_versus_a0),
        },
        "chosen_minus_A0": interval(versus_a0),
        "top_ten": [
            {
                "config": n,
                "mean_ndcg": rounded(statistics.fmean(vectors[n])),
                "sources": selectable[n].size,
            }
            for n in ranked[:10]
        ],
        "best_by_size": {
            str(size): next((n for n in ranked if selectable[n].size == size), None)
            for size in range(1, len(lattice.EN_SOURCES) + 1)
        },
        "means": {n: rounded(statistics.fmean(vectors[n])) for n in sorted(vectors)},
    }
    document["decision"] = {
        "decided": True,
        "chosen": chosen,
        "D1_language_agnostic_retrieval": bool(versus_a0.low > -DELTA),
        "D2_sources": sorted(selectable[chosen].primary),
        "fallback": effective_fallback(selectable[chosen]),
    }
    document["topic_routing"] = contribution_by_discipline(
        evidence, scored, selectable[chosen], catalogue, pages
    )
    final = reranked_selection(evidence, scored, disciplines, catalogue, allowed, operations)
    governing = final["chosen"] if final else chosen
    document["reranked_selection"] = final
    document["reranked"] = reranked_section(evidence, scored, governing)
    if final:
        document["english_guard"] = english_guard(
            evidence, catalogue, governing, allowed, operations
        )
        document["decision"] = {
            "decided": True,
            "chosen": governing,
            "chosen_on_the_fused_page": chosen,
            "the_reranked_page_governs": True,
            "D1_language_agnostic_retrieval": bool(final["chosen_minus_A0"]["low"] > -DELTA),
            "D2_sources": sorted(catalogue[governing].primary),
            "fallback": effective_fallback(catalogue[governing]),
            "D3_routed_by_discipline": sorted(
                provider
                for provider, row in (document["topic_routing"].get("providers") or {}).items()
                if row["routed_by_discipline"]
            ),
            "D4_reranker_query": "english" if document["reranked"].get("D4_switch") else "question",
            "D5_the_rule_keeps_the_refinement": bool(
                document["reranked"].get("D5_keep_refinement")
            ),
        }
    return document


__all__ = [
    "AGREEMENT_FLOOR",
    "DELTA",
    "Evidence",
    "Selection",
    "analysis_set",
    "build",
    "capacity",
    "confirmatory",
    "contribution_by_discipline",
    "cross_validated",
    "effective_fallback",
    "eligible_sources",
    "english_guard",
    "fused_pages",
    "gates",
    "load_evidence",
    "provenance",
    "replication_v1",
    "reranked_section",
    "reranked_selection",
    "reranked_vectors",
    "scorecard",
    "select",
    "vector",
    "write",
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=[s.value for s in data.Split], required=True)
    arguments = parser.parse_args(argv)
    path = write(build(data.Split(arguments.split)))
    print(f"wrote {path}")  # noqa: T201 — this is a CLI
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
