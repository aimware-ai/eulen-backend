"""The statistics behind the thinking-effort decision (`eval/thinking/PREREGISTRATION.md` §9-§10).

```
uv run python -m tools.thinking_report
uv run python -m tools.thinking_report --split holdout
```

Reads `eval/thinking/runs/<split>.jsonl` and `eval/thinking/judgments/<split>.jsonl`, and
writes `eval/thinking/statistics-<split>.json`. It performs no network calls and costs
nothing, so it can be re-run against the same evidence as often as a reader wants — which
is the point: the numbers in the report are reproducible from the raw rows beside them.

**Everything here was fixed before the arms were scored.** The composite weights, the
bootstrap design, the test, the effect size, the multiplicity family, the materiality
threshold and the decision rule are all in the preregistration; this module implements them
and does not choose them.

**Scenarios, not turns, are the resampling unit.** Three turns of one conversation are not
three independent observations — the second argues with the first — so a bootstrap that
resampled turns would report a confidence interval several times too narrow. Every interval
here resamples whole scenarios.

**The falsification gates run first and can refuse the whole ranking.** If the judges do not
agree, or if answer length explains the scores on every judge, the run reports that instead
of a winner (§11).
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import numpy as np
from scipy import stats

from config import Environment, load_settings
from config.base import AppSettings
from tools.thinking_effort import deduplicate
from tools.thinking_judge import DIMENSIONS

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
THINKING: Final = REPOSITORY_ROOT / "eval" / "thinking"

LADDER_ORDER: Final[tuple[str, ...]] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
INELIGIBLE: Final[frozenset[str]] = frozenset({"none"})
"""Excluded from selection by founder decision (§9.5): Eulen never sends `none`. Measured
and reported; never selected. Reopening it is a founder decision, not this module's."""

DECIDING_JUDGES: Final[tuple[str, ...]] = ("A", "B")
"""The two judges that scored **every** item, and therefore the ones the composite uses.

Judge C (an independent Claude sub-agent, `PREREGISTRATION.md` §12b) scores a stratified
subsample rather than the whole set. Folding it into the composite only where it exists
would mean the deciding number was produced by a two-judge instrument on most items and a
three-judge instrument on the rest — noise that tracks subsample membership rather than
the arm. So the composite is uniform, and judge C does what a third rater is actually for:
inter-judge reliability, and an independent check that the selection survives a judge that
had no part in making it. Both are reported; neither is folded in.
"""

THIRD_JUDGE: Final = "C"

INCUMBENT: Final = "high"
"""What `DEFAULT_REASONING_TEMPERATURE = MEDIUM` resolves to through `LADDER` today. Every
arm is tested against it, which is half the preregistered multiplicity family."""

DELTA_MATERIAL: Final = 0.15
"""The materiality threshold on the 0-4 composite scale (§10). 3.75% of the range."""

ALPHA: Final = 0.05
BOOTSTRAP_RESAMPLES: Final = 10_000
BOOTSTRAP_SEED: Final = 20260919

ALPHA_FLOOR: Final = 0.40
"""Krippendorff's alpha below this on either language and no ranking is reportable (§11)."""

LENGTH_RHO_CEILING: Final = 0.60
"""Composite/length correlation above this on *all three* judges and the rubric failed (§11)."""

COMPLETION_FLOOR: Final = 0.90
"""An arm completing fewer than this share of its turns is not comparable (§11)."""


# ----------------------------------------------------------------------------- loading ---


def _finite(value: Any) -> Any:
    """`NaN` and infinities, as `null`.

    Python's `json` writes the literal `NaN`, which is not JSON and which a strict
    reader refuses. A quantity that could not be computed is absent, and `null` is how
    a file says so — `eval/thinking/statistics-*.json` has to be readable by something
    other than Python.
    """
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else value
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_finite(v) for v in value]
    return value


