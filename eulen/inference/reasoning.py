"""Which purposes run at the internal level, and the level each call is sent at (§9.5, §32.34).

**The set itself lives beneath both layers.** `ReasoningLevels` moved to
`eulen.accounts.reasoning` (B10): metering prices a hold from the level a turn will be sent at
and sits below this package, so the vocabulary lives where both layers import it downward.
It is re-exported here because inference call sites read it from this module.

**What remains here is the decision, not the set.** `effort_for` takes a `purpose` as well as
a level, because the purpose decides whether a student's level is consulted at all:
`UNREASONED_PURPOSES` run at the internal level, and a reasoned purpose without a level is a
lost call site rather than a default.

**Nothing in this module touches tool availability, and that is structural** (§9.5,
§32.33). It exports a mapping from a level to a level. `tools.py`'s selection function does
not import it, does not receive it, and cannot express the coupling — which is the
enforcement §4.2.4 asked for, since a convention would not survive a future engineer wiring
"the highest level" to "web search enabled" in a hurry.
"""

from __future__ import annotations

from typing import Final

from eulen.accounts.ledger import Purpose
from eulen.accounts.reasoning import (
    NONE,
    ReasoningLevels,
    UnsupportedReasoningLevelError,
    reasoning_levels,
)

UNREASONED_PURPOSES: Final[frozenset[Purpose]] = frozenset(
    {Purpose.ROUTER, Purpose.MEMORY_LIFECYCLE, Purpose.TITLE}
)
"""The purposes that run at the internal level (§9.5, §32.34).

Exactly the three the architecture names — "router, memory lifecycle, title generation"
— and no others. Compaction and skill suggestion are auxiliary too and are deliberately
absent: they are summarisation and judgement rather than classification, the architecture
does not name them, and quietly adding them here would be this module deciding a cost
question §9.5 did not delegate to it.
"""


class MissingReasoningLevelError(ValueError):
    """A reasoned purpose was sent without a level.

    A programming error rather than a runtime condition. Every purpose outside
    `UNREASONED_PURPOSES` descends from work a level was chosen for — by the student, or by
    Eulen for background work — so an absent level means a call site lost it, and defaulting
    to the internal level there would silently serve a student the cheapest possible answer.
    """

    def __init__(self, purpose: Purpose) -> None:
        self.purpose = purpose
        super().__init__(
            f"Purpose {purpose.value!r} is generated at a chosen reasoning level, so a level "
            "is required. Only the internal purposes run without one."
        )


def effort_for(purpose: Purpose, level: str | None, levels: ReasoningLevels) -> str:
    """The level one call is sent at (§9.5).

    `purpose` is asked first and the level second, because the two answer different
    questions: an internal classifier runs at the internal level whatever the student chose,
    and every other call runs at the level it was given — which must be one the served model
    accepts.
    """
    if purpose in UNREASONED_PURPOSES:
        return levels.internal
    if level is None:
        raise MissingReasoningLevelError(purpose)
    return levels.require(level)


__all__ = [
    "NONE",
    "UNREASONED_PURPOSES",
    "MissingReasoningLevelError",
    "ReasoningLevels",
    "UnsupportedReasoningLevelError",
    "effort_for",
    "reasoning_levels",
]
