"""Arms, pages and per-query metrics for the v2 campaign (C4).

Everything here is pure: recorded cells and grades in, numbers out. The tuning tools each carried
their own copy of the arm definitions (`free_stack_ablation.ARMS`, `free_stack_contribution`'s
leave-one-out, `free_stack_production`'s topology) and their own reading of the raw file; this is
the one place the v2 arms are defined, so the report, the pre-registration and the tests all say the
same thing about what "production", "before" and "without Springer" mean.

**An ungraded work on a page is an error, not a zero.** The tuning campaign scored a work nobody had
graded as irrelevant, and that overstated the translated arm's failure by 0.100 before it was
caught. `Grades.page` raises `UngradedError` naming the pair instead, so a report cannot be produced
from a pool that missed a work a page holds — the pool is built to make that impossible
(`free_stack_data.pool_keys`) and this is what checks it was.

**Metrics.** All at the page depth (`data.PAGE`, ten), all from the tuning campaign's own functions
so a held-out figure and a tuning figure are the same quantity:

- `ndcg` — nDCG@10, `fixed_depth` convention (a missing position is zero gain, the ideal is the
  query's whole graded pool), exponential gain. **The primary metric**: it is recall-aware and it is
  the one every topology decision was read against.
- `ndcg_self` — nDCG@10 against the ideal ordering of the page's own works, which measures ordering
  alone and is the reading a reorder-only stage (the reranker) is judged on.
- `p10` — relevant works over ten (`precision_fixed`), and `p10_returned` — over the works returned
  (the registered rule of the tuning headline).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from tools.free_stack_data import PAGE, PROVIDERS, Cell, QueryRecord, Replay
from tools.free_stack_ndcg import exponential_gain, ndcg_fixed_depth, ndcg_returned_ideal
from tools.paper_retrieval_comparison import RELEVANT_AT

WEIGHTS: Final[Mapping[str, float]] = dict.fromkeys(PROVIDERS, 1.0)
"""Every provider's fusion weight. `plans.py` sets every weight to 1.0 (a weight below ~0.87 is an
elimination, not a preference), and the campaign asks the plan, so this is the plan's."""

LEGACY_ORDER: Final[tuple[str, ...]] = (
    "openalex",
    "doaj",
    "crossref",
    "pubmed",
    "arxiv",
    "springer",
)
"""The order the shipped stack concatenated providers in, before fusion — `AcademicSource`'s old
`_deduplicate`, reproduced by the tuning campaign's `before` arm."""

METRICS: Final[tuple[str, ...]] = ("ndcg", "ndcg_self", "p10", "p10_returned")
PRIMARY: Final = "ndcg"


class UngradedError(RuntimeError):
    """A page holds a work no grade covers."""


@dataclass(frozen=True, slots=True)
class Scored:
    """One page's metrics."""

    ndcg: float
    ndcg_self: float
    p10: float
    p10_returned: float
    returned: int
    relevant: int

    def get(self, metric: str) -> float:
        return float(getattr(self, metric))


class Grades:
    """`(query, key) -> grade`, indexed by query so a page lookup is not a scan of every grade."""

    def __init__(self, grades: Mapping[tuple[str, str], int]) -> None:
        self._by_query: dict[str, dict[str, int]] = defaultdict(dict)
        for (query_id, key), grade in grades.items():
            self._by_query[query_id][key] = grade

    def pool(self, query_id: str) -> list[int]:
        """The query's graded relevances — the ideal every nDCG is normalised by."""
        return [grade for grade in self._by_query.get(query_id, {}).values() if grade >= 0]

    def graded(self, query_id: str) -> dict[str, int]:
        """Every graded work of a query and its grade; an ungraded pair is absent, not zero."""
        return {key: mark for key, mark in self._by_query.get(query_id, {}).items() if mark >= 0}

    def ungraded(self, query_id: str) -> set[str]:
        return {key for key, grade in self._by_query.get(query_id, {}).items() if grade < 0}

    def known(self, query_id: str, key: str) -> bool:
        """Whether this pair has a grade — an ungraded pair is missing, never zero."""
        return self._by_query.get(query_id, {}).get(key, -1) >= 0

    def incomplete(self) -> frozenset[str]:
        """The queries with an ungraded pair in their pool.

        Their ideal ranking is unknown — a pooled work nobody graded might be the best one — so
        every nDCG they would give is a guess, and they are left out of every score rather than
        scored as if the missing work were irrelevant. The rule reads the grades file alone, so
        what is left out cannot depend on how any arm performed.
        """
        return frozenset(
            query_id
            for query_id, marks in self._by_query.items()
            if any(mark < 0 for mark in marks.values())
        )

    def page(self, query_id: str, keys: Sequence[str]) -> list[int]:
        """The grades of a page, in order; raises where any work on it is ungraded."""
        known = self._by_query.get(query_id, {})
        missing = [key for key in keys if known.get(key, -1) < 0]
        if missing:
            raise UngradedError(
                f"{query_id}: {len(missing)} ungraded work(s), first {missing[0]!r}"
            )
        return [known[key] for key in keys]

    def score(self, query_id: str, keys: Sequence[str]) -> Scored:
        """A page's metrics at depth ten."""
        page = list(keys[:PAGE])
        marks = self.page(query_id, page)
        pool = self.pool(query_id)
        relevant = sum(1 for mark in marks if mark >= RELEVANT_AT)
        return Scored(
            ndcg=ndcg_fixed_depth(marks, pool, PAGE, exponential_gain),
            ndcg_self=ndcg_returned_ideal(marks, PAGE, exponential_gain),
            p10=relevant / PAGE,
            p10_returned=relevant / len(marks) if marks else 0.0,
            returned=len(marks),
            relevant=relevant,
        )


