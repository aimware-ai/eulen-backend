"""Phase E: the larger family of configurations, scored on the exploration set (C4 close-out).

```
uv run python -m tools.free_stack_explore score    --split heldout
uv run python -m tools.free_stack_explore shortlist --split heldout
```

`eval/papers/FREE_STACK_CORE_S2_PREREGISTRATION.md` §5 and §9 define everything here; this module is
those sections as code, and changing it is a deviation.

**What it is for.** The held-out set's results were read to choose plan A4, so they can no longer
confirm A4 — but they are the only graded evidence there is for CORE and Semantic Scholar until
the sealed set (v3) has been read, and they can say which configurations are worth testing on it.
This module scores *every* subset of the recorded sources on the fused page (4 095 for an Arabic
question, 255 for an English one), builds the screening set (§9.2), and — after the screening set
has been reranked — the shortlist (§9.3) that the sealed set is scored on and nothing else. Its
scores never choose what ships.

**Why every subset and not a hand-picked few.** The configuration a hand-picked few would miss is
the one nobody thought of: a pair of sources neither of which is good alone. The family is small
enough to enumerate, the recorded lists make each page a replay rather than a request, and the
multiplicity is handled where it belongs — by choosing what is *tested* here and what *ships* on
data this module never saw.

**Deterministic.** The family is enumerated in a fixed order, every tie is broken by a total order,
and the output is sorted; the same evidence gives the same bytes
(`tests/tools/test_free_stack_explore.py`).
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import statistics
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any, Final

from tools import free_stack_data as data
from tools import free_stack_lattice as lattice
from tools import free_stack_split as split
from tools.free_stack_lattice import Config
from tools.free_stack_metrics import PRIMARY, Grades
from tools.paths import REPOSITORY_ROOT, fingerprint

OUTPUT_DIRECTORY: Final = REPOSITORY_ROOT / "eval/launch/free-stack-v3"
PREREGISTRATION: Final = REPOSITORY_ROOT / "eval/papers/FREE_STACK_CORE_S2_PREREGISTRATION.md"

PROVIDER_ORDER: Final[tuple[str, ...]] = (
    "openalex",
    "doaj",
    "crossref",
    "pubmed",
    "springer",
    "arxiv",
    "core",
    "semanticscholar",
)
"""Every provider, in the order the sources are enumerated."""

ENGLISH_SOURCES: Final[tuple[str, ...]] = tuple(f"{provider}-en" for provider in PROVIDER_ORDER)
"""What an English question's recorded lists are (§4)."""

ARABIC_NATIVE: Final[tuple[str, ...]] = ("openalex-ar", "doaj-ar", "core-ar", "semanticscholar-ar")
"""The sources that read Arabic. Only an Arabic question has them."""

TOP_BY_FUSED: Final = 12
BEST_BY_SIZE: Final = range(1, 7)
SCREENING_CAP: Final = 40
SHORTLIST_BY_RERANKED: Final = 6
"""§9: the twelve highest by fused nDCG, the best at each of one to six providers, at most forty in
all; six by reranked nDCG into the shortlist."""

ADDITIONS: Final[tuple[tuple[str, ...], ...]] = (
    ("core-en",),
    ("core-ar",),
    ("semanticscholar-en",),
    ("semanticscholar-ar",),
    ("core-en", "core-ar"),
    ("semanticscholar-en", "semanticscholar-ar"),
)
"""§9.2: the shipping plan plus each of the new sources, and each new provider in both languages."""


def sources_for(language: str) -> tuple[str, ...]:
    """The recorded sources a question of `language` has."""
    if language == "en":
        return ENGLISH_SOURCES
    return (*ENGLISH_SOURCES, *ARABIC_NATIVE)


def providers_of(sources: Iterable[str]) -> frozenset[str]:
    return frozenset(source.rsplit("-", 1)[0] for source in sources)


def family(language: str) -> tuple[Config, ...]:
    """Every non-empty subset of `language`'s sources, smallest first, as configurations (§5)."""
    universe = sources_for(language)
    return tuple(
        lattice.family_config(subset)
        for size in range(1, len(universe) + 1)
        for subset in itertools.combinations(universe, size)
    )


