"""The one truncation rule for naming a task, wherever a task is named (§14.2, §17.1).

A `scheduled_tasks` row carries an instruction rather than a title (§14.2), so every surface
that names a task — the Dashboard's deadline and monitoring cards, an exported report, the
weekly recap's findings, a monitoring notification — names it with the student's own words for
what they asked Eulen to watch, collapsed and bounded. One rule, so a task does not read
differently on a card than it does in the recap that mentions it.

**Why it is on the platform tier** (`EULEN_MODULAR_MONOLITH.md` §3.4, B4). `agent` names a task
in its card sets and its notifications, `workspace` in an exported report, and `retention` on
the Dashboard and in the recap — three blocks, one rule, and no block owns it. Held in
`retention` it made the other two reach upward into a block whose business this is not. The
bound is also what keeps a monitoring result a bounded part of the model-visible payload
`retention.recap` declares.

Nothing here reads configuration or a block's rows, so the tier's admission rule holds: two or
more blocks need it and it needs nothing from one.
"""

from __future__ import annotations

from typing import Final

MAX_LABEL_CHARACTERS: Final = 120
"""How much of a task's instruction names it on a card, an export or a recap."""


def label(instruction: str) -> str:
    """One task's instruction, collapsed and bounded."""
    text = " ".join(instruction.split())
    return text if len(text) <= MAX_LABEL_CHARACTERS else text[: MAX_LABEL_CHARACTERS - 1] + "…"


__all__ = ["MAX_LABEL_CHARACTERS", "label"]