def planned(cells: Mapping[str, Cell]) -> tuple[str, ...]:
    """The providers the production plan asked for this query, measured or not."""
    return tuple(name for name in PROVIDERS if name in cells and not cells[name].extra)


def extras(cells: Mapping[str, Cell]) -> tuple[str, ...]:
    """The providers asked only for measurement."""
    return tuple(name for name in PROVIDERS if name in cells and cells[name].extra)


def fully_measured(cells: Mapping[str, Cell]) -> bool:
    """Whether every provider the plan asked answered — the cleanest reading of production."""
    asked = planned(cells)
    return bool(asked) and all(cells[name].measured for name in asked)


def before_page(cells: Mapping[str, Cell]) -> list[str]:
    """The `before` arm's page: providers concatenated in legacy order, distinct, cut at ten.

    A provider that was refused contributes nothing — as it did in production, which had no way to
    tell a refusal from an empty answer either. The difference is that the record now can.
    """
    seen: set[str] = set()
    page: list[str] = []
    for name in LEGACY_ORDER:
        cell = cells.get(name)
        if cell is None or not cell.measured:
            continue
        for work in cell.works:
            if work.key not in seen:
                seen.add(work.key)
                page.append(work.key)
    return page[:PAGE]


class Arms:
    """One query's pages under every arm the report reads, replayed from its recorded cells.

    `language_gate` selects which production the pages are replayed as: `False` is production now
    (a candidate's language is relabelled and nothing is dropped for it), `True` the production
    the held-out round was measured under, whose language check dropped an English work from an
    Arabic turn."""

    def __init__(self, record: QueryRecord, *, now_year: int, language_gate: bool = False) -> None:
        self.record = record
        self.language_gate = language_gate
        self.cells = record.cells("after")
        self.before = before_page(record.cells("before")) if record.cells("before") else None
        self.replay = Replay(self.cells, language=record.asked_language, now_year=now_year)
        self.planned = planned(self.cells)
        self.extras = extras(self.cells)

    def page(self, providers: Sequence[str], *, refine: bool = True) -> list[str]:
        """The production page from `providers`, ordered as `AcademicSource` would order it."""
        ordered = self.replay.order(
            providers, WEIGHTS, refine=refine, language_gate=self.language_gate
        )
        return [item.key for item in ordered][:PAGE]

    @property
    def production(self) -> list[str]:
        return self.page(self.planned)

    def without(self, provider: str) -> list[str]:
        return self.page([name for name in self.planned if name != provider])

    def with_(self, *added: str) -> list[str]:
        return self.page([*self.planned, *[name for name in added if name in self.extras]])

    def measured(self, provider: str) -> bool:
        cell = self.cells.get(provider)
        return cell is not None and cell.measured


__all__ = [
    "LEGACY_ORDER",
    "METRICS",
    "PRIMARY",
    "WEIGHTS",
    "Arms",
    "Grades",
    "Scored",
    "UngradedError",
    "before_page",
    "extras",
    "fully_measured",
    "planned",
]