def shipping(language: str) -> Config:
    """Plan A4 as a configuration of the family: OpenAlex and Crossref in English, plus Arabic
    OpenAlex for an Arabic question."""
    base = {"openalex-en", "crossref-en"}
    return lattice.family_config(base | ({"openalex-ar"} if language == "ar" else set()))


def references(language: str) -> tuple[Config, ...]:
    """The configurations the screening set always holds (§9.2): A4, A2, every single source, and
    A4 plus each addition."""
    universe = sources_for(language)
    out: dict[str, Config] = {}
    base = set(shipping(language).primary)
    for config in (
        shipping(language),
        lattice.family_config({"openalex-en", "crossref-en"}),
        *(lattice.family_config({source}) for source in universe),
        *(
            lattice.family_config(base | set(extra))
            for extra in ADDITIONS
            if set(extra) <= set(universe)
        ),
    ):
        out[config.name] = config
    return tuple(out.values())


# ------------------------------------------------------------------------- the pages ---

_STATE: dict[str, Any] = {}


def _prepare(split_value: str, now_year: int) -> None:
    """A worker process's one-time load of the recorded lists."""
    _STATE["calls"] = data.load_calls(data.calls_path(data.Split(split_value)))
    _STATE["year"] = now_year


def _pages_of(
    task: tuple[str, tuple[str, ...]],
) -> tuple[str, list[str], dict[str, tuple[int, ...] | None]]:
    """One query's page for each named configuration, as indexes into the query's own key table.

    Indexes rather than keys: a family of four thousand pages of ten keys each is forty thousand
    strings a query, and a hundred queries of them do not need to cross a process boundary as text.
    """
    query_id, names = task
    configs = [lattice.lookup(name) for name in names]
    found = lattice.pages(_STATE["calls"][query_id], configs, now_year=_STATE["year"])
    table: dict[str, int] = {}
    pages: dict[str, tuple[int, ...] | None] = {}
    for name, page in found.items():
        pages[name] = (
            None if page is None else tuple(table.setdefault(key, len(table)) for key in page)
        )
    return query_id, list(table), pages


class Pages:
    """Configuration pages for a set of queries, computed once and read many times."""

    def __init__(self) -> None:
        self._by_query: dict[str, tuple[list[str], dict[str, tuple[int, ...] | None]]] = {}

    def add(
        self, query_id: str, table: list[str], pages: dict[str, tuple[int, ...] | None]
    ) -> None:
        self._by_query[query_id] = (table, pages)

    def queries(self) -> list[str]:
        return sorted(self._by_query)

    def page(self, query_id: str, name: str) -> list[str] | None:
        table, pages = self._by_query[query_id]
        found = pages[name]
        return None if found is None else [table[index] for index in found]

    def keys(self, query_id: str) -> set[str]:
        table, pages = self._by_query[query_id]
        used = {index for page in pages.values() if page is not None for index in page}
        return {table[index] for index in used}


def compute_pages(
    split_: data.Split,
    ids: Sequence[str],
    configs: Sequence[Config],
    *,
    now_year: int,
    workers: int | None = None,
) -> Pages:
    """The page of every configuration for every query in `ids`, across worker processes.

    One process per core: the replay is pure Python over the recorded lists, about 3 ms a page, and
    a language's family is four thousand pages for each of a hundred queries.
    """
    names = tuple(config.name for config in configs)
    tasks = [(query_id, names) for query_id in ids]
    result = Pages()
    count = workers if workers is not None else max(1, min(os.cpu_count() or 1, 8))
    if count == 1 or len(tasks) < 2:
        _prepare(split_.value, now_year)
        for task in tasks:
            query_id, table, pages = _pages_of(task)
            result.add(query_id, table, pages)
        return result
    with ProcessPoolExecutor(
        max_workers=count, initializer=_prepare, initargs=(split_.value, now_year)
    ) as pool:
        for query_id, table, pages in pool.map(_pages_of, tasks, chunksize=1):
            result.add(query_id, table, pages)
    return result


# ------------------------------------------------------------------------- scoring ---


def order_key(config: Config, mean: float) -> tuple[float, int, str]:
    """A total order over configurations: higher mean, then fewer providers, then the name."""
    return (-mean, config.size, config.name)


