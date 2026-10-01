"""Where the retrieval plan cannot see, in Arabic and in English, from the paid grades alone (C4).

```
uv run python -m tools.free_stack_blindspots --split heldout
```

**Zero cost and offline.** Every figure is computed from evidence already committed — the recorded
provider lists, the pooled works and the grades — so the analysis can be rerun, and is byte
reproducible (`tests/tools/test_free_stack_blindspots.py`).

**What it asks, for each question, of the works graded relevant (`RELEVANT_AT`):**

* *Coverage* — was the work returned by any recorded source list, and by which? A relevant work no
  source returned is not a ranking failure, it is a source failure, and adding ranking cannot
  recover it.
* *Plan reach* — of the relevant works some source returned, how many were returned by the sources
  the shipping plan (A4) consults, and how many only by a source it does not?
* *Page capture* — how many of the relevant works the plan's sources returned reach its top ten?
  The rest are ranking failures: retrieved, then lost.
* *The language of the evidence* — what language the relevant works are written in (from their own
  text, `LanguageResolver`), and which sources return the Arabic ones.

**Every "missed" count is a lower bound on what is missed, and the bias is stated.** The pool holds
the works on a top-ten page of some configuration; a relevant work ranked eleventh in every list was
never graded. That bias makes coverage look better than it is, for every source alike.

The answer to "does the plan have a blind spot" is the per-question classification: a question whose
page holds no relevant work is either *unanswerable from the pool* (no source returned a relevant
work), a *source blind spot* (a relevant work exists in a source the plan does not consult) or a
*ranking blind spot* (the plan's own sources returned it and it did not reach the page).
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from eulen.knowledge.external.language import LanguageResolver
from tools import free_stack_data as data
from tools import free_stack_lattice as lattice
from tools import free_stack_split as split
from tools import free_stack_v2 as campaign
from tools.free_stack_metrics import Grades
from tools.free_stack_ndcg import exponential_gain, ndcg_fixed_depth
from tools.paper_retrieval_comparison import RELEVANT_AT

OUTPUT_DIRECTORY: Final = Path("eval/launch/free-stack-v2")
SHIPPING: Final = "A4"
"""The configuration the retrieval plan is, for the purposes of "what the plan's sources return"."""

SHORTLIST: Final = 40
"""How many fused works the reranker sees (`retrieval_rerank_candidates`)."""

STRUGGLING: Final = 0.3
"""A page with nDCG@10 below this is one the plan handled badly enough to classify."""


def output_path(split_: data.Split) -> Path:
    return OUTPUT_DIRECTORY / f"blindspots-{split_.value}.json"


def listed(cells: Mapping[str, data.Cell], source: str) -> list[str]:
    """The keys a source returned for a query, in its own order; empty if it was not measured."""
    cell = cells.get(source)
    if cell is None or not cell.measured:
        return []
    return [work.key for work in cell.works]


def oracle(grades: Grades, query_id: str, keys: set[str]) -> float:
    """The nDCG@10 a perfect ranking of `keys` would have: their best ten graded works, in order.

    The ceiling a source set puts on any ranker. Works in `keys` nobody graded are not counted, so
    it is a lower bound on the ceiling (the pool's bias, stated in the module docstring).
    """
    known = grades.graded(query_id)
    marks = sorted((known[key] for key in keys if key in known), reverse=True)[: data.PAGE]
    return ndcg_fixed_depth(marks, grades.pool(query_id), data.PAGE, exponential_gain)


def mean_of(rows: Sequence[Mapping[str, Any]], field: str) -> float | None:
    return round(statistics.fmean(row[field] for row in rows), 4) if rows else None


def classify(
    page_relevant: int,
    pool_relevant: int,
    found_anywhere: int,
    found_by_plan: int,
) -> str:
    """Why a struggling question struggled, in the order the causes can be told apart."""
    if pool_relevant == 0:
        return "nothing_relevant_in_the_pool"
    if found_anywhere == 0:
        return "no_source_returned_a_relevant_work"
    if found_by_plan == 0:
        return "source_blind_spot"
    if page_relevant == 0:
        return "ranking_blind_spot"
    return "partial"


def analyse(split_: data.Split, *, now_year: int) -> dict[str, Any]:
    queries = {row.id: row for row in campaign.load_queries(split_)}
    calls = data.load_calls(data.calls_path(split_))
    grades = Grades(data.load_all_grades(split_, added=True))
    incomplete = grades.incomplete()
    works = campaign.load_works(split_)
    resolver = LanguageResolver(
        arabic_ratio=load_settings(Environment.TEST).arabic_verification_ratio
    )
    decisions = campaign.load_decisions(split_)
    config = lattice.NAMED[SHIPPING]

    def text_language(query_id: str, key: str) -> str:
        work = works.get((query_id, key))
        if work is None:
            return "unknown"
        return resolver.resolve(work.language, title=work.title, abstract=work.abstract).language

    report: dict[str, Any] = {}
    for language in split.LANGUAGES:
        ids = sorted(
            query_id
            for query_id, row in queries.items()
            if row.language == language and query_id in calls and query_id not in incomplete
        )
        per_query: list[dict[str, Any]] = []
        per_source_found: Counter[str] = Counter()
        per_source_arabic: Counter[str] = Counter()
        relevant_language: Counter[str] = Counter()
        only_outside_plan: Counter[str] = Counter()
        slots: dict[str, Counter[str]] = {"page": Counter(), "shortlist": Counter()}
        slots_relevant: dict[str, Counter[str]] = {"page": Counter(), "shortlist": Counter()}
        for query_id in ids:
            record = calls[query_id]
            cells = lattice.source_cells(record)
            replay = data.Replay(cells, language=record.asked_language, now_year=now_year)
            page = lattice.page(config, cells, replay) or []
            page_shortlist = lattice.page(config, cells, replay, depth=SHORTLIST) or []
            relevant = {key for key, mark in grades.graded(query_id).items() if mark >= RELEVANT_AT}
            returned = {source: set(listed(cells, source)) for source in cells}
            anywhere = set().union(*returned.values()) if returned else set()
            plan_sources = [source for source in config.primary if source in returned]
            by_plan = set().union(*(returned[s] for s in plan_sources)) if plan_sources else set()
            found_anywhere = relevant & anywhere
            found_by_plan = relevant & by_plan
            on_page = relevant & set(page[: data.PAGE])
            for key in found_anywhere:
                lang = text_language(query_id, key)
                relevant_language[lang] += 1
                for source, keys in returned.items():
                    if key in keys:
                        per_source_found[source] += 1
                        if lang == "ar":
                            per_source_arabic[source] += 1
                if key not in by_plan:
                    for source, keys in returned.items():
                        if key in keys:
                            only_outside_plan[source] += 1
            known = grades.graded(query_id)
            for name, listing in (("page", page), ("shortlist", page_shortlist)):
                for key in listing:
                    lang = text_language(query_id, key)
                    slots[name][lang] += 1
                    if known.get(key, -1) >= RELEVANT_AT:
                        slots_relevant[name][lang] += 1
            score = grades.score(query_id, page).ndcg if page else 0.0
            decision = decisions.get(query_id)
            per_query.append(
                {
                    "query_id": query_id,
                    "discipline": queries[query_id].discipline,
                    "ndcg": score,
                    "pool_relevant": len(relevant),
                    "found_anywhere": len(found_anywhere),
                    "found_by_plan": len(found_by_plan),
                    "on_page": len(on_page),
                    "english_terms": bool(decision and (decision.terms or decision.phrases)),
                    "plan_oracle": oracle(grades, query_id, by_plan),
                    "all_sources_oracle": oracle(grades, query_id, anywhere),
                    "shortlist_relevant": len(relevant & set(page_shortlist)),
                }
            )
        struggling = [q for q in per_query if q["ndcg"] < STRUGGLING]
        causes = Counter(
            classify(q["on_page"], q["pool_relevant"], q["found_anywhere"], q["found_by_plan"])
            for q in struggling
        )
        by_discipline: dict[str, list[float]] = defaultdict(list)
        for q in per_query:
            by_discipline[q["discipline"]].append(q["ndcg"])
        report[language] = {
            "questions": len(per_query),
            "mean_ndcg_of_the_plan": round(statistics.fmean(q["ndcg"] for q in per_query), 4)
            if per_query
            else None,
            "relevant_works": sum(q["pool_relevant"] for q in per_query),
            "relevant_found_by_some_source": sum(q["found_anywhere"] for q in per_query),
            "relevant_found_by_the_plans_sources": sum(q["found_by_plan"] for q in per_query),
            "relevant_on_the_plans_page": sum(q["on_page"] for q in per_query),
            "relevant_by_text_language": dict(sorted(relevant_language.items())),
            "relevant_found_per_source": dict(sorted(per_source_found.items())),
            "relevant_arabic_found_per_source": dict(sorted(per_source_arabic.items())),
            "relevant_found_only_outside_the_plan_per_source": dict(
                sorted(only_outside_plan.items())
            ),
            "headroom_ndcg": {
                "page_of_the_plan": mean_of(per_query, "ndcg"),
                "ceiling_of_the_plans_sources": mean_of(per_query, "plan_oracle"),
                "ceiling_of_every_recorded_source": mean_of(per_query, "all_sources_oracle"),
            },
            "the_plans_slots_by_text_language": {
                name: {
                    lang: {
                        "works": count,
                        "relevant": slots_relevant[name][lang],
                        "relevant_rate": round(slots_relevant[name][lang] / count, 4),
                    }
                    for lang, count in sorted(counter.items())
                }
                for name, counter in slots.items()
            },
            "relevant_in_the_reranker_shortlist": sum(q["shortlist_relevant"] for q in per_query),
            "struggling_questions": len(struggling),
            "struggling_causes": dict(sorted(causes.items())),
            "struggling_by_discipline": dict(
                sorted(Counter(q["discipline"] for q in struggling).items())
            ),
            "mean_ndcg_by_discipline": {
                name: round(statistics.fmean(values), 4)
                for name, values in sorted(by_discipline.items())
            },
            "without_english_terms": {
                "questions": sum(1 for q in per_query if not q["english_terms"]),
                "mean_ndcg": round(
                    statistics.fmean(
                        [q["ndcg"] for q in per_query if not q["english_terms"]] or [0.0]
                    ),
                    4,
                ),
            },
        }
    return {
        "_set": "free-stack-blindspots",
        "split": split_.value,
        "configuration": SHIPPING,
        "relevant_at": RELEVANT_AT,
        "struggling_below_ndcg": STRUGGLING,
        "languages": report,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=[s.value for s in data.Split], default="heldout")
    arguments = parser.parse_args(argv)
    split_ = data.Split(arguments.split)
    document = analyse(split_, now_year=campaign.discovery_year(split_))
    path = output_path(split_)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {path}")  # noqa: T201 — this is a CLI
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
