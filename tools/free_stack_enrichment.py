"""Best-effort enrichment above A4, and a rerank depth per language (sealed set, C4 close-out).

```
uv run python -m tools.free_stack_enrichment plan --language ar|en     # what the ranking stage runs
uv run python -m tools.free_stack_enrichment report --split confirm    # the analysis
```

`eval/papers/FREE_STACK_ENRICHMENT_PREREGISTRATION.md` and its deviations define everything here;
this module is those documents as code, and changing it is a deviation.

**What it models.** The rung consults A4's providers as the baseline and, beside them, one
*enrichment unit* per provider that fails the availability gate (CORE, Semantic Scholar). A unit is
fused in only if every consultation of it answered by the end of the fan-out, and the fan-out ends
`grace` after the baseline has — so the page for a query is the page of the *arrival state* (which
units were delivered), and the replay of the recorded timings says which state each query would have
been in. Nothing is asked again: the lists, the grades and the rankings are recorded, and the
timings are the recorded attempts.

**Depths are measured, not derived.** The pre-registration derived the page at another depth from
the 80-deep one and checked the derivation first; it failed (deviation D1: the shortlist is counted
in passages, and the hosted reranker is not deterministic), and that failure is reported here as
`derivation_check`. The depths in `DEPTH_GRID` are ranked live, one variant each.
"""

from __future__ import annotations

import argparse
import itertools
import json
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from eulen.knowledge.external import pacing
from eulen.knowledge.rerank import ORDERED_OUTCOMES
from tools import free_stack_data as data
from tools import free_stack_decide as decide
from tools import free_stack_lattice as lattice
from tools import free_stack_rank as rank
from tools import free_stack_stats as stats
from tools import free_stack_topology as topology
from tools.free_stack_metrics import PRIMARY
from tools.paths import REPOSITORY_ROOT, fingerprint

PREREGISTRATION: Final = REPOSITORY_ROOT / "eval/papers/FREE_STACK_ENRICHMENT_PREREGISTRATION.md"
OUTPUT_DIRECTORY: Final = topology.OUTPUT_DIRECTORY

SEED: Final = 20261002
"""§5.4: the bootstrap seed."""

UNITS: Final[tuple[str, ...]] = ("core", "semanticscholar")
"""The enrichment units, in the order the plan table names them."""

BASELINE: Final[Mapping[str, tuple[str, ...]]] = {
    "ar": ("crossref-en", "openalex-ar", "openalex-en"),
    "en": ("crossref-en", "openalex-en"),
}
"""A4's sources for a question in each language."""

SHIPPING_DEPTH: Final = 40
VARIANT_OF_DEPTH: Final[Mapping[int, str]] = {
    20: "depth20",
    30: "depth30",
    40: "question",
    60: "depth60",
    80: "deep",
    120: "depth120",
}
"""The ranking variant that records each depth."""

DEPTH_GRID: Final[Mapping[str, tuple[int, ...]]] = {"ar": (40, 60, 80, 120), "en": (20, 30, 40)}
"""Deviation D1: the depths measured, per language."""

GRACES_MS: Final[tuple[int, ...]] = (0, 250, 500, 1_000, 1_500, 2_000)
"""§6.2."""

ADDED_LATENCY_P90_MS: Final = 500.0
"""§6.3: the most the 90th percentile of the wait for enrichment may add to a turn."""

TIE: Final = 0.001
"""§6.3: a difference of means under this is a tie, broken to the smaller grace."""

PREFIX_TOLERANCE: Final = 0.02
"""§5.2: the share of queries whose derived top ten may differ from the recorded one."""

RERANK_LATENCY_SHARE: Final = 0.5
"""§7.3: the reranker's p90 at its deepest recorded shortlist may use this much of its timeout."""

REGISTERED_RERANK_TIMEOUT_SECONDS: Final = 3.0
"""The timeout §7.3's bound is half of, as pre-registered — "half its timeout (1.5 s)".

Frozen with the design rather than read from the live setting: `retrieval_reranker_timeout_seconds`
moved to 5.0 s on 2026-10-21 (`eval/launch/rerank_latency.json`), and a pre-registered rule
whose number followed the configuration would no longer be the rule that was registered, nor
reproduce the committed analysis."""

LANGUAGES: Final[tuple[str, ...]] = ("ar", "en")


