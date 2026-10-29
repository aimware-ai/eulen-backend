"""Which purposes run without a dial, and the effort each call is sent at (§9.5, §32.34).

**The ladder itself lives beneath both layers.** `ReasoningEffort`, `ReasoningRung`,
`LADDER`, `WIRE_EFFORT` and `INTERNAL_EFFORT` moved to `eulen.accounts.reasoning` (B10):
metering prices a hold from each dial's wire effort and sits below this package, so the
vocabulary lives with the stored preference it is derived from and both layers import it
downward. They are re-exported here, unchanged, because every existing call site and test
reads them from this module.

**What remains here is the decision, not the table.** `effort_for` takes a `purpose` as
well as a temperature, because the purpose decides whether the dial is consulted at all:
`UNREASONED_PURPOSES` run on the internal rung, and a reasoned purpose without a
temperature is a lost call site rather than a default.

**Nothing in this module touches tool availability, and that is structural** (§9.5,
§32.33). It exports a mapping from an intensity to an intensity. `tools.py`'s selection
function does not import it, does not receive it, and cannot express the coupling —
which is the enforcement §4.2.4 asked for, since a convention would not survive a future
engineer wiring "High reasoning" to "web search enabled" in a hurry.
"""

from __future__ import annotations

from typing import Final

from eulen.accounts.ledger import Purpose
from eulen.accounts.models import ReasoningTemperature
from eulen.accounts.reasoning import (
    INTERNAL_EFFORT,
    LADDER,
    WIRE_EFFORT,
    ReasoningEffort,
    ReasoningRung,
)

UNREASONED_PURPOSES: Final[frozenset[Purpose]] = frozenset(
    {Purpose.ROUTER, Purpose.MEMORY_LIFECYCLE, Purpose.TITLE}
)
"""The purposes that run on the internal rung (§9.5, §32.34).

Exactly the three the architecture names — "router, memory lifecycle, title generation"
— and no others. Compaction and skill suggestion are auxiliary too and are deliberately
absent: they are summarisation and judgement rather than classification, the architecture
does not name them, and quietly adding them here would be this module deciding a cost
question §9.5 did not delegate to it.
"""


class MissingReasoningTemperatureError(ValueError):
    """A reasoned purpose was sent without a dial position.

    A programming error rather than a runtime condition. Every purpose outside
    `UNREASONED_PURPOSES` descends from a turn the student set an intensity for, so an
    absent temperature means a call site lost it — and defaulting to the internal rung
    there would silently serve a Medium student the cheapest possible answer.
    """

    def __init__(self, purpose: Purpose) -> None:
        self.purpose = purpose
        super().__init__(
            f"Purpose {purpose.value!r} is generated at the student's reasoning setting, "
            "so a temperature is required. Only the internal purposes run without one."
        )


def effort_for(purpose: Purpose, temperature: ReasoningTemperature | None) -> ReasoningEffort:
    """The wire effort for one call (§9.5).

    `purpose` is asked first and the dial second, because the two answer different
    questions: an internal classifier runs on the internal rung whatever the student
    chose, and every other call runs at what they chose. A caller that has no temperature
    to give is either making an internal call — in which case it need not have one — or
    has lost it.
    """
    if purpose in UNREASONED_PURPOSES:
        return INTERNAL_EFFORT
    if temperature is None:
        raise MissingReasoningTemperatureError(purpose)
    return WIRE_EFFORT[temperature]


__all__ = [
    "INTERNAL_EFFORT",
    "LADDER",
    "UNREASONED_PURPOSES",
    "WIRE_EFFORT",
    "MissingReasoningTemperatureError",
    "ReasoningEffort",
    "ReasoningRung",
    "effort_for",
]
