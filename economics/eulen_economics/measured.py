"""The measured shape of a turn, read from the calibration evidence by path.

`eval/economics/calls.jsonl` holds every model call of the 2026-09-22 calibration (324 turns
through the production path, both languages, `eval/economics/REPORT.md` Sec 4) with its
uncached, cached and output tokens and its purpose; `turns.jsonl` names each turn's dial.
Reading the tokens rather than a hand-copied dollar figure lets them be priced at whatever
rate is in force, cached tokens at the cached rate.

**Dial to wire.** The calibration ran the three dials of the ladder then in force, each one
step above the wire state of its name (`LADDER`, founder decision 2026-08-25): Low sent
`medium`, Medium sent `high`, High sent `max`. The measured shapes are keyed here by the
effort that went on the wire -- the same value the product sends today as the reasoning level.

**On a previous checkpoint.** The turns ran on DeepSeek-V4-Flash-0731 through the previous
provider; `deepseek-flash` now serves a later checkpoint of the same family. The served model
itself was measured on 2026-11-10 -- 432 turns at all four levels, `eval/economics/holds_deepseek/`
(architecture §32.109) -- and the product's holds come from that record. This model has not been
moved onto it, so the token shapes here are still the earlier checkpoint's rather than a
measurement of the served model.

**Auxiliary work.** The router, memory-lifecycle and title calls ran at the internal effort
`low`, which is what `inference_internal_reasoning_level` still sends. Each is charged to the
turn that caused it (`eulen/accounts/events/tinybird.py`), so it is part of what a message
costs a window. Titles run on a thread's first turn only; the calibration's threads were
three turns long, so their share is a third -- an over-statement for longer threads, the
conservative direction.
"""

from __future__ import annotations

import json
from collections import defaultdict
from functools import cache
from pathlib import Path

from .config import ReasoningTierTokens

EVIDENCE = Path(__file__).resolve().parents[2] / "eval" / "economics"

WIRE_EFFORT_OF_DIAL: dict[str, str] = {"low": "medium", "medium": "high", "high": "max"}
"""The 2026-08-25 ladder the calibration ran under: dial -> the effort sent on the wire."""

AUXILIARY_PURPOSES: frozenset[str] = frozenset({"router", "memory_lifecycle", "title"})


def _rows(name: str) -> list[dict[str, object]]:
    with (EVIDENCE / name).open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _mean(totals: list[tuple[int, int, int]]) -> ReasoningTierTokens:
    if not totals:
        raise ValueError("No measured turn supports this shape.")
    n = len(totals)
    return ReasoningTierTokens(
        input_tokens=round(sum(t[0] for t in totals) / n),
        cached_input_tokens=round(sum(t[1] for t in totals) / n),
        output_tokens=round(sum(t[2] for t in totals) / n),
    )


@cache
def measured_shapes() -> tuple[dict[str, ReasoningTierTokens], ReasoningTierTokens]:
    """The mean chat call per wire effort, and the mean auxiliary work per turn.

    Tokens are reported uncached (`input_tokens`), cached and output, per turn. A call
    whose turn the calibration did not record is not attributable to a dial and is left
    out, as the report's own figures leave it out.
    """
    dial_of = {str(row["reservation_id"]): str(row["dial"]) for row in _rows("turns.jsonl")}
    chat: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
    auxiliary: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    for row in _rows("calls.jsonl"):
        turn = str(row["reservation_id"])
        if turn not in dial_of:
            continue
        cached = int(str(row["cached_input_tokens"]))
        tokens = (int(str(row["input_tokens"])) - cached, cached, int(str(row["output_tokens"])))
        purpose = str(row["purpose"])
        if purpose == "chat":
            target = chat[WIRE_EFFORT_OF_DIAL[dial_of[turn]]][turn]
        elif purpose in AUXILIARY_PURPOSES:
            target = auxiliary[turn]
        else:
            raise ValueError(f"calls.jsonl names a purpose this model does not price: {purpose}")
        for index, value in enumerate(tokens):
            target[index] += value
    shapes = {
        effort: _mean([(t[0], t[1], t[2]) for t in turns.values()])
        for effort, turns in chat.items()
    }
    every_turn = [tuple(auxiliary.get(turn, [0, 0, 0])) for turn in dial_of]
    return shapes, _mean([(t[0], t[1], t[2]) for t in every_turn])