def score_family(
    pages: Pages,
    grades: Grades,
    configs: Sequence[Config],
) -> dict[str, dict[str, Any]]:
    """Each configuration's mean fused nDCG@10 over the queries whose every page is gradable.

    A query counts for a configuration only if its pool is complete (`Grades.incomplete`) and every
    work on the configuration's own page has a grade, which reads the grades and the pages alone, so
    what is left out cannot depend on how any configuration performed. The count is reported.
    """
    incomplete = grades.incomplete()
    totals: dict[str, list[float]] = {config.name: [] for config in configs}
    for query_id in pages.queries():
        if query_id in incomplete:
            continue
        for config in configs:
            page = pages.page(query_id, config.name)
            if page is None or not all(grades.known(query_id, key) for key in page[: data.PAGE]):
                continue
            totals[config.name].append(float(grades.score(query_id, page).get(PRIMARY)))
    result: dict[str, dict[str, Any]] = {}
    for config in configs:
        values = totals[config.name]
        result[config.name] = {
            "sources": sorted(config.primary),
            "providers": config.size,
            "queries": len(values),
            "mean_fused_ndcg": round(statistics.fmean(values), 4) if values else None,
        }
    return result


def screening_set(
    scores: Mapping[str, Mapping[str, Any]], language: str, *, cap: int = SCREENING_CAP
) -> list[str]:
    """§9.2: the configurations worth reranking, by name, best first.

    The twelve highest by fused nDCG@10, the best at each of one to six providers, and the
    references (A4, A2, every single source, A4 plus each addition). Capped: if the union is larger
    than `cap`, the lowest-ranked of the twelve are dropped first, then the lowest-ranked
    best-of-size; the references never are.
    """
    configs = {name: lattice.lookup(name) for name in scores}
    ranked = sorted(
        (name for name, row in scores.items() if row["mean_fused_ndcg"] is not None),
        key=lambda name: order_key(configs[name], float(scores[name]["mean_fused_ndcg"])),
    )
    top = ranked[:TOP_BY_FUSED]
    best_by_size: list[str] = []
    for size in BEST_BY_SIZE:
        at_size = [name for name in ranked if configs[name].size == size]
        if at_size:
            best_by_size.append(at_size[0])
    pinned = [config.name for config in references(language) if config.name in scores]
    chosen: list[str] = list(dict.fromkeys([*pinned, *best_by_size, *top]))
    droppable = [name for name in reversed(ranked) if name in chosen and name not in pinned]
    while len(chosen) > cap and droppable:
        chosen.remove(droppable.pop(0))
    return sorted(
        chosen,
        key=lambda name: order_key(configs[name], float(scores[name]["mean_fused_ndcg"] or 0.0)),
    )


def english_closure(arabic: Iterable[str]) -> list[str]:
    """§8: the English configuration of every Arabic one — its `-en` sources alone."""
    closed = {
        lattice.family_config(
            source for source in lattice.lookup(name).primary if source.endswith("-en")
        ).name
        for name in arabic
        if any(source.endswith("-en") for source in lattice.lookup(name).primary)
    }
    return sorted(closed)


def shortlist_of(
    screening: Sequence[str],
    reranked: Mapping[str, float],
    language: str,
) -> list[str]:
    """§9.3: the six highest by reranked nDCG@10 among `screening`, plus the references, sorted."""
    configs = {name: lattice.lookup(name) for name in screening}
    best = sorted(
        (name for name in screening if name in reranked),
        key=lambda name: order_key(configs[name], reranked[name]),
    )[:SHORTLIST_BY_RERANKED]
    pinned = [config.name for config in references(language) if config.name in configs]
    return sorted(dict.fromkeys([*pinned, *best]))


# ------------------------------------------------------------------ what gets pooled ---


def shortlist_path() -> Path:
    return OUTPUT_DIRECTORY / "shortlist.json"


def load_shortlist(language: str) -> tuple[Config, ...]:
    """The committed shortlist for `language`, as configurations; raises if it was never frozen."""
    path = shortlist_path()
    if not path.exists():
        raise FileNotFoundError(
            f"{path} does not exist: the shortlist is frozen before v3 is scored"
        )
    document = json.loads(path.read_text(encoding="utf-8"))
    return tuple(lattice.lookup(name) for name in document["languages"][language]["shortlist"])


def pool_configs(split_: data.Split, language: str) -> tuple[Config, ...]:
    """The configurations whose pages a split's grading pool must hold (§6).

    Everything in the family on the exploration set, where the point is to look at all of it; only
    the frozen shortlist on the sealed one, where nothing else is scored.
    """
    if split_ is data.Split.CONFIRM:
        return load_shortlist(language)
    return family(language)