# --------------------------------------------------------------------------- states ---


def unit_sources(unit: str, language: str) -> tuple[str, ...]:
    """The lists one unit contributes: English always, and Arabic too for an Arabic question."""
    return (f"{unit}-en",) if language == "en" else (f"{unit}-ar", f"{unit}-en")


def state_config(language: str, delivered: Iterable[str]) -> str:
    """The family configuration of an arrival state: A4 plus the delivered units."""
    chosen = set(delivered)
    sources = list(BASELINE[language])
    for unit in UNITS:
        if unit in chosen:
            sources.extend(unit_sources(unit, language))
    return lattice.family_config(sources).name


def arrival_states() -> tuple[frozenset[str], ...]:
    """Every subset of the units, none first."""
    return tuple(
        frozenset(chosen)
        for size in range(len(UNITS) + 1)
        for chosen in itertools.combinations(UNITS, size)
    )


def plan(language: str) -> dict[str, list[str]]:
    """What the ranking stage must run, by variant (§5.1 and deviation D1).

    The both page at the shipping depth, and every state's page at each depth of the grid that has
    not been ranked: the A4 page's shipping and eighty-deep lines exist already, the other
    states' shipping lines too. Commands read this, so the evidence is made by the plan it is
    reproduced from.
    """
    states = arrival_states()
    nothing: frozenset[str] = frozenset()
    everything = frozenset(UNITS)
    runs: dict[str, list[str]] = {}
    for depth in DEPTH_GRID[language]:
        variant = VARIANT_OF_DEPTH[depth]
        if depth == SHIPPING_DEPTH:
            runs[variant] = [state_config(language, everything)]
        elif depth == rank.DEEP_CANDIDATES and language == "ar":
            runs[variant] = [state_config(language, s) for s in states if s != nothing]
        else:
            runs[variant] = [state_config(language, s) for s in states]
    return runs


# ---------------------------------------------------------------------------- pages ---


def usable(line: Mapping[str, Any] | None) -> bool:
    """A ranked line whose every reranker call reordered (or that had nothing to rerank)."""
    if line is None:
        return False
    calls = line.get("rerank_calls") or ()
    return line.get("candidates") == 0 or (
        bool(calls) and all(call["outcome"] in ORDERED_OUTCOMES for call in calls)
    )


class Pages:
    """One language's recorded reranked pages, by arrival state and depth."""

    def __init__(self, evidence: decide.Evidence, language: str) -> None:
        self.evidence = evidence
        self.language = language
        self.ids = evidence.ids(language)

    def line(self, state: frozenset[str], depth: int, query_id: str) -> Mapping[str, Any] | None:
        key = (state_config(self.language, state), VARIANT_OF_DEPTH[depth], query_id)
        line = self.evidence.ranked.get(key)
        return line if usable(line) else None

    def page(self, state: frozenset[str], depth: int, query_id: str) -> list[str] | None:
        line = self.line(state, depth, query_id)
        return None if line is None else list(line["reranked"])[: data.PAGE]

    def score(self, state: frozenset[str], depth: int, query_id: str) -> float | None:
        page = self.page(state, depth, query_id)
        if page is None or not all(self.evidence.grades.known(query_id, key) for key in page):
            return None
        return float(self.evidence.grades.score(query_id, page).get(PRIMARY))


def derived_page(fused: Sequence[str], deep: Sequence[str], depth: int) -> list[str]:
    """The ranked list reranking `depth` works would give, if it were derived from the 80-deep one.

    The pre-registration's §5.2 derivation, kept to report that it fails: the reranked first
    `depth` are `deep`'s head restricted to the fused first `depth`, then the rest of the fused
    order.
    """
    present = set(deep)
    order = [key for key in fused if key in present]
    head = deep[: min(rank.DEEP_CANDIDATES, len(deep))]
    inside = set(order[:depth])
    return [key for key in head if key in inside] + order[depth:]


