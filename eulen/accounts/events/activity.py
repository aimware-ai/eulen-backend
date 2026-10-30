"""The `activity` dimension: which piece of work spent this money (§32.72, §18.9 Group D).

**A second, independent dimension on the cost-ledger stream — never additional members of
§9.4's closed `purpose` enum.** `purpose` answers *what kind of model call is this on the
request path*; `activity` answers *which piece of development, evaluation or calibration
work incurred this spend*. The two are orthogonal, every row carries both, and product
cost and development cost are therefore one `GROUP BY` apart rather than two systems.
**[DECIDED — founder, 2026-08-27]**

**Why a dimension rather than more purposes**, in §32.72's own order:

1. `purpose` is a native Postgres enum on `generations.purpose`, and a Group D activity
   creates no generation row. Extending it would be an `ALTER TYPE` adding values to a
   column those values can never appear in.
2. One `evaluation` member would not satisfy §18.9 anyway. "Summed independently" means
   telling the OCR bake-off apart from the load test.
3. The two questions are genuinely orthogonal: a Tier-2 judge call is `purpose = chat`-
   shaped work performed for `activity = retrieval_eval_tier2`.
4. `credit_ledger` is untouched. Group D spend has no student, no metered action and no
   bucket, so it never reaches Postgres — this dimension lives only on §25.2's per-call
   stream, and adding it needed **no database migration at all**.

**Declared closed and in full from the outset**, for the reason §9.4 declares `purpose`
once: a value added later leaves every earlier row unclassifiable. The nine development
activities are §18.9 Group D's register exactly, plus `product` — the value every
request-path call carries and the only one a student's turn can.

**That last property is enforced structurally, not by convention.** `CostEvent` refuses
to exist with a `user_id` and a non-`product` activity, and the development-spend
recorder refuses to be built for `product`. Neither path can produce the other's rows by
accident, which is what makes §18.9's register a measurement rather than a filing habit.

**A public kernel event API, published on purpose** (`pyproject.toml`'s `accounts-surface`).
Whoever records spend that is not a student's names it with a member, through `CostEvent` or
`CreditService`'s platform and vendor recorders, and `tools.ledger` reads it back. Today
those callers are the development tooling under `tools/`, outside the packages
`lint-imports` analyses, so no package in `eulen` outside `accounts` imports this module.
The entry stays on the surface for them, and for the first block that records development
spend.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final


class Activity(StrEnum):
    """§32.72's closed dimension. Ten members: Group D's nine, plus `product`.

    The values are wire values on the Tinybird stream, so renaming one silently
    reclassifies every historical row that carried it. They are stable API surface in the
    same sense §26.3's error codes are, and for the same reason.
    """

    PRODUCT = "product"
    """Every request-path call. The default, and the only value a student's turn can
    carry (§32.72)."""

    RETRIEVAL_EVAL_TIER2 = "retrieval_eval_tier2"
    """§10.13's LLM-judge tier, nightly and per release candidate. The one recurring
    member of Group D, and the one that runs *inside* the application."""

    OCR_BAKEOFF = "ocr_bakeoff"
    """§10.3.4's Arabic parsing acceptance gate (§33.1 item 1)."""

    LOAD_TEST = "load_test"
    """§33.1 item 3's 256K latency and throughput run."""

    PREFIX_CACHE_MEASUREMENT = "prefix_cache_measurement"
    """§33.1 item 4's cached-input pricing and Council-layout comparison."""

    PAPER_RETRIEVAL_COMPARISON = "paper_retrieval_comparison"
    """§33.1 item 6, the paper rung's disposition.

    The item read "Firecrawl `read_paper` against Elicit" until 2026-09-18, when the founder
    removed Elicit as a dependency and as a candidate and named Exa in its place. The
    activity's *name* is unchanged on purpose: §32.72's enum is closed precisely so that
    spend recorded before a member existed cannot be reclassified afterwards, and renaming a
    member would orphan every row already filed under it. What the item compares changed;
    which activity paid for it did not.
    """

    WEB_SEARCH_EVALUATION = "web_search_evaluation"
    """§33.1 item 7's bilingual provider comparison."""

    DSPY_COMPILATION = "dspy_compilation"
    """§9.7's offline prompt compilation."""

    REASONING_EFFORT_EVALUATION = "reasoning_effort_evaluation"
    """`eval/thinking/`'s reasoning-effort sweep: the judge panel's own model calls.

    Added 2026-09-25 by founder decision, after `tools/thinking_judge.py` was found spending
    on two judge models with nowhere in the register to file it. The generations the judges
    score are real turns on the metered path and stay `product`, for the reason
    `tools/thinking_effort.py` gives; only the judging is development spend.
    """

    PIXEL_RETRIEVAL_EXPERIMENT = "pixel_retrieval_experiment"
    """§33.1 item 5 — the pixel-retrieval experiment (discovery 2026-09-16, confirmatory
    2026-09-17; `eval/pixel/`).

    Declared from the outset because an up-front closed enum is what lets spend that happens
    before its member exists be classified afterwards; both runs are filed under it.
    """


DEVELOPMENT_ACTIVITIES: Final[frozenset[Activity]] = frozenset(
    activity for activity in Activity if activity is not Activity.PRODUCT
)
"""§18.9 Group D, as a set.

Derived from the enum rather than listed a second time: a hand-kept copy is exactly what
lets a ninth member be added without becoming summable, which is the failure §18.9's
"tagged so it can be summed independently" exists to prevent.
"""


class ActivityMisattributedError(ValueError):
    """A cost row was built with an `activity` its recording path may not carry.

    Two directions, one error, because they are the same mistake seen from either side:
    student-attributed spend claiming to be development work, and development spend
    claiming to be product cost. Either one silently corrupts §18.9's register, and
    neither is recoverable afterwards — the row is already written.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)


__all__ = ["DEVELOPMENT_ACTIVITIES", "Activity", "ActivityMisattributedError"]
