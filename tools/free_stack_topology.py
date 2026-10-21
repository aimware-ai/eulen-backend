"""The retrieval topology, chosen jointly for both languages on the sealed set (C4 close-out).

```
uv run python -m tools.free_stack_topology --split confirm
```

`eval/papers/FREE_STACK_CORE_S2_PREREGISTRATION.md` §7, §8 and §10 define everything here; this
module is those sections as code, and changing it is a deviation.

**What it decides.** A *plan* is `(P, N)`: sources `P` asked of every question in English, and
Arabic-native sources `N` asked of Arabic questions only (`plans.PRIMARY` and `plans.NATIVE`). It
is scored on English questions as `P` and on Arabic questions as `P + N`, on the reranked page of
the sealed set, and it must be **admissible in both languages** before anything else about it
matters: within δ of the best shortlisted configuration for English *and* within δ of the best for
Arabic.
That is the guard against improving one language by degrading the other — a plan that gains Arabic
ground by giving English more than δ back is not admissible, and neither is the reverse.

**Among admissible plans** the order is the pre-registered one: fewest providers, then the faster
slowest source, then the fewer metered searches, then the higher mean of the two languages, then A4
(only if everything before ties). If no plan is admissible nothing is chosen, and the plan each
language would choose alone is reported with its cost; a provider table that differs by question
language is a different architecture from the language-agnostic one the principle describes, and it
is the founders' to adopt.

**Operational gates come first** (§7), on every query of both sets, with availability measured
against the provider's *production policy*: a consultation counts if the provider's plan would
have answered it, within its attempts and its share of the turn. The first-attempt rate is
reported beside it.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from eulen.knowledge.external import pacing, plans
from tools import free_stack_data as data
from tools import free_stack_decide as decide
from tools import free_stack_explore as explore
from tools import free_stack_lattice as lattice
from tools import free_stack_stats as stats
from tools.free_stack_lattice import Config
from tools.free_stack_metrics import PRIMARY
from tools.free_stack_trace import MEASURED
from tools.paths import REPOSITORY_ROOT, fingerprint

OUTPUT_DIRECTORY: Final = REPOSITORY_ROOT / "eval/launch/free-stack-v3"
PREREGISTRATION: Final = explore.PREREGISTRATION

SEED: Final = 20261001
"""§6: the bootstrap seed of this campaign."""

SHARE_MS: Final = 4_000
"""A provider's share of the turn: half the 8-second descent."""

ARMS: Final[tuple[str, ...]] = ("after", "english", "added-en", "added-ar")
"""The production-shaped arms; `before` is the legacy request."""

OPENALEX_SEARCHES_PER_CONSULTATION: Final = 1.283
"""Searches per OpenAlex consultation, measured (`eval/launch/free-stack-v2/decision.json`)."""

LANGUAGES: Final[tuple[str, ...]] = ("ar", "en")


# -------------------------------------------------------------------- operations ---


def attempts_allowed(provider: str) -> int:
    """How many tries the plan table gives `provider` (1 where no plan names it)."""
    for table in (plans.PRIMARY, plans.NATIVE, plans.ENRICHMENT, plans.PARKED):
        for policy in table:
            if policy.provider == provider:
                return policy.attempts
    return 1


def completion_ms(
    event: Mapping[str, Any], *, attempts: int, delay_ms: float
) -> tuple[float, bool]:
    """`(elapsed, answered)` for one cell under production's policy.

    The provider's `attempts` tries, each after the pacing interval `delay_ms` (the wait production
    makes between tries): the answer's time is the summed call time of the tries up to and including
    it and the waits between them. A cell that never answered within its tries ends at the time of
    its last try.
    """
    elapsed = 0.0
    last = 0.0
    measured = {outcome.value for outcome in MEASURED}
    for index, attempt in enumerate(event.get("attempts") or ()):
        if index >= attempts:
            break
        elapsed += float(attempt.get("call_ms") or 0.0)
        last = elapsed + index * delay_ms
        if attempt["outcome"] in measured:
            return last, True
    return last, False


def answered_within_policy(event: Mapping[str, Any], *, attempts: int, delay_ms: float) -> bool:
    """Whether production's policy would have had this cell answered within its share of the turn:
    answered, and no later than `SHARE_MS` after the first try began."""
    elapsed, answered = completion_ms(event, attempts=attempts, delay_ms=delay_ms)
    return answered and elapsed <= SHARE_MS