def derivation_check(evidence: decide.Evidence, language: str) -> dict[str, Any]:
    """§5.2: the depth-40 page derived from the depth-80 order against the recorded depth-40 page,
    and the same pair where both calls were given one input (the reranker's own noise)."""
    pages = Pages(evidence, language)
    state: frozenset[str] = frozenset()
    config = state_config(language, state)
    derived_same = derived_total = same_input = same_input_total = 0
    for query_id in pages.ids:
        shipping = pages.line(state, SHIPPING_DEPTH, query_id)
        deep = pages.line(state, rank.DEEP_CANDIDATES, query_id)
        if shipping is None or deep is None:
            continue
        recorded = list(shipping["reranked"])[: data.PAGE]
        passages = (
            shipping["rerank_calls"][0]["candidates"],
            deep["rerank_calls"][0]["candidates"],
        )
        if passages[0] == passages[1] and passages[0] <= SHIPPING_DEPTH:
            same_input_total += 1
            same_input += recorded == list(deep["reranked"])[: data.PAGE]
        record = evidence.calls[query_id]
        fused = lattice.pages(
            record, [lattice.lookup(config)], now_year=evidence.now_year, depth=10**6
        )[config]
        derived_total += 1
        derived = derived_page(fused or [], list(deep["reranked"]), SHIPPING_DEPTH)[: data.PAGE]
        derived_same += recorded == derived
    differ = 1.0 - derived_same / derived_total if derived_total else None
    return {
        "compared": derived_total,
        "derived_top_ten_identical": derived_same,
        "derived_top_ten_differ_share": None if differ is None else decide.rounded(differ),
        "holds": differ is not None and differ <= PREFIX_TOLERANCE,
        "noise_floor": {
            "same_input_pairs": same_input_total,
            "top_ten_identical": same_input,
        },
    }


# ---------------------------------------------------------------------------- timing ---


@dataclass(frozen=True, slots=True)
class Timing:
    """One query's recorded timings: when A4 finished and when each unit did."""

    baseline_ms: float
    units: Mapping[str, tuple[float, bool]]
    """Per unit: `(completion_ms, answered)` — every consultation of it answered, and the last did
    so at `completion_ms` (an unanswered unit's is when its last try ended)."""


def source_arms(language: str) -> dict[str, tuple[str, str]]:
    """`source -> (arm, provider)`: where each list was recorded (`lattice.source_cells`)."""
    if language == "ar":
        return {
            "openalex-ar": ("after", "openalex"),
            "openalex-en": ("english", "openalex"),
            "crossref-en": ("after", "crossref"),
        }
    return {"openalex-en": ("after", "openalex"), "crossref-en": ("after", "crossref")}


def timings(split_: data.Split) -> dict[str, Timing]:
    """The recorded timings of every query that has A4's cells and at least one unit's.

    The *first* event of a cell is the cell: a retry the campaign made later (`--retry-unmeasured`)
    is not what a turn would have met. A cell's time is the production policy's reading of its
    attempts (`topology.completion_ms`), capped at the provider's share of the turn.
    """
    first: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for event in topology.current_events(split_):
        if event.get("arm") in topology.ARMS:
            key = (str(event["arm"]), str(event["query_id"]), str(event["provider"]))
            first.setdefault(key, event)
    queries = {(str(event["query_id"]), str(event["language"])) for event in first.values()}

    def completion(arm: str, query_id: str, provider: str) -> tuple[float, bool] | None:
        event = first.get((arm, query_id, provider))
        if event is None or event["outcome"] == "unavailable" or not event.get("attempts"):
            return None
        delay = (
            pacing.POLICIES[provider].retry_delay_seconds(authenticated=True) * 1000.0
            if provider in pacing.POLICIES
            else 0.0
        )
        elapsed, answered = topology.completion_ms(
            event, attempts=topology.attempts_allowed(provider), delay_ms=delay
        )
        return min(elapsed, float(topology.SHARE_MS)), answered and elapsed <= topology.SHARE_MS

    found: dict[str, Timing] = {}
    for query_id, language in sorted(queries):
        if language not in LANGUAGES:
            continue
        baseline = [
            completion(arm, query_id, provider) for arm, provider in source_arms(language).values()
        ]
        if any(item is None for item in baseline):
            continue
        units: dict[str, tuple[float, bool]] = {}
        for unit in UNITS:
            parts = [
                completion("added-" + source.rsplit("-", 1)[1], query_id, unit)
                for source in unit_sources(unit, language)
            ]
            present = [part for part in parts if part is not None]
            if present:
                units[unit] = (max(part[0] for part in present), all(part[1] for part in present))
        if units:
            baseline_ms = max(item[0] for item in baseline if item is not None)
            found[query_id] = Timing(baseline_ms=baseline_ms, units=units)
    return found


