"""The effort vocabulary beneath metering and inference (§9.5, §32.34).

**Three vocabularies, deliberately kept apart.** `ReasoningTemperature` (in this package,
because it is a stored user preference) is what a student picks — Low, Medium, High.
`ReasoningRung` here is Eulen's full ladder, which has a fourth rung beneath those three
for internal work. `ReasoningEffort` is what goes on the wire. `LADDER` is the only place
the last two meet, and `WIRE_EFFORT` derives the student-facing subset from it.

**Why the vocabulary lives here rather than in inference (B10).** A hold is priced before a
turn runs, so `eulen.accounts.pricing.holds` needs each dial's wire effort, while
`eulen.inference` needs the same table to decide what to send. Whoever owned it, one of the
two would import upward. It lives beside `ReasoningTemperature` because that is the stored
preference it is derived from, and both layers import it downward.

**Every rung sits one step above the wire state of the same name.** Off→`low`,
Low→`medium`, Medium→`high`, High→`max`. **[DECIDED — founder, 2026-08-25]** Two things
follow, and both are enforced by test rather than by this paragraph:

- **Eulen never sends `none`.** There is no reasoning level at which the model does not
  think — not under that name, not under "off", not under any equivalent. The route's
  floor is a state this product does not use.
- **The internal rung is not exposed to users.** It exists for the router, the
  memory-lifecycle judge and title generation, and it appears in no API response, no
  preference and no stored column. That is why `effort_for` takes a `purpose` as well as
  a temperature: the purpose decides whether the dial is consulted at all.

**Why the offset, rather than aligning the names.** The route's own floor is `none`, and
the rung above it is `low`. Aligning Eulen's Low with the route's `low` would put a
student's cheapest *paid* turn on the same setting as an internal classifier, and would
leave the ladder's bottom rung with nowhere to go but `none` — a state the product does
not want at all. Shifting the whole ladder up by one keeps four distinct behaviours, keeps
the internal rung strictly cheaper than anything a student selects, and keeps `none`
unused.

**What the route actually accepts, measured rather than assumed.** §9.3 recorded the
vocabulary as `off | low | high | max` on the evidence of DeepSeek's published
integration. The route Eulen calls rejects `off` outright with a `422` naming its accepted
set: `none | minimal | low | medium | high | xhigh | max`. The rejection arrives *before*
the balance check, so it is a fact about the contract rather than an artefact of an
unfunded account, and `tests/eulen/inference/test_live_provider.py` reproduces it against
the live endpoint. `minimal` and `xhigh` are unused rungs between the ones Eulen occupies.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final

from eulen.accounts.models import ReasoningTemperature


class ReasoningEffort(StrEnum):
    """The wire vocabulary Eulen sends — the literal strings the route validates against.

    **Member names are the provider's values, exactly.** There is no translation to
    reconcile: a reader comparing this file against the route's accepted set is comparing
    like with like. Eulen's own four rungs are named on `LADDER` below, which is where the
    two vocabularies meet.

    The route accepts three states that are deliberately absent here. `minimal` and
    `xhigh` are unused rungs between the ones Eulen occupies. **`none` is excluded by
    decision, not by omission** — see `LADDER`.
    """

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    MAX = "max"


class ReasoningRung(StrEnum):
    """Eulen's four rungs: one internal, three a student can pick (§9.5).

    `OFF` is the internal rung — the router, the memory-lifecycle judge and title
    generation — and it is **not exposed to users**: it appears in no API response, no
    preference, and no stored column. `ReasoningTemperature` in `accounts` is the
    user-facing subset, and it has three members precisely because this has four.

    Kept apart from `ReasoningEffort` because they answer different questions. This is
    *how hard Eulen asked the model to think*; that is *what went on the wire*. Collapsing
    them is what makes a mapping change look like a rename.
    """

    OFF = "off"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


LADDER: Final[dict[ReasoningRung, ReasoningEffort]] = {
    ReasoningRung.OFF: ReasoningEffort.LOW,
    ReasoningRung.LOW: ReasoningEffort.MEDIUM,
    ReasoningRung.MEDIUM: ReasoningEffort.HIGH,
    ReasoningRung.HIGH: ReasoningEffort.MAX,
}
"""Every rung sits **one step above** the wire state of the same name (§9.5, §32.34).

**[DECIDED — founder, 2026-08-25]** Off→`low`, Low→`medium`, Medium→`high`, High→`max`.

Two properties, and both are load-bearing rather than incidental:

1. **`none` is never sent, by anything.** Eulen has no reasoning level at which the model
   does not think — not as a user-facing option under any name, and not on the internal
   rung either. The route's floor is a state this product does not use.
2. **The offset is uniform.** Every rung is exactly one wire state above its namesake, so
   the ladder is a shift rather than four independent choices, and the internal rung is
   the one below the cheapest a student can select. `tests/eulen/inference/test_reasoning.py`
   asserts both against the enums rather than against this paragraph.

A table rather than index arithmetic, so a future rung is a line somebody writes and
reviews instead of an offset that silently moves everything.
"""

WIRE_EFFORT: Final[dict[ReasoningTemperature, ReasoningEffort]] = {
    ReasoningTemperature.LOW: LADDER[ReasoningRung.LOW],
    ReasoningTemperature.MEDIUM: LADDER[ReasoningRung.MEDIUM],
    ReasoningTemperature.HIGH: LADDER[ReasoningRung.HIGH],
}
"""The dial's three positions, resolved through `LADDER` rather than restated.

Derived deliberately: a second literal table would be a second place the mapping lives,
and the day the two disagree is the day a student's setting means something other than
what the ladder says. What this type adds is the *user-facing* domain — a dial position
rather than a rung — so a caller holding a stored preference never has to know the
internal rung exists.
"""

INTERNAL_EFFORT: Final[ReasoningEffort] = LADDER[ReasoningRung.OFF]
"""What the internal purposes run at (§9.5, §32.34).

The rung below the cheapest a student can select, which is what "reasoning is pure waste
on a classifier" buys once `none` is off the table: a router still costs something, and
it costs strictly less than any turn a student pays for.
"""


__all__ = [
    "INTERNAL_EFFORT",
    "LADDER",
    "WIRE_EFFORT",
    "ReasoningEffort",
    "ReasoningRung",
]