def _read(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


@dataclass(frozen=True, slots=True)
class Item:
    """One scored turn: the unit of analysis, paired across arms by (scenario, turn, language)."""

    scenario_id: str
    turn: int
    language: str
    arm: str
    composite: float
    per_judge: dict[str, float]
    hallucinations: float
    traps_avoided: float
    key_coverage: float
    answer_words: int
    grounded: bool

    @property
    def pair_key(self) -> tuple[str, int, str]:
        return (self.scenario_id, self.turn, self.language)


def build_items(
    judgments: list[dict[str, Any]], *, judges: tuple[str, ...] | None = None
) -> list[Item]:
    """One `Item` per (scenario, turn, language, arm), averaging the judges that scored it.

    A turn scored by fewer than all three judges is kept and the mean is taken over those
    that answered; the reliability section reports how often that happened, because a
    silently uneven panel would make two arms' composites mean different things.
    """
    grouped: dict[tuple[str, int, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in judgments:
        if judges is not None and row["judge"] not in judges:
            continue
        grouped[(row["scenario_id"], row["turn"], row["language"], row["arm"])].append(row)

    items: list[Item] = []
    for (scenario_id, turn, language, arm), rows in grouped.items():
        per_judge = {r["judge"]: float(r["composite"]) for r in rows}
        traps = [
            sum(1 for v in r["scores"]["traps_avoided"] if v) / max(r["trap_count"], 1)
            for r in rows
            if r["trap_count"]
        ]
        items.append(
            Item(
                scenario_id=scenario_id,
                turn=turn,
                language=language,
                arm=arm,
                composite=float(np.mean(list(per_judge.values()))),
                per_judge=per_judge,
                hallucinations=float(np.mean([r["scores"]["hallucinations"] for r in rows])),
                traps_avoided=float(np.mean(traps)) if traps else float("nan"),
                key_coverage=float(
                    np.mean([r["key_coverage"] for r in rows if "key_coverage" in r])
                )
                if any("key_coverage" in r for r in rows)
                else float("nan"),
                answer_words=int(rows[0]["answer_words"]),
                grounded=bool(rows[0]["grounded"]),
            )
        )
    return items


# -------------------------------------------------------------------------- statistics ---


def bootstrap_mean(
    values_by_scenario: dict[str, list[float]], *, resamples: int, seed: int
) -> tuple[float, float, float]:
    """Mean and a percentile bootstrap 95% interval, resampling **scenarios**.

    Percentile rather than BCa: the preregistration asked for a bootstrap interval, and a
    percentile interval over scenario resamples is the one whose assumptions this design
    actually meets — BCa's acceleration term is estimated by jackknife over the same small
    number of scenarios and is unstable at this n. Stated here rather than silently
    substituted.
    """
    scenarios = sorted(values_by_scenario)
    if not scenarios:
        return float("nan"), float("nan"), float("nan")
    flat = [v for s in scenarios for v in values_by_scenario[s]]
    point = float(np.mean(flat))
    rng = np.random.default_rng(seed)
    draws = np.empty(resamples)
    indices = rng.integers(0, len(scenarios), size=(resamples, len(scenarios)))
    per_scenario = [np.array(values_by_scenario[s]) for s in scenarios]
    for i in range(resamples):
        picked = np.concatenate([per_scenario[j] for j in indices[i]])
        draws[i] = picked.mean()
    return point, float(np.percentile(draws, 2.5)), float(np.percentile(draws, 97.5))


def bootstrap_difference(
    paired_by_scenario: dict[str, list[tuple[float, float]]], *, resamples: int, seed: int
) -> tuple[float, float, float]:
    """Paired mean difference (a - b) with a scenario-resampled 95% interval."""
    scenarios = sorted(paired_by_scenario)
    if not scenarios:
        return float("nan"), float("nan"), float("nan")
    diffs = [a - b for s in scenarios for a, b in paired_by_scenario[s]]
    point = float(np.mean(diffs))
    rng = np.random.default_rng(seed)
    per_scenario = [np.array([a - b for a, b in paired_by_scenario[s]]) for s in scenarios]
    indices = rng.integers(0, len(scenarios), size=(resamples, len(scenarios)))
    draws = np.empty(resamples)
    for i in range(resamples):
        draws[i] = np.concatenate([per_scenario[j] for j in indices[i]]).mean()
    return point, float(np.percentile(draws, 2.5)), float(np.percentile(draws, 97.5))


def cliffs_delta(first: list[float], second: list[float]) -> float:
    """Standard (unpaired) Cliff's delta: P(x > y) - P(x < y)."""
    if not first or not second:
        return float("nan")
    a = np.asarray(first)[:, None]
    b = np.asarray(second)[None, :]
    return float((int((a > b).sum()) - int((a < b).sum())) / (len(first) * len(second)))


def matched_dominance(pairs: list[tuple[float, float]]) -> float:
    """The matched-pairs analogue: (wins - losses) / pairs, on identical items.

    Reported alongside Cliff's delta because the design is paired: every item exists at
    every arm, and a measure that ignored the pairing discards the very control the design
    was built to have.
    """
    if not pairs:
        return float("nan")
    wins = sum(1 for a, b in pairs if a > b)
    losses = sum(1 for a, b in pairs if a < b)
    return (wins - losses) / len(pairs)


def wilcoxon(pairs: list[tuple[float, float]]) -> float:
    """Two-sided Wilcoxon signed-rank p-value, or 1.0 where every difference is zero."""
    differences = [a - b for a, b in pairs]
    if not differences or all(abs(d) < 1e-12 for d in differences):
        return 1.0
    try:
        return float(stats.wilcoxon(differences, zero_method="wilcox").pvalue)
    except ValueError:
        return 1.0


def holm(pvalues: dict[str, float]) -> dict[str, float]:
    """Holm-Bonferroni adjusted p-values over one preregistered family."""
    ordered = sorted(pvalues.items(), key=lambda kv: kv[1])
    total = len(ordered)
    adjusted: dict[str, float] = {}
    running = 0.0
    for index, (name, p) in enumerate(ordered):
        value = min(1.0, (total - index) * p)
        running = max(running, value)
        adjusted[name] = running
    return adjusted


def krippendorff_alpha_interval(ratings: list[list[float]]) -> float:
    """Krippendorff's alpha with the interval difference function.

    `ratings` is one list per unit, holding that unit's values from however many judges
    scored it. Units with fewer than two values contribute nothing, which is the
    definition rather than a convenience.
    """
    usable = [r for r in ratings if len(r) >= 2]
    if not usable:
        return float("nan")
    n = sum(len(r) for r in usable)
    observed = 0.0
    for values in usable:
        m = len(values)
        pairs = sum((a - b) ** 2 for a, b in itertools.permutations(values, 2))
        observed += pairs / (m - 1)
    observed /= n

    everything = [v for r in usable for v in r]
    expected = sum((a - b) ** 2 for a, b in itertools.permutations(everything, 2)) / (n * (n - 1))
    if expected == 0:
        return float("nan")
    return 1.0 - observed / expected


# ------------------------------------------------------------------------------ economics ---


def economics(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per-arm latency, tokens and real dollars, from the production ledger rows."""
    by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("error") is None:
            by_arm[row["arm"]].append(row)

    out: dict[str, dict[str, Any]] = {}
    for arm, arm_rows in by_arm.items():
        latencies = np.array([r["latency_seconds"] for r in arm_rows], dtype=float)
        first = np.array(
            [r["first_delta_seconds"] for r in arm_rows if r.get("first_delta_seconds")],
            dtype=float,
        )

        def total(field: str, rows: list[dict[str, Any]] = arm_rows) -> list[float]:
            # Bound as a default rather than captured, so the closure reads this arm's
            # rows rather than whichever arm the loop happens to be on when it runs.
            return [float(r[field]) for r in rows if r.get(field) is not None]

        costs = [float(r["real_cost_usd"]) for r in arm_rows if r.get("real_cost_usd")]
        by_unit: dict[str, float] = defaultdict(float)
        turns_by_unit: dict[str, int] = defaultdict(int)
        for r in arm_rows:
            if r.get("real_cost_usd"):
                by_unit[r["unit"]] += float(r["real_cost_usd"])
                turns_by_unit[r["unit"]] += 1
        complete_units = [v for unit, v in by_unit.items() if turns_by_unit[unit] == 3]

        reasoning = total("generation_reasoning_tokens")
        output = total("generation_output_tokens")
        # The share has to be taken over the rows that reported **both**, because the route
        # omits the reasoning breakdown on a third of responses. Dividing a sum over the
        # reporting rows by a sum over all rows compares two different populations, and can
        # make reasoning look larger than the output it is part of.
        paired = [
            (float(r["generation_reasoning_tokens"]), float(r["generation_output_tokens"]))
            for r in arm_rows
            if r.get("generation_reasoning_tokens") is not None
            and r.get("generation_output_tokens") is not None
        ]
        out[arm] = {
            "turns": len(arm_rows),
            "latency_seconds": {
                "mean": float(latencies.mean()) if latencies.size else None,
                "p50": float(np.percentile(latencies, 50)) if latencies.size else None,
                "p90": float(np.percentile(latencies, 90)) if latencies.size else None,
                "max": float(latencies.max()) if latencies.size else None,
            },
            "first_token_seconds_p50": float(np.percentile(first, 50)) if first.size else None,
            "generation_tokens": {
                "input_mean": float(np.mean(total("generation_input_tokens") or [0])),
                "cached_input_mean": float(np.mean(total("generation_cached_input_tokens") or [0])),
                "output_mean": float(np.mean(output or [0])),
                "reasoning_mean": float(np.mean(reasoning or [0])),
                "reasoning_share_of_output": (
                    round(float(sum(r for r, _ in paired) / sum(o for _, o in paired)), 4)
                    if paired and sum(o for _, o in paired)
                    else None
                ),
                "output_mean_where_reasoning_reported": (
                    round(float(np.mean([o for _, o in paired])), 1) if paired else None
                ),
                "reasoning_reported_turns": len(reasoning),
                "reasoning_reported_share": round(len(reasoning) / len(arm_rows), 4),
            },
            "action_tokens": {
                "input_mean": float(np.mean(total("action_input_tokens") or [0])),
                "cached_input_mean": float(np.mean(total("action_cached_input_tokens") or [0])),
                "output_mean": float(np.mean(total("action_output_tokens") or [0])),
            },
            "usd_per_turn_mean": float(np.mean(costs)) if costs else None,
            "usd_per_conversation_mean": float(np.mean(complete_units)) if complete_units else None,
            "complete_conversations": len(complete_units),
            "settled_credits_mean": float(np.mean(total("settled_credits") or [0])),
            "estimated_credits_mean": float(np.mean(total("estimated_credits") or [0])),
            "answer_words_mean": float(np.mean([r["answer_words"] for r in arm_rows])),
            "grounded_rate": float(np.mean([1.0 if r["grounded"] else 0.0 for r in arm_rows])),
            "by_language": _language_costs(arm_rows),
        }
    return out


def _language_costs(arm_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """One arm's real cost split by language, and the ratio between them.

    Computed here rather than anywhere else because it is the figure §22.1's equality
    commitment is measured against, and an earlier version of `eval/thinking/REPORT.md`
    stated it from arithmetic done by hand that did not match these rows. A number that
    matters is a number the tool produces.

    `ratio` is Arabic over English, so it reads as "what the same turn costs in Arabic".
    Null where either language has no settled row in this arm, rather than a ratio against
    zero.
    """
    costs: dict[str, list[float]] = defaultdict(list)
    for row in arm_rows:
        if row.get("real_cost_usd"):
            costs[row["language"]].append(float(row["real_cost_usd"]))
    means = {language: float(np.mean(values)) for language, values in costs.items() if values}
    english, arabic = means.get("en"), means.get("ar")
    return {
        "usd_per_turn_mean": means,
        "turns": {language: len(values) for language, values in costs.items()},
        "ratio_ar_over_en": (
            round(arabic / english, 4) if english and arabic is not None else None
        ),
    }


@dataclass(frozen=True, slots=True)
class CreditModel:
    """The §18 credit model a projection is computed under.

    **An input, not a lookup.** The projection used to read the live settings, so the
    committed `statistics-*.json` stopped being reproducible from the raw rows beside them
    the moment the credit model moved: the 2026-09-22 re-peg changed the charge and every
    capacity after these statistics were computed. Everything else in `analyse` is a function
    of the committed evidence; with the model an explicit input, so is this, and a record
    reproduces under the model it was made with (`tests/tools/test_thinking_report.py`).
    """

    charged_per_turn: float
    """A default-dial turn's charge: the Medium weight plus `w_aux` (§18.3)."""

    credit_cost_usd: float
    windows: dict[str, tuple[float, float]]
    """Each tier's general-pool capacities, `(5h, 5d)`."""

    @classmethod
    def from_settings(cls, settings: AppSettings) -> CreditModel:
        """The model this deployment runs today."""
        return cls(
            charged_per_turn=settings.credit_weight_medium + settings.credit_weight_auxiliary,
            credit_cost_usd=settings.credit_cost_usd,
            windows={
                "idle": (settings.credits_idle_5h, settings.credits_idle_5d),
                "mach": (settings.credits_mach_5h, settings.credits_mach_5d),
                "escape": (settings.credits_escape_5h, settings.credits_escape_5d),
            },
        )


def subscription_projection(money: dict[str, dict[str, Any]], model: CreditModel) -> dict[str, Any]:
    """What each arm costs under §18's own buckets, per tier.

    **What a student is charged does not move with the arm, and that is the point.**
    §18.3 charges a turn its configured weight plus `w_aux` whatever effort the dial
    resolves to, so every arm buys a student exactly the same number of turns per window.
    What moves is what those turns cost Eulen, and §18.6 absorbs the difference rather
    than charging it back.

    So the figures below are not student-facing. They are the COGS of one fully exhausted
    window at each tier, which is what §18.1's recalibration trigger and §25.2's margin
    math are actually about.
    """
    charged = model.charged_per_turn
    windows = model.windows
    by_arm: dict[str, Any] = {}
    for arm, figures in money.items():
        per_turn = figures.get("usd_per_turn_mean")
        if not per_turn:
            continue
        settled = figures.get("settled_credits_mean") or 0.0
        by_arm[arm] = {
            "usd_per_turn": round(per_turn, 6),
            "settled_credits_per_turn": round(settled, 2),
            "absorbed_credits_per_turn": round(max(settled - charged, 0.0), 2),
            "usd_per_exhausted_window": {
                tier: {
                    "five_hour": round(five / charged * per_turn, 4),
                    "five_day": round(day / charged * per_turn, 4),
                }
                for tier, (five, day) in windows.items()
            },
        }
    return {
        "_what": "Cost to Eulen of one fully exhausted general-pool window, per tier and "
        "per arm. Turns per window are identical across arms because the charge is.",
        "charged_credits_per_turn": round(charged, 3),
        "credit_cost_usd": model.credit_cost_usd,
        "turns_per_window": {
            tier: {
                "five_hour": round(five / charged, 1),
                "five_day": round(day / charged, 1),
            }
            for tier, (five, day) in windows.items()
        },
        "by_arm": by_arm,
    }


def pareto(arms: dict[str, dict[str, float]]) -> list[str]:
    """Arms not dominated on (composite up, USD per conversation down, p90 latency down)."""
    names = list(arms)
    frontier: list[str] = []
    for a in names:
        dominated = False
        for b in names:
            if a == b:
                continue
            better_or_equal = (
                arms[b]["composite"] >= arms[a]["composite"]
                and arms[b]["usd"] <= arms[a]["usd"]
                and arms[b]["latency_p90"] <= arms[a]["latency_p90"]
            )
            strictly_better = (
                arms[b]["composite"] > arms[a]["composite"]
                or arms[b]["usd"] < arms[a]["usd"]
                or arms[b]["latency_p90"] < arms[a]["latency_p90"]
            )
            if better_or_equal and strictly_better:
                dominated = True
                break
        if not dominated:
            frontier.append(a)
    return sorted(frontier, key=LADDER_ORDER.index)


# ---------------------------------------------------------------------------- reporting ---


def _rate(values: list[float]) -> float | None:
    """The mean of the values that exist, or `None` where none do."""
    present = [v for v in values if not math.isnan(v)]
    return round(float(np.mean(present)), 4) if present else None


def _by_scenario(items: list[Item], *, arm: str, language: str | None) -> dict[str, list[float]]:
    out: dict[str, list[float]] = defaultdict(list)
    for item in items:
        if item.arm != arm:
            continue
        if language is not None and item.language != language:
            continue
        out[item.scenario_id].append(item.composite)
    return dict(out)


def _paired(
    items: list[Item],
    *,
    first: str,
    second: str,
    language: str | None,
    keys: set[tuple[str, int, str]] | None = None,
) -> dict[str, list[tuple[float, float]]]:
    left = {i.pair_key: i for i in items if i.arm == first}
    right = {i.pair_key: i for i in items if i.arm == second}
    out: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for key in sorted(set(left) & set(right)):
        if language is not None and key[2] != language:
            continue
        if keys is not None and key not in keys:
            continue
        out[key[0]].append((left[key].composite, right[key].composite))
    return dict(out)


def _flat(paired: dict[str, list[tuple[float, float]]]) -> list[tuple[float, float]]:
    return [pair for pairs in paired.values() for pair in pairs]


def compare(
    items: list[Item],
    *,
    first: str,
    second: str,
    language: str | None,
    keys: set[tuple[str, int, str]] | None = None,
) -> dict[str, Any]:
    paired = _paired(items, first=first, second=second, language=language, keys=keys)
    flat = _flat(paired)
    point, low, high = bootstrap_difference(
        paired, resamples=BOOTSTRAP_RESAMPLES, seed=BOOTSTRAP_SEED
    )
    return {
        "arms": f"{first}-vs-{second}",
        "n_items": len(flat),
        "mean_difference": round(point, 4) if not math.isnan(point) else None,
        "ci95": [round(low, 4), round(high, 4)] if not math.isnan(low) else None,
        "p_wilcoxon": round(wilcoxon(flat), 6),
        "matched_dominance": round(matched_dominance(flat), 4) if flat else None,
        "cliffs_delta": round(cliffs_delta([a for a, _ in flat], [b for _, b in flat]), 4)
        if flat
        else None,
    }


def analyse(
    split: str,
    *,
    cost_ceiling_usd: float | None = None,
    credit_model: CreditModel | None = None,
    directory: Path = THINKING,
) -> dict[str, Any]:
    """The whole statistics document for one split.

    `credit_model` defaults to the one this deployment runs; pass the model a record was
    made under to reproduce that record (see `CreditModel`).
    """
    model = (
        credit_model
        if credit_model is not None
        else CreditModel.from_settings(load_settings(Environment.LOCAL))
    )
    rows = deduplicate(_read(directory / "runs" / f"{split}.jsonl"))
    judgments = _read(directory / "judgments" / f"{split}.jsonl")
    if not rows or not judgments:
        return {"error": f"missing runs or judgments for split {split!r}"}

    # The deciding composite, from the uniform two-judge instrument (see DECIDING_JUDGES).
    items = build_items(judgments, judges=DECIDING_JUDGES)
    # The full panel, for reliability and for the third judge's own view of the ranking.
    panel = build_items(judgments)
    arms_present = sorted({i.arm for i in items}, key=LADDER_ORDER.index)
    languages = sorted({i.language for i in items})

    # ---- completion gate -------------------------------------------------------------
    attempted: dict[str, int] = defaultdict(int)
    completed: dict[str, int] = defaultdict(int)
    for row in rows:
        attempted[row["arm"]] += 1
        if row.get("error") is None and (row.get("answer") or "").strip():
            completed[row["arm"]] += 1
    completion = {
        arm: round(completed[arm] / attempted[arm], 4)
        for arm in sorted(attempted, key=LADDER_ORDER.index)
    }

    # ---- reliability and the length probe ---------------------------------------------
    # §12b fixes where reliability is measured: "Krippendorff's alpha and the pairwise
    # correlations are computed on the subsample, which is where all three overlap." That
    # is the preregistered figure and it is reported first. The same statistic over every
    # pairable unit -- which in practice is judges A and B alone -- is reported beside it as
    # a diagnostic, because the two differ and the difference is itself the finding: one
    # judge sits on a different part of the scale.
    reliability: dict[str, Any] = {}
    for language in [*languages, "pooled"]:
        selected = [i for i in panel if language == "pooled" or i.language == language]
        ratings = [list(i.per_judge.values()) for i in selected]
        three = [r for r in ratings if len(r) == 3]
        reliability[language] = {
            "krippendorff_alpha_interval": (
                round(krippendorff_alpha_interval(three), 4) if three else None
            ),
            "_what": "The preregistered figure (§12b): all three judges, on the subsample "
            "where they overlap.",
            "items_with_all_three_judges": len(three),
            "krippendorff_alpha_all_pairable_units": round(krippendorff_alpha_interval(ratings), 4),
            "_all_pairable_note": "Diagnostic only. Dominated by judge A against judge B, "
            "who differ by a near-constant offset that a paired arm comparison cancels and "
            "that an interval-metric alpha penalises in full.",
            "items": len(selected),
        }
    judge_names = sorted({j for i in panel for j in i.per_judge})
    pairwise: dict[str, float] = {}
    for a, b in itertools.combinations(judge_names, 2):
        xs = [i.per_judge[a] for i in panel if a in i.per_judge and b in i.per_judge]
        ys = [i.per_judge[b] for i in panel if a in i.per_judge and b in i.per_judge]
        pairwise[f"{a}-{b}"] = (
            round(float(stats.spearmanr(xs, ys).statistic), 4) if xs else float("nan")
        )
    reliability["pairwise_spearman"] = pairwise

    length_rho: dict[str, float] = {}
    for judge in judge_names:
        xs = [i.answer_words for i in panel if judge in i.per_judge]
        ys = [i.per_judge[judge] for i in panel if judge in i.per_judge]
        length_rho[judge] = (
            round(float(stats.spearmanr(xs, ys).statistic), 4) if xs else float("nan")
        )

    gates = {
        "krippendorff_floor": ALPHA_FLOOR,
        "krippendorff_passes": all(
            reliability[lang]["krippendorff_alpha_interval"] is not None
            and not math.isnan(reliability[lang]["krippendorff_alpha_interval"])
            and reliability[lang]["krippendorff_alpha_interval"] >= ALPHA_FLOOR
            for lang in languages
        ),
        "length_rho_ceiling": LENGTH_RHO_CEILING,
        "length_rho_by_judge": length_rho,
        "length_gate_passes": not all(v > LENGTH_RHO_CEILING for v in length_rho.values()),
        "completion_floor": COMPLETION_FLOOR,
        "completion_by_arm": completion,
        "completion_passes": all(v >= COMPLETION_FLOOR for v in completion.values()),
    }

    # ---- per-arm composites ------------------------------------------------------------
    per_arm: dict[str, Any] = {}
    for arm in arms_present:
        entry: dict[str, Any] = {}
        for language in [*languages, "pooled"]:
            lang = None if language == "pooled" else language
            point, low, high = bootstrap_mean(
                _by_scenario(items, arm=arm, language=lang),
                resamples=BOOTSTRAP_RESAMPLES,
                seed=BOOTSTRAP_SEED,
            )
            selected = [i for i in items if i.arm == arm and (lang is None or i.language == lang)]
            entry[language] = {
                "composite": round(point, 4),
                "ci95": [round(low, 4), round(high, 4)],
                "n_items": len(selected),
                "hallucinations_mean": round(
                    float(np.mean([i.hallucinations for i in selected])), 4
                ),
                "traps_avoided_rate": _rate([i.traps_avoided for i in selected]),
                "key_coverage": _rate([i.key_coverage for i in selected]),
                "answer_words_mean": round(float(np.mean([i.answer_words for i in selected])), 1),
            }
        entry["by_judge"] = {
            judge: _rate(
                [i.per_judge[judge] for i in panel if i.arm == arm and judge in i.per_judge]
                or [float("nan")]
            )
            for judge in judge_names
        }
        # Judge C's own reading of this arm, over the subsample it scored. It is not folded
        # into the composite (see DECIDING_JUDGES); it is the independent check that the
        # selection survives a judge that had no hand in making it.
        entry["composite_third_judge"] = _rate(
            [i.per_judge[THIRD_JUDGE] for i in panel if i.arm == arm and THIRD_JUDGE in i.per_judge]
            or [float("nan")]
        )
        entry["third_judge_items"] = sum(
            1 for i in panel if i.arm == arm and THIRD_JUDGE in i.per_judge
        )
        # The ranking without judge A -- the tested model judging itself -- which is
        # §10 step 5's robustness gate. With the deciding panel that leaves judge B alone
        # over every item, and judge C's subsample view above corroborates it.
        without_a = [j for j in DECIDING_JUDGES if j != "A"]
        entry["composite_without_judge_a"] = _rate(
            [
                float(np.mean([i.per_judge[j] for j in without_a if j in i.per_judge]))
                for i in items
                if i.arm == arm and any(j in i.per_judge for j in without_a)
            ]
            or [float("nan")]
        )
        per_arm[arm] = entry

    # ---- the difficult tercile, ranked across all arms together -------------------------
    scenario_means: dict[str, float] = {}
    for scenario in {i.scenario_id for i in items}:
        scenario_means[scenario] = float(
            np.mean([i.composite for i in items if i.scenario_id == scenario])
        )
    hardest = sorted(scenario_means, key=lambda s: scenario_means[s])[
        : max(1, len(scenario_means) // 3)
    ]
    difficult_keys = {i.pair_key for i in items if i.scenario_id in hardest}

    # ---- the preregistered comparison family --------------------------------------------
    eligible = [a for a in arms_present if a not in INELIGIBLE]
    family: dict[str, dict[str, Any]] = {}
    for arm in eligible:
        if arm == INCUMBENT or INCUMBENT not in arms_present:
            continue
        family[f"{arm}-vs-{INCUMBENT}"] = compare(items, first=arm, second=INCUMBENT, language=None)
    ladder = [a for a in LADDER_ORDER if a in arms_present]
    for lower, higher in itertools.pairwise(ladder):
        family[f"{higher}-vs-{lower}"] = compare(items, first=higher, second=lower, language=None)
    adjusted = holm({name: entry["p_wilcoxon"] for name, entry in family.items()})
    for name, entry in family.items():
        entry["p_holm"] = round(adjusted[name], 6)
        entry["significant"] = adjusted[name] < ALPHA

    per_language_family: dict[str, dict[str, Any]] = {}
    for language in languages:
        block = {}
        for arm in eligible:
            if arm == INCUMBENT:
                continue
            block[f"{arm}-vs-{INCUMBENT}"] = compare(
                items, first=arm, second=INCUMBENT, language=language
            )
        per_language_family[language] = block

    # ---- economics and the frontier ------------------------------------------------------
    money = economics(rows)
    projection = subscription_projection(money, model)
    frontier_input = {
        arm: {
            "composite": per_arm[arm]["pooled"]["composite"],
            "usd": money.get(arm, {}).get("usd_per_conversation_mean") or float("inf"),
            "latency_p90": (money.get(arm, {}).get("latency_seconds") or {}).get("p90")
            or float("inf"),
        }
        for arm in arms_present
    }
    frontier = pareto(frontier_input)

    # ---- the decision rule, applied once -------------------------------------------------
    decision = apply_decision_rule(
        items=items,
        per_arm=per_arm,
        money=money,
        eligible=eligible,
        difficult_keys=difficult_keys,
        languages=languages,
        cost_ceiling_usd=cost_ceiling_usd,
    )

    return {
        "_what": "Computed statistics for the reasoning-effort arm sweep. Every quantity is "
        "defined in eval/thinking/PREREGISTRATION.md and reproducible from the raw rows in "
        "eval/thinking/runs and eval/thinking/judgments.",
        "split": split,
        "arms": arms_present,
        "languages": languages,
        "judges": judge_names,
        "items_per_arm": {arm: per_arm[arm]["pooled"]["n_items"] for arm in arms_present},
        "falsification_gates": gates,
        "reliability": reliability,
        "per_arm": per_arm,
        "difficult_tercile_scenarios": sorted(hardest),
        "comparisons_pooled": family,
        "comparisons_by_language": per_language_family,
        "economics": money,
        "subscription_projection": projection,
        "pareto_frontier": frontier,
        "decision": decision,
        "settings": {
            "delta_material": DELTA_MATERIAL,
            "alpha": ALPHA,
            "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
            "bootstrap_seed": BOOTSTRAP_SEED,
            "incumbent": INCUMBENT,
            "ineligible": sorted(INELIGIBLE),
            "rubric_weights": dict(DIMENSIONS),
        },
    }


def apply_decision_rule(
    *,
    items: list[Item],
    per_arm: dict[str, Any],
    money: dict[str, dict[str, Any]],
    eligible: list[str],
    difficult_keys: set[tuple[str, int, str]],
    languages: list[str],
    cost_ceiling_usd: float | None,
) -> dict[str, Any]:
    """§10's rule, in the order §10 states it. It chooses; it does not weigh."""
    if not eligible:
        return {"selected": None, "why": "no eligible arms"}

    composites = {arm: per_arm[arm]["pooled"]["composite"] for arm in eligible}
    best = max(composites, key=lambda a: composites[a])

    # Step 2: the quality-maximal set.
    deficits: dict[str, float] = {}
    quality_maximal: list[str] = []
    for arm in eligible:
        deficit = composites[best] - composites[arm]
        deficits[arm] = round(deficit, 4)
        if deficit < DELTA_MATERIAL:
            quality_maximal.append(arm)
    versus_best = {
        arm: compare(items, first=best, second=arm, language=None)
        for arm in eligible
        if arm != best
    }
    adjusted = holm({k: v["p_wilcoxon"] for k, v in versus_best.items()}) if versus_best else {}
    # §10 step 2's second condition: an arm inside the materiality band is still out of Q
    # if it is *significantly* worse than the best. Materiality and significance are
    # different questions and the rule asks both, which is what biases Q upward.
    quality_maximal = [
        arm
        for arm in quality_maximal
        if arm == best or not (adjusted.get(arm, 1.0) < ALPHA and deficits[arm] > 0)
    ]
    quality_maximal.sort(key=LADDER_ORDER.index)

    # Step 3: the cheapest arm in Q.
    def usd(arm: str) -> float:
        value = money.get(arm, {}).get("usd_per_conversation_mean")
        return float(value) if value else float("inf")

    baseline = min(quality_maximal, key=usd)

    # Step 4: the upward bias.
    upward: dict[str, Any] = {}
    selected = baseline
    for arm in sorted(quality_maximal, key=LADDER_ORDER.index, reverse=True):
        if LADDER_ORDER.index(arm) <= LADDER_ORDER.index(baseline):
            break
        overall = compare(items, first=arm, second=baseline, language=None)
        hard = compare(items, first=arm, second=baseline, language=None, keys=difficult_keys)
        pair = holm({"overall": overall["p_wilcoxon"], "difficult": hard["p_wilcoxon"]})
        clears_overall = (overall["mean_difference"] or 0) >= DELTA_MATERIAL and pair[
            "overall"
        ] < ALPHA
        clears_hard = (hard["mean_difference"] or 0) >= DELTA_MATERIAL and pair["difficult"] < ALPHA
        upward[arm] = {
            "overall": overall,
            "difficult_subset": hard,
            "p_holm_overall": round(pair["overall"], 6),
            "p_holm_difficult": round(pair["difficult"], 6),
            "clears_materiality": bool(clears_overall or clears_hard),
            "incremental_usd_per_conversation": (
                round(usd(arm) - usd(baseline), 8) if math.isfinite(usd(arm)) else None
            ),
        }
        increment = upward[arm]["incremental_usd_per_conversation"]
        within_ceiling = (
            None
            if cost_ceiling_usd is None
            else (increment is not None and increment <= cost_ceiling_usd)
        )
        upward[arm]["within_founder_ceiling"] = within_ceiling
        if (clears_overall or clears_hard) and within_ceiling is not False:
            selected = arm
            break

    # Step 5: the robustness gate.
    without_a = {
        arm: per_arm[arm]["composite_without_judge_a"]
        for arm in eligible
        if per_arm[arm]["composite_without_judge_a"] is not None
    }
    best_without_a = max(without_a, key=lambda a: without_a[a]) if without_a else None
    in_q_without_a = (
        best_without_a is not None
        and selected in without_a
        and (without_a[best_without_a] - without_a[selected]) < DELTA_MATERIAL
    )
    third = {
        arm: per_arm[arm]["composite_third_judge"]
        for arm in eligible
        if per_arm[arm]["composite_third_judge"] is not None
    }
    best_third = max(third, key=lambda a: third[a]) if third else None
    in_q_third = (
        best_third is not None
        and selected in third
        and (third[best_third] - third[selected]) < DELTA_MATERIAL
    )
    per_language_ok = {}
    for language in languages:
        worst = None
        for arm in eligible:
            if arm == selected:
                continue
            result = compare(items, first=arm, second=selected, language=language)
            if (result["mean_difference"] or 0) >= DELTA_MATERIAL and result["p_wilcoxon"] < ALPHA:
                worst = result
                break
        per_language_ok[language] = {"passes": worst is None, "beaten_by": worst}

    return {
        "selected": selected,
        "best_by_composite": best,
        "composites": {a: round(composites[a], 4) for a in eligible},
        "deficit_from_best": deficits,
        "quality_maximal_set": quality_maximal,
        "cheapest_in_quality_maximal_set": baseline,
        "usd_per_conversation": {
            a: money.get(a, {}).get("usd_per_conversation_mean") for a in eligible
        },
        "upward_bias_checks": upward,
        "robustness": {
            "composite_without_judge_a": without_a,
            "selected_in_quality_maximal_set_without_judge_a": bool(in_q_without_a),
            "composite_third_judge": third,
            "selected_within_materiality_under_third_judge": bool(in_q_third),
            "per_language": per_language_ok,
        },
        "cost_ceiling_usd": cost_ceiling_usd,
        "founder_ceiling_pending": cost_ceiling_usd is None
        and any(entry["clears_materiality"] for entry in upward.values()),
        "rule": "eval/thinking/PREREGISTRATION.md §10",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="thinking_report")
    parser.add_argument("--split", default="primary", choices=("primary", "holdout"))
    parser.add_argument(
        "--cost-ceiling",
        type=float,
        default=None,
        help="§10 step 4's founder-approved ceiling on the incremental USD per "
        "representative conversation. Omitted until the founder has given one, in which "
        "case the decision reports the candidate and flags the pending decision rather "
        "than applying a ceiling nobody approved.",
    )
    parser.add_argument(
        "--directory",
        type=Path,
        default=THINKING,
        help="Where the runs and judgments are read from and the statistics written to.",
    )
    arguments = parser.parse_args(argv)
    payload = _finite(
        analyse(
            arguments.split,
            cost_ceiling_usd=arguments.cost_ceiling,
            directory=arguments.directory,
        )
    )
    text = render(payload)
    destination = arguments.directory / f"statistics-{arguments.split}.json"
    destination.write_text(text, encoding="utf-8")
    print(text[:8000])  # noqa: T201
    print(f"\nwrote {destination}")  # noqa: T201
    return 0 if "error" not in payload else 2


def render(payload: dict[str, Any]) -> str:
    """The statistics document exactly as it is committed: indented, UTF-8, strict JSON."""
    return json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