def deliver(timing: Timing, grace_ms: float) -> tuple[frozenset[str], float]:
    """`(delivered units, added wait)` for one query at one grace (§4)."""
    finished = max((done for done, _ok in timing.units.values()), default=0.0)
    share = float(topology.SHARE_MS)
    fan_out = min(max(timing.baseline_ms, finished), timing.baseline_ms + grace_ms, share)
    got = frozenset(unit for unit, (done, ok) in timing.units.items() if ok and done <= fan_out)
    return got, max(0.0, fan_out - timing.baseline_ms)


# --------------------------------------------------------------------------- analysis ---


def analysis_set(pages: Pages, clocks: Mapping[str, Timing]) -> tuple[list[str], dict[str, Any]]:
    """The queries every page §6 and §7 read is ranked and graded for, and why others are out."""
    incomplete = pages.evidence.grades.incomplete()
    kept: list[str] = []
    left_out = {"pool_incomplete": 0, "no_timing": 0, "a_page_is_missing_or_ungraded": 0}
    for query_id in pages.ids:
        if query_id in incomplete:
            left_out["pool_incomplete"] += 1
        elif query_id not in clocks or set(clocks[query_id].units) != set(UNITS):
            left_out["no_timing"] += 1
        elif any(
            pages.score(state, depth, query_id) is None
            for state in arrival_states()
            for depth in DEPTH_GRID[pages.language]
        ):
            left_out["a_page_is_missing_or_ungraded"] += 1
        else:
            kept.append(query_id)
    return kept, {"questions": len(pages.ids), "analysed": len(kept), "left_out": left_out}


class Values:
    """Per-query scores by arrival state and depth, over one language's analysis set."""

    def __init__(self, pages: Pages, ids: Sequence[str]) -> None:
        self.ids = list(ids)
        self.by_depth: dict[tuple[frozenset[str], int], list[float]] = {
            (state, depth): [float(pages.score(state, depth, q) or 0.0) for q in ids]
            for state in arrival_states()
            for depth in DEPTH_GRID[pages.language]
        }

    def policy(
        self, clocks: Mapping[str, Timing], grace_ms: float, depth: int
    ) -> tuple[list[float], list[float]]:
        """The scores the policy gives at this grace and depth, and the wait it adds."""
        scores: list[float] = []
        waits: list[float] = []
        for index, query_id in enumerate(self.ids):
            got, wait = deliver(clocks[query_id], grace_ms)
            scores.append(self.by_depth[(got, depth)][index])
            waits.append(wait)
        return scores, waits


def enrichment_section(values: Values, clocks: Mapping[str, Timing], seed: int) -> dict[str, Any]:
    """§6: N1, the grace curve, harm, at the shipping depth."""
    nothing: frozenset[str] = frozenset()
    everything = frozenset(UNITS)
    base = values.by_depth[(nothing, SHIPPING_DEPTH)]
    section: dict[str, Any] = {
        "A4": decide.rounded(statistics.fmean(base)),
        "n1_both_minus_A4": decide.interval(
            stats.paired_bootstrap(values.by_depth[(everything, SHIPPING_DEPTH)], base, seed=seed)
        ),
        "each_minus_A4": {
            unit: decide.interval(
                stats.paired_bootstrap(
                    values.by_depth[(frozenset({unit}), SHIPPING_DEPTH)], base, seed=seed
                )
            )
            for unit in UNITS
        },
        "graces": {},
    }
    for grace in GRACES_MS:
        got, waits = values.policy(clocks, grace, SHIPPING_DEPTH)
        delivered = [deliver(clocks[q], grace)[0] for q in values.ids]
        losses = [a - b for a, b in zip(got, base, strict=True)]
        section["graces"][str(grace)] = {
            "mean": decide.rounded(statistics.fmean(got)),
            "minus_A4": decide.interval(stats.paired_bootstrap(got, base, seed=seed)),
            "added_wait_ms": {
                "p50": decide.rounded(stats.quantile(waits, 0.5), 1),
                "p90": decide.rounded(stats.quantile(waits, 0.9), 1),
            },
            "delivered_share": {
                unit: decide.rounded(sum(unit in state for state in delivered) / len(delivered))
                for unit in UNITS
            },
            "worse_than_A4_by_more_than_0.05": decide.rounded(
                sum(loss < -0.05 for loss in losses) / len(losses)
            ),
            "worst_loss": decide.rounded(min(losses)),
        }
    return section