def pool_keys(split_: data.Split, *, now_year: int) -> dict[str, set[str]]:
    """For every query of the split, the works on any page of `pool_configs` (§6's pool)."""
    calls = data.load_calls(data.calls_path(split_))
    wanted: dict[str, set[str]] = {}
    for language in split.LANGUAGES:
        ids = sorted(q for q, record in calls.items() if record.language == language)
        found = compute_pages(split_, ids, pool_configs(split_, language), now_year=now_year)
        for query_id in ids:
            wanted[query_id] = found.keys(query_id)
    return wanted


# -------------------------------------------------------------------------- command ---


def output_path(split_: data.Split, name: str) -> Path:
    return OUTPUT_DIRECTORY / f"{name}-{split_.value}.json"


def score(split_: data.Split) -> dict[str, Any]:
    """Score the family on `split_` and write the table (§9.1)."""
    from tools import free_stack_v2 as campaign

    calls = data.load_calls(data.calls_path(split_))
    grades = Grades(data.load_all_grades(split_, added=True))
    now_year = campaign.discovery_year(split_)
    languages: dict[str, Any] = {}
    for language in split.LANGUAGES:
        ids = sorted(q for q, record in calls.items() if record.language == language)
        configs = family(language)
        table = score_family(
            compute_pages(split_, ids, configs, now_year=now_year), grades, configs
        )
        languages[language] = {
            "questions": len(ids),
            "configurations": len(table),
            "scores": dict(sorted(table.items())),
            "screening": screening_set(table, language),
        }
    return {
        "_set": "free-stack-explore",
        "split": split_.value,
        "preregistration": fingerprint(PREREGISTRATION),
        "languages": languages,
    }


def write(document: Mapping[str, Any], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("score", "score every configuration of the family on the fused page"),
        ("shortlist", "freeze the shortlist from the reranked screening set"),
    ):
        command = sub.add_parser(name, help=text)
        command.add_argument("--split", choices=["heldout"], default="heldout")
    arguments = parser.parse_args(argv)
    split_ = data.Split(arguments.split)
    if arguments.command == "score":
        path = write(score(split_), output_path(split_, "explore"))
        print(f"wrote {path}")  # noqa: T201 — this is a CLI
        return 0
    path = write(build_shortlist(split_), shortlist_path())
    print(f"wrote {path}")  # noqa: T201 — this is a CLI
    return 0


def build_shortlist(split_: data.Split) -> dict[str, Any]:
    """§9.3: read the reranked screening set and freeze the shortlist for the sealed set."""
    from tools import free_stack_decide as decide

    explored = json.loads(output_path(split_, "explore").read_text(encoding="utf-8"))
    evidence = decide.load_evidence(split_, added=True)
    languages: dict[str, Any] = {}
    chosen: dict[str, list[str]] = {}
    for language in ("ar", "en"):
        screening = list(explored["languages"][language]["screening"])
        if language == "en":
            screening = sorted(set(screening) | set(english_closure(chosen.get("ar", []))))
        ids = evidence.ids(language)
        reranked: dict[str, float] = {}
        counts: dict[str, int] = {}
        for name in screening:
            pages = decide.reranked_vectors(evidence, ids, name, "question")
            if not pages:
                continue
            values = [
                float(evidence.grades.score(query_id, page).get(PRIMARY))
                for query_id, page in pages.items()
            ]
            reranked[name] = statistics.fmean(values)
            counts[name] = len(values)
        shortlist = shortlist_of(screening, reranked, language)
        if language == "ar":
            chosen["ar"] = shortlist
        else:
            shortlist = sorted(set(shortlist) | set(english_closure(chosen.get("ar", []))))
        languages[language] = {
            "screening": screening,
            "reranked_nDCG": {name: round(reranked[name], 4) for name in sorted(reranked)},
            "queries": counts,
            "shortlist": shortlist,
        }
    return {
        "_set": "free-stack-shortlist",
        "frozen_from": split_.value,
        "preregistration": fingerprint(PREREGISTRATION),
        "explore": fingerprint(output_path(split_, "explore")),
        "languages": languages,
    }


if __name__ == "__main__":
    raise SystemExit(main())