def scorecard(events: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per provider: availability (first attempt, and under the provider's production policy),
    latency of the answering call, citable text, and HTTP requests a consultation costs.

    Read from every event of the production-shaped arms and every attempt of each — a provider that
    answers only on its third try refused on its first, and a turn would have met that.
    """
    cells: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    answered_ms: dict[str, list[float]] = defaultdict(list)
    requests: dict[str, list[int]] = defaultdict(list)
    works: Counter[str] = Counter()
    citable: Counter[str] = Counter()
    measured = {outcome.value for outcome in MEASURED}
    for event in events:
        if event.get("arm") not in ARMS or event.get("kind", "call") != "call":
            continue
        provider = str(event["provider"])
        cells.setdefault((str(event["arm"]), str(event["query_id"]), provider), event)
    card: dict[str, dict[str, Any]] = {}
    asked: Counter[str] = Counter()
    first: Counter[str] = Counter()
    policy_ok: Counter[str] = Counter()
    for (_arm, _query, provider), event in cells.items():
        attempts = event.get("attempts") or ()
        if not attempts or event["outcome"] == "unavailable":
            continue
        allowed = attempts_allowed(provider)
        delay = (
            pacing.POLICIES[provider].retry_delay_seconds(authenticated=True) * 1000.0
            if provider in pacing.POLICIES
            else 0.0
        )
        asked[provider] += 1
        first[provider] += attempts[0]["outcome"] in measured
        policy_ok[provider] += answered_within_policy(event, attempts=allowed, delay_ms=delay)
        requests[provider].append(min(len(attempts), allowed))
        if event["outcome"] in measured:
            if event.get("call_ms") is not None:
                answered_ms[provider].append(float(event["call_ms"]))
            for work in event.get("works") or ():
                works[provider] += 1
                citable[provider] += int(work["chars"]) >= decide.TEXT_CHARACTERS
    for provider in sorted(asked):
        _r, first_low, first_high = stats.wilson(first[provider], asked[provider])
        rate, low, high = stats.wilson(policy_ok[provider], asked[provider])
        latencies = answered_ms.get(provider, [])
        card[provider] = {
            "cells_asked": asked[provider],
            "first_attempt_measured": {
                "count": first[provider],
                "rate": decide.rounded(first[provider] / asked[provider]),
                "low": decide.rounded(first_low),
                "high": decide.rounded(first_high),
            },
            "answered_within_policy": {
                "attempts_allowed": attempts_allowed(provider),
                "count": policy_ok[provider],
                "rate": decide.rounded(rate),
                "low": decide.rounded(low),
                "high": decide.rounded(high),
            },
            "p50_call_ms": decide.rounded(stats.quantile(latencies, 0.5), 1) if latencies else None,
            "p90_call_ms": decide.rounded(stats.quantile(latencies, 0.9), 1) if latencies else None,
            "calls_per_query": decide.rounded(statistics.fmean(requests[provider]), 3),
            "works_returned": works[provider],
            "citable_text_share": decide.rounded(citable[provider] / works[provider])
            if works[provider]
            else None,
        }
    return card


def gates(
    card: Mapping[str, Mapping[str, Any]], capacities: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """§7's four gates, per provider."""
    verdicts: dict[str, dict[str, Any]] = {}
    for provider, row in card.items():
        availability = row["answered_within_policy"]["low"] >= decide.AVAILABILITY_FLOOR
        latency = row["p90_call_ms"] is not None and row["p90_call_ms"] <= decide.LATENCY_CEILING_MS
        text = (row["citable_text_share"] or 0.0) >= decide.FALLBACK_ONLY_TEXT_SHARE
        planned = (
            capacities.get(provider, {}).get("loads", {}).get(str(decide.TARGET_QUERIES_PER_DAY))
        )
        participates = (
            planned is not None and planned["sustained_participation"] >= decide.PARTICIPATION_FLOOR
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


def eligible_providers(verdicts: Mapping[str, Mapping[str, Any]]) -> frozenset[str]:
    return frozenset(provider for provider, row in verdicts.items() if row["eligible"])


# ---------------------------------------------------------------------- the plans ---


@dataclass(frozen=True, slots=True)
class Plan:
    """A joint plan: `english` is `P`, `arabic` is `P + N`."""

    arabic: Config
    english: Config

    @property
    def name(self) -> str:
        return self.arabic.name

    @property
    def providers(self) -> frozenset[str]:
        return explore.providers_of(self.arabic.primary)

    @property
    def size(self) -> int:
        return len(self.providers)


def joint_plans(arabic: Iterable[str], english: Iterable[str]) -> list[Plan]:
    """Every Arabic shortlist member that has an English half in the English shortlist (§8)."""
    english_names = set(english)
    found: list[Plan] = []
    for name in arabic:
        config = lattice.lookup(name)
        halves = {s for s in config.primary if s.endswith("-en")}
        if not halves:
            continue
        half = lattice.family_config(halves)
        if half.name in english_names:
            found.append(Plan(arabic=config, english=half))
    return sorted(found, key=lambda plan: plan.name)


def tie_break(plan: Plan, operations: Mapping[str, Mapping[str, Any]]) -> tuple[float, float]:
    """§8 step 4: the slowest source's p90, then the metered searches a turn (OpenAlex's)."""
    slowest = max(
        (operations[p]["p90_call_ms"] or 0.0 for p in plan.providers if p in operations),
        default=0.0,
    )
    openalex = sum(1 for s in plan.arabic.primary if s.startswith("openalex-"))
    return (slowest, openalex * OPENALEX_SEARCHES_PER_CONSULTATION)


def order(
    plan: Plan,
    means: Mapping[str, float],
    operations: Mapping[str, Mapping[str, Any]],
    *,
    shipping: str,
) -> tuple[Any, ...]:
    """The total order of §8 step 4; the smallest key is chosen."""
    return (
        plan.size,
        *tie_break(plan, operations),
        -means[plan.name],
        0 if plan.name == shipping else 1,
        plan.name,
    )


def admissible(
    plans_: Sequence[Plan],
    vectors: Mapping[str, Mapping[str, Sequence[float]]],
    *,
    delta: float = decide.DELTA,
    resamples: int = stats.BOOTSTRAP,
    eligible: frozenset[str] | None = None,
) -> dict[str, Any]:
    """§8 steps 2–3: which plans are within `delta` of the best in both languages.

    `vectors[language][configuration]` is the configuration's reranked nDCG@10 on the language's
    analysis set, in a fixed query order. The comparators are the shortlisted configurations whose
    providers all passed the gates; the best of those, by mean, is `M_language`.
    """
    usable = {
        language: {
            name: values
            for name, values in vectors[language].items()
            if eligible is None or explore.providers_of(lattice.lookup(name).primary) <= eligible
        }
        for language in LANGUAGES
    }
    best = {
        language: min(
            usable[language], key=lambda name: (-statistics.fmean(usable[language][name]), name)
        )
        for language in LANGUAGES
        if usable[language]
    }
    verdict: dict[str, Any] = {"best": best, "plans": {}}
    for plan in plans_:
        if eligible is not None and not plan.providers <= eligible:
            verdict["plans"][plan.name] = {"gated": True}
            continue
        row: dict[str, Any] = {"gated": False, "languages": {}}
        ok = True
        for language in LANGUAGES:
            own = plan.arabic.name if language == "ar" else plan.english.name
            if language not in best or own not in usable[language]:
                ok = False
                continue
            gap = stats.paired_bootstrap(
                usable[language][best[language]],
                usable[language][own],
                seed=SEED,
                resamples=resamples,
            )
            inferior = gap.high >= delta
            ok = ok and not inferior
            row["languages"][language] = {
                "configuration": own,
                "mean": decide.rounded(statistics.fmean(usable[language][own])),
                "best_minus_plan": decide.interval(gap),
                "non_inferior": not inferior,
            }
        row["admissible"] = ok
        verdict["plans"][plan.name] = row
    verdict["admissible"] = sorted(
        name for name, row in verdict["plans"].items() if row.get("admissible")
    )
    return verdict


def choose(
    plans_: Sequence[Plan],
    vectors: Mapping[str, Mapping[str, Sequence[float]]],
    operations: Mapping[str, Mapping[str, Any]],
    *,
    shipping: str,
    eligible: frozenset[str] | None = None,
    resamples: int = stats.BOOTSTRAP,
) -> dict[str, Any]:
    """§8 steps 1–4 on one set of queries: the admissible plans and the one the order picks."""
    verdict = admissible(plans_, vectors, eligible=eligible, resamples=resamples)
    by_name = {plan.name: plan for plan in plans_}
    means = {
        plan.name: statistics.fmean(
            [
                statistics.fmean(vectors["ar"][plan.arabic.name]),
                statistics.fmean(vectors["en"][plan.english.name]),
            ]
        )
        for plan in plans_
        if plan.arabic.name in vectors["ar"] and plan.english.name in vectors["en"]
    }
    candidates = [by_name[name] for name in verdict["admissible"]]
    verdict["chosen"] = (
        min(candidates, key=lambda plan: order(plan, means, operations, shipping=shipping)).name
        if candidates
        else None
    )
    verdict["means"] = {name: decide.rounded(value) for name, value in sorted(means.items())}
    return verdict


def cross_validated(
    plans_: Sequence[Plan],
    vectors: Mapping[str, Mapping[str, Sequence[float]]],
    disciplines: Mapping[str, Sequence[str]],
    operations: Mapping[str, Mapping[str, Any]],
    *,
    shipping: str,
    eligible: frozenset[str] | None = None,
    resamples: int = stats.BOOTSTRAP,
) -> dict[str, Any]:
    """§8 step 5: leave one discipline out and choose on the rest, both languages pooled."""
    every = sorted({d for language in LANGUAGES for d in disciplines[language]})
    folds: dict[str, str | None] = {}
    for held_out in every:
        train = {
            language: {
                name: [
                    v for v, d in zip(values, disciplines[language], strict=True) if d != held_out
                ]
                for name, values in vectors[language].items()
            }
            for language in LANGUAGES
        }
        folds[held_out] = choose(
            plans_, train, operations, shipping=shipping, eligible=eligible, resamples=resamples
        )["chosen"]
    counts = Counter(name for name in folds.values() if name)
    return {"folds": dict(sorted(folds.items())), "agreement_by_plan": dict(counts.most_common())}


def decision(
    plans_: Sequence[Plan],
    vectors: Mapping[str, Mapping[str, Sequence[float]]],
    disciplines: Mapping[str, Sequence[str]],
    operations: Mapping[str, Mapping[str, Any]],
    *,
    shipping: str,
    eligible: frozenset[str] | None = None,
    resamples: int = stats.BOOTSTRAP,
) -> dict[str, Any]:
    """The whole of §8: choose, cross-validate, and apply the agreement floor."""
    verdict = choose(
        plans_, vectors, operations, shipping=shipping, eligible=eligible, resamples=resamples
    )
    if verdict["chosen"] is None:
        verdict["decided"] = False
        verdict["reason"] = "no plan is within the margin of the best in both languages"
        verdict["cross_validation"] = None
        return verdict
    cv = cross_validated(
        plans_,
        vectors,
        disciplines,
        operations,
        shipping=shipping,
        eligible=eligible,
        resamples=resamples,
    )
    total = len(cv["folds"])
    agreement = cv["agreement_by_plan"].get(verdict["chosen"], 0) / total if total else 0.0
    verdict["cross_validation"] = {**cv, "agreement": decide.rounded(agreement)}
    verdict["chosen_by_the_rule"] = verdict["chosen"]
    if agreement < decide.AGREEMENT_FLOOR:
        pool = {
            name: count
            for name, count in cv["agreement_by_plan"].items()
            if name in verdict["admissible"]
        }
        if pool:
            verdict["chosen"] = min(pool, key=lambda name: (-pool[name], name))
    verdict["decided"] = True
    return verdict


# ------------------------------------------------------------------------ command ---


def reranked_matrix(
    evidence: decide.Evidence, names: Mapping[str, Sequence[str]]
) -> tuple[dict[str, dict[str, list[float]]], dict[str, list[str]], dict[str, list[str]]]:
    """Each language's reranked nDCG@10 per configuration, over queries every one has a page for.

    Returns `(vectors, query ids, disciplines)` by language. A query is in a language's analysis set
    only if every shortlisted configuration has a reranked page for it whose works are all graded
    (§6): no imputation, and what is left out cannot depend on how any configuration performed.
    """
    vectors: dict[str, dict[str, list[float]]] = {}
    kept: dict[str, list[str]] = {}
    disciplines: dict[str, list[str]] = {}
    for language in LANGUAGES:
        ids = evidence.ids(language)
        pages = {
            name: decide.reranked_vectors(evidence, ids, name, "question") or {}
            for name in names[language]
        }
        shared = [q for q in ids if all(q in pages[name] for name in names[language])]
        kept[language] = shared
        disciplines[language] = [evidence.discipline(q) for q in shared]
        vectors[language] = {
            name: [float(evidence.grades.score(q, pages[name][q]).get(PRIMARY)) for q in shared]
            for name in names[language]
        }
    return vectors, kept, disciplines


def current_events(part: data.Split) -> list[dict[str, Any]]:
    """The split's call events, less those a `discover --redo` superseded.

    A provider redone after its integration was corrected has its old cells kept in the file and its
    new ones appended; the old ones describe code that no longer exists (CORE's numeric-id defect
    shaped its lists, not its timing, but the evidence should say what it is evidence of), so they
    are not part of the operational record. Cells re-asked for being refused are *not* superseded:
    the first attempt's refusal is exactly what availability measures.
    """
    redone: dict[str, str] = {}
    for header in data.load_events(data.runs_path()):
        if header.get("stage") != "discover" or header.get("split") != part.value:
            continue
        for provider in str((header.get("inputs") or {}).get("redo") or "").split(","):
            if provider:
                started = str(header["started_at"])
                redone[provider] = min(started, redone.get(provider, started))
    return [
        event
        for event in data.load_events(data.calls_path(part))
        if event.get("kind") == "call"
        and not (
            str(event["provider"]) in redone
            and str(event.get("started_at") or "") < redone[str(event["provider"])]
        )
    ]


def build(split_: data.Split) -> dict[str, Any]:
    shortlist = json.loads(explore.shortlist_path().read_text(encoding="utf-8"))["languages"]
    names = {language: list(shortlist[language]["shortlist"]) for language in LANGUAGES}
    events: list[dict[str, Any]] = []
    for part in (data.Split.HELD_OUT, split_):
        events.extend(current_events(part))
    card = scorecard(events)
    capacities = decide.capacity(
        {
            provider: {**row, "calls_per_query": row["calls_per_query"]}
            for provider, row in card.items()
        }
    )
    verdicts = gates(card, capacities)
    eligible = eligible_providers(verdicts)
    evidence = decide.load_evidence(split_, added=True)
    vectors, kept, disciplines = reranked_matrix(evidence, names)
    candidates = joint_plans(names["ar"], names["en"])
    shipping = explore.shipping("ar").name
    result = decision(candidates, vectors, disciplines, card, shipping=shipping, eligible=eligible)
    return {
        "_set": "free-stack-topology",
        "split": split_.value,
        "preregistration": fingerprint(PREREGISTRATION),
        "shortlist": fingerprint(explore.shortlist_path()),
        "analysis_set": {language: len(kept[language]) for language in LANGUAGES},
        "shipping": shipping,
        "operations": {"scorecard": card, "capacity": capacities, "gates": verdicts},
        "decision": result,
        "if_the_gates_were_waived": waived(candidates, vectors, disciplines, card, shipping),
        "rerank_depth": rerank_depth(evidence, candidates, result.get("chosen") or shipping),
    }


DEPTH_TIMEOUT_SHARE: Final = 0.5
"""§10: the reranker's p90 at the deeper shortlist must stay under this share of its timeout."""

REGISTERED_RERANK_TIMEOUT_SECONDS: Final = 3.0
"""The timeout §10's share is of, as pre-registered — "half its 3-second timeout".

Frozen with the design rather than read from the live setting, which moved to 5.0 s on
2026-10-21 (`eval/launch/rerank_latency.json`): a registered rule whose number followed the
configuration would no longer be the rule that was registered."""


def rerank_depth(
    evidence: decide.Evidence, candidates: Sequence[Plan], chosen: str
) -> dict[str, Any]:
    """§10: the chosen plan reranked at forty and at eighty candidates, per language.

    The deeper shortlist replaces the shipping one only if the lower 95 % bound of (80 - 40) is
    above zero in **both** languages and the reranker's p90 at eighty stays within
    `DEPTH_TIMEOUT_SHARE` of its registered timeout (`REGISTERED_RERANK_TIMEOUT_SECONDS`). Queries
    are those with both pages graded.
    """
    plan = next((p for p in candidates if p.name == chosen), None)
    if plan is None:
        return {"measured": False, "reason": "no plan was chosen"}
    timeout_ms = REGISTERED_RERANK_TIMEOUT_SECONDS * 1000.0
    section: dict[str, Any] = {"measured": True, "plan": chosen, "languages": {}}
    adopt = True
    for language, config in (("ar", plan.arabic), ("en", plan.english)):
        ids = evidence.ids(language)
        base = decide.reranked_vectors(evidence, ids, config.name, "question") or {}
        deep = decide.reranked_vectors(evidence, ids, config.name, "deep") or {}
        shared = [q for q in ids if q in base and q in deep]
        if len(shared) < 2:
            section["languages"][language] = {"measured": False}
            adopt = False
            continue
        gap = stats.paired_bootstrap(
            [float(evidence.grades.score(q, deep[q]).get(PRIMARY)) for q in shared],
            [float(evidence.grades.score(q, base[q]).get(PRIMARY)) for q in shared],
            seed=SEED,
        )
        latencies = [
            float(call["latency_ms"])
            for q in shared
            for call in evidence.ranked[(config.name, "deep", q)].get("rerank_calls") or ()
            if call.get("outcome") == "reordered" and call.get("latency_ms") is not None
        ]
        p90 = stats.quantile(latencies, 0.9) if latencies else None
        within = p90 is not None and p90 <= timeout_ms * DEPTH_TIMEOUT_SHARE
        section["languages"][language] = {
            "configuration": config.name,
            "measured": True,
            "queries": len(shared),
            "deep_minus_shipping_depth": decide.interval(gap),
            "reranker_p90_ms_at_80": decide.rounded(p90, 1) if p90 is not None else None,
            "within_the_latency_bound": within,
            "better": gap.low > 0.0,
        }
        adopt = adopt and gap.low > 0.0 and within
    section["adopt_the_deeper_shortlist"] = adopt
    return section


def waived(
    candidates: Sequence[Plan],
    vectors: Mapping[str, Mapping[str, Sequence[float]]],
    disciplines: Mapping[str, Sequence[str]],
    operations: Mapping[str, Mapping[str, Any]],
    shipping: str,
) -> dict[str, Any]:
    """§11: what the rule would have chosen with every provider eligible, and what that is worth.

    **Descriptive, never the decision.** A provider that fails a gate is removed before quality is
    compared (§7), so a source that is good and unreliable is invisible to the rule that chooses.
    This is the rule run again without that removal, with the chosen plan's margin over the shipping
    plan in each language — the value at stake in the gate, which is the founders' to weigh against
    what the gate protects.
    """
    verdict = decision(candidates, vectors, disciplines, operations, shipping=shipping)
    by_name = {plan.name: plan for plan in candidates}
    chosen = verdict.get("chosen")
    if chosen is None or shipping not in by_name:
        return {"chosen": chosen, "decided": verdict.get("decided"), "versus_shipping": None}
    plan = by_name[chosen]
    kept = by_name[shipping]
    versus: dict[str, Any] = {}
    for language, own, base in (
        ("ar", plan.arabic.name, kept.arabic.name),
        ("en", plan.english.name, kept.english.name),
    ):
        versus[language] = decide.interval(
            stats.paired_bootstrap(vectors[language][own], vectors[language][base], seed=SEED)
        )
    return {
        "decided": verdict.get("decided"),
        "chosen": chosen,
        "admissible": verdict.get("admissible"),
        "means": verdict.get("means"),
        "cross_validation": verdict.get("cross_validation"),
        "versus_shipping": versus,
    }


def write(document: Mapping[str, Any], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=["confirm"], default="confirm")
    arguments = parser.parse_args(argv)
    split_ = data.Split(arguments.split)
    path = write(build(split_), OUTPUT_DIRECTORY / f"decision-{split_.value}.json")
    print(f"wrote {path}")  # noqa: T201 — this is a CLI
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
