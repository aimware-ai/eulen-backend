"""Whether a message about the university is read as one, and what it is then told (§8.3.2).

```
uv run --frozen python -m tools.campus_eval [--probes eval/campus/heldout-v1.jsonl]
```

Free, offline and deterministic: no provider, no database. It runs the shipping functions
(`campus.asked`, `campus.told`) over the bundled catalogue. `eval/campus/README.md` says how each
probe set was made and what the numbers do not show.
"""

from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Mapping, Sequence
from datetime import date
from functools import cache
from pathlib import Path
from statistics import median
from typing import Any, Final

from eulen.accounts import catalogue
from eulen.accounts.handbook import Topic
from eulen.inference import campus
from eulen.inference.tokens import count_text
from tools.paths import REPOSITORY_ROOT

logger = logging.getLogger(__name__)

PROBES: Final = REPOSITORY_ROOT / "eval/campus/probes-v1.jsonl"
CONVERSATION: Final = REPOSITORY_ROOT / "eval/router/conversational-v1.jsonl"
COURSEWORK: Final = REPOSITORY_ROOT / "eval/gold/v2/pairs.jsonl"
ON: Final = date(2026, 12, 22)
"""The day the bundled dates were read, which the measurement stands on."""


@cache
def _universities() -> tuple[catalogue.CatalogueUniversity, ...]:
    return catalogue.load(catalogue.BUNDLED).universities


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _ask(
    probe: Mapping[str, Any], universities: Sequence[catalogue.CatalogueUniversity]
) -> campus.Asked | None:
    message, previous = probe["text"], probe.get("previous")
    if not campus.may_ask(message, previous):
        return None
    known = {one.name_en: (one.name_en, one.name_ar, *one.aliases) for one in universities}
    named = campus.named_in(message, previous, known)
    return campus.asked(message, previous, named=bool(named))


def measure(probes: Path) -> dict[str, Any]:
    """What the shipping rules do with `probes`, and with real messages that are not about one."""
    universities = _universities()
    rows = _lines(probes)
    about = [(row, _ask(row, universities)) for row in rows if row["about"]]
    other = [(row, _ask(row, universities)) for row in rows if not row["about"]]
    elsewhere = [{"text": row["text"]} for row in _lines(CONVERSATION)] + [
        {"text": row["query"]} for row in _lines(COURSEWORK)
    ]
    fired = [row["text"] for row in elsewhere if _ask(row, universities) is not None]

    sizes: list[int] = []
    answerable = on_subject = 0
    for row, ask in about:
        wanted = {Topic(name) for name in _topics(row) if name != "dates"}
        for one in universities:
            if ask is None or one.handbook is None:
                continue
            told = campus.told(one.handbook, one.name_en, ask, ON)
            if told is not None:
                sizes.append(count_text(told))
            if wanted & {fact.topic for fact in one.handbook.facts}:
                answerable += 1
                on_subject += bool(
                    wanted & {fact.topic for fact in campus.chosen(one.handbook, ask)}
                )
    sizes.sort()
    return {
        "probes": len(rows),
        "about_the_university": len(about),
        "read_as_one": sum(ask is not None for _, ask in about),
        "missed": [row["text"] for row, ask in about if ask is None],
        "not_about_it": len(other),
        "wrongly_read_as_one": [row["text"] for row, ask in other if ask is not None],
        "real_other_messages": len(elsewhere),
        "real_wrongly_read": fired,
        "answerable_pairs": answerable,
        "told_a_fact_of_the_subject": on_subject,
        "tokens": {
            "median": median(sizes) if sizes else 0,
            "p95": sizes[int(len(sizes) * 0.95)] if sizes else 0,
            "largest": sizes[-1] if sizes else 0,
        },
    }


def _topics(row: Mapping[str, Any]) -> list[str]:
    return list(row.get("topics") or ([row["topic"]] if "topic" in row else []))


def main(argv: Sequence[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--probes", type=Path, default=PROBES)
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args(argv)
    text = json.dumps(measure(arguments.probes), ensure_ascii=False, indent=2) + "\n"
    if arguments.output is not None:
        arguments.output.write_text(text, encoding="utf-8", newline="\n")
    logger.info("%s", text)


if __name__ == "__main__":
    main()