def choose_grace(per_language: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """§6.3."""
    admissible: list[int] = []
    for grace in GRACES_MS:
        rows = [per_language[language]["graces"][str(grace)] for language in per_language]
        if all(
            row["minus_A4"]["low"] > 0.0 and row["added_wait_ms"]["p90"] <= ADDED_LATENCY_P90_MS
            for row in rows
        ):
            admissible.append(grace)
    if not admissible:
        return {
            "admissible": [],
            "chosen": None,
            "reason": "no grace gains in both languages inside the wait budget",
        }
    means = {
        grace: statistics.fmean(
            per_language[language]["graces"][str(grace)]["mean"] for language in per_language
        )
        for grace in admissible
    }
    best = max(means.values())
    chosen = min(grace for grace, mean in means.items() if best - mean < TIE)
    return {
        "admissible": admissible,
        "means": {str(grace): decide.rounded(mean) for grace, mean in means.items()},
        "chosen": chosen,
    }


def depth_section(
    values: Values,
    clocks: Mapping[str, Timing],
    grace: int | None,
    language: str,
    seed: int,
    *,
    within_latency: Iterable[int] | None = None,
) -> dict[str, Any]:
    """§7, D1 and D2: the depth curve on the policy pages at `grace` (A4's alone if there is none).

    A depth qualifies only if it gains after correction **and** its reranker latency is inside the
    bound (`within_latency`, from `rerank_latency`).
    """
    grid = DEPTH_GRID[language]
    columns = {
        depth: (
            values.by_depth[(frozenset(), depth)]
            if grace is None
            else values.policy(clocks, grace, depth)[0]
        )
        for depth in grid
    }
    contrasts = {
        str(depth): stats.paired_bootstrap(columns[depth], columns[SHIPPING_DEPTH], seed=seed)
        for depth in grid
        if depth != SHIPPING_DEPTH
    }
    corrected = stats.holm({name: result.p_value for name, result in contrasts.items()})
    qualifying = [
        int(name)
        for name, result in contrasts.items()
        if result.difference > 0.0
        and corrected[name].rejected
        and (within_latency is None or int(name) in set(within_latency))
    ]
    means = {depth: statistics.fmean(columns[depth]) for depth in grid}
    chosen = (
        max(qualifying, key=lambda depth: (means[depth], -depth)) if qualifying else SHIPPING_DEPTH
    )
    return {
        "pages": "A4 alone" if grace is None else "policy",
        "means": {str(depth): decide.rounded(mean) for depth, mean in means.items()},
        "minus_forty": {
            name: {
                **decide.interval(result),
                "holm_adjusted_p": decide.rounded(corrected[name].adjusted, 5),
            }
            for name, result in contrasts.items()
        },
        "chosen": chosen,
    }


def rerank_latency(evidence: decide.Evidence, language: str) -> dict[str, Any]:
    """§7.3 (deviation D2): the reranker's own p90 at each depth of the grid, over every recorded
    call, and which depths stay inside the bound."""
    bound = REGISTERED_RERANK_TIMEOUT_SECONDS * 1000.0 * RERANK_LATENCY_SHARE
    by_depth: dict[str, Any] = {}
    for depth in DEPTH_GRID[language]:
        variant = VARIANT_OF_DEPTH[depth]
        latencies = [
            float(call["latency_ms"])
            for (_config, kind, query_id), line in evidence.ranked.items()
            if kind == variant and evidence.queries[query_id].language == language
            for call in line.get("rerank_calls") or ()
            if call.get("outcome") == "reordered" and call.get("latency_ms") is not None
        ]
        p90 = stats.quantile(latencies, 0.9) if latencies else None
        by_depth[str(depth)] = {
            "calls": len(latencies),
            "p90_ms": None if p90 is None else decide.rounded(p90, 1),
            "within": p90 is not None and p90 <= bound,
        }
    return {
        "bound_ms": bound,
        "note": (
            "taken with eight ranking jobs in parallel: an upper bound on one request's latency "
            "(deviation D2)"
        ),
        "by_depth": by_depth,
    }


def corroboration(language: str) -> dict[str, Any]:
    """§8: fused-page `A4 + both - A4` on the held-out set, from grades that already exist."""
    evidence = decide.load_evidence(data.Split.HELD_OUT, added=True)
    ids = [q for q in evidence.ids(language) if q not in evidence.grades.incomplete()]
    full, none = state_config(language, UNITS), state_config(language, ())
    mine: list[float] = []
    base: list[float] = []
    for query_id in ids:
        found = lattice.pages(
            evidence.calls[query_id],
            [lattice.lookup(full), lattice.lookup(none)],
            now_year=evidence.now_year,
        )
        page_full, page_none = found[full], found[none]
        if page_full is None or page_none is None:
            continue
        if all(evidence.grades.known(query_id, key) for key in [*page_full, *page_none]):
            mine.append(float(evidence.grades.score(query_id, page_full).get(PRIMARY)))
            base.append(float(evidence.grades.score(query_id, page_none).get(PRIMARY)))
    if len(base) < 2:
        return {"measured": False}
    return {
        "measured": True,
        "both_minus_A4_fused_page": decide.interval(stats.paired_bootstrap(mine, base, seed=SEED)),
    }


# ------------------------------------------------------------------------------ build ---


def build(split_: data.Split) -> dict[str, Any]:
    evidence = decide.load_evidence(split_, added=True, enriched=True)
    clocks = timings(split_)
    per_language: dict[str, dict[str, Any]] = {}
    values: dict[str, Values] = {}
    check: dict[str, Any] = {}
    for language in LANGUAGES:
        pages = Pages(evidence, language)
        ids, accounting = analysis_set(pages, clocks)
        values[language] = Values(pages, ids)
        per_language[language] = {
            "analysis_set": accounting,
            **enrichment_section(values[language], clocks, SEED),
            "reranker": rerank_latency(evidence, language),
            "held_out_corroboration": corroboration(language),
        }
        check[language] = derivation_check(evidence, language)
    selection = choose_grace(per_language)
    for language in LANGUAGES:
        within = [
            int(depth)
            for depth, row in per_language[language]["reranker"]["by_depth"].items()
            if row["within"]
        ]
        per_language[language]["depth_curve"] = depth_section(
            values[language], clocks, selection["chosen"], language, SEED, within_latency=within
        )
        per_language[language]["depth_curve_A4_alone"] = depth_section(
            values[language], clocks, None, language, SEED, within_latency=within
        )
    depths = {language: per_language[language]["depth_curve"]["chosen"] for language in LANGUAGES}
    return {
        "_set": "free-stack-enrichment",
        "split": split_.value,
        "preregistration": fingerprint(PREREGISTRATION),
        "deviations": fingerprint(DEVIATIONS),
        "inputs": decide.provenance(evidence)["inputs"],
        "units": list(UNITS),
        "derivation_check": check,
        "selection": selection,
        "decision": {
            "enrichment_default": "on" if selection["chosen"] is not None else "off",
            "grace_ms": selection["chosen"],
            "rerank_depth": depths,
            "chosen_depths_within_the_reranker_latency_bound": all(
                per_language[language]["reranker"]["by_depth"][str(depths[language])]["within"]
                for language in LANGUAGES
            ),
        },
        "languages": per_language,
    }


DEVIATIONS: Final = REPOSITORY_ROOT / "eval/papers/FREE_STACK_ENRICHMENT_DEVIATIONS.md"


def write(document: Mapping[str, Any], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def output_path(split_: data.Split) -> Path:
    return OUTPUT_DIRECTORY / f"enrichment-{split_.value}.json"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    planned = sub.add_parser("plan", help="the configurations the ranking stage must run")
    planned.add_argument("--language", choices=LANGUAGES, required=True)
    report = sub.add_parser("report", help="the analysis")
    report.add_argument("--split", choices=["confirm"], default="confirm")
    arguments = parser.parse_args(argv)
    if arguments.command == "plan":
        for variant, configs in plan(arguments.language).items():
            print(f"{variant}: {','.join(configs)}")  # noqa: T201 — this is a CLI
        return 0
    split_ = data.Split(arguments.split)
    print(f"wrote {write(build(split_), output_path(split_))}")  # noqa: T201
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
