"""Builders for the v2 campaign's evidence shapes, shared by the tools' tests (C4).

Small, explicit constructors so a test states the one fact it is about — this provider returned
these works, this one was refused — and leaves the rest at a sensible default. Nothing here stands
in for a measurement: it builds the *inputs* a tool reads, the way `recorded.py` builds the vendors'
responses.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

import pytest

from tools import free_stack_data as data
from tools.free_stack_trace import Outcome


def signals(
    doi: str | None = None,
    *,
    citations: int | None = None,
    year: int | None = None,
    in_doaj: bool | None = None,
    retracted: bool = False,
) -> data.Signals:
    return data.Signals(
        doi=doi, in_doaj=in_doaj, retracted=retracted, citation_count=citations, year=year
    )


def work(
    key: str,
    rank: int,
    *,
    canonical: str | None = None,
    chars: int = 800,
    verified: bool = True,
    sig: data.Signals | None = None,
) -> data.WorkRef:
    return data.WorkRef(
        key=key,
        canonical_id=canonical or key,
        rank=rank,
        chars=chars,
        verified=verified,
        signals=sig,
    )


def cell(
    provider: str,
    keys: Sequence[str | data.WorkRef] = (),
    *,
    outcome: Outcome | None = None,
    extra: bool = False,
    call_ms: int | None = 120,
    wait_ms: int = 0,
) -> data.Cell:
    """A provider's cell. Keys become works in order; the outcome defaults to what they imply."""
    works = tuple(
        item if isinstance(item, data.WorkRef) else work(item, rank)
        for rank, item in enumerate(keys)
    )
    return data.Cell(
        provider=provider,
        outcome=outcome or (Outcome.ANSWERED if works else Outcome.EMPTY),
        works=works,
        extra=extra,
        call_ms=call_ms,
        wait_ms=wait_ms,
    )


def record(
    query_id: str,
    *,
    language: str = "en",
    after: Mapping[str, data.Cell] | None = None,
    before: Mapping[str, data.Cell] | None = None,
    asked_language: str | None = None,
    english: Mapping[str, data.Cell] | None = None,
    added_en: Mapping[str, data.Cell] | None = None,
    added_ar: Mapping[str, data.Cell] | None = None,
) -> data.QueryRecord:
    arms: dict[str, Mapping[str, data.Cell]] = {}
    if after is not None:
        arms["after"] = after
    if before is not None:
        arms["before"] = before
    if english is not None:
        arms["english"] = english
    if added_en is not None:
        arms["added-en"] = added_en
    if added_ar is not None:
        arms["added-ar"] = added_ar
    return data.QueryRecord(
        query_id=query_id,
        language=language,
        asked_language=asked_language or language,
        arms=arms,
    )


def event(
    query_id: str,
    provider: str,
    *,
    arm: str = "after",
    outcome: str = "answered",
    keys: Iterable[str] = (),
    language: str = "en",
    extra: bool = False,
    run: str = "run-1",
    call_ms: int = 100,
) -> dict[str, Any]:
    """One `call` line as `discover` writes it."""
    return {
        "kind": "call",
        "schema": data.SCHEMA,
        "run": run,
        "split": "heldout",
        "arm": arm,
        "query_id": query_id,
        "language": language,
        "asked_language": language,
        "provider": provider,
        "extra": extra,
        "outcome": outcome,
        "wait_ms": 0,
        "call_ms": call_ms,
        "started_at": "2026-09-30T10:00:00+00:00",
        "note": None,
        "policy": None,
        "attempts": [],
        "works": [work(key, rank).as_dict() for rank, key in enumerate(keys)],
    }


def move_the_clock(monkeypatch: pytest.MonkeyPatch, year: int) -> None:
    """Every tool that reads the clock reads it in `year`."""

    class Moved(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
            return datetime(year, 7, 1, 12, 0, tzinfo=tz)

    for name, module in list(sys.modules.items()):
        if name.startswith("tools.") and getattr(module, "datetime", None) is datetime:
            monkeypatch.setattr(module, "datetime", Moved)


def write_lines(path: Path, events: Iterable[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for item in events:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")


def grade_lines(query_id: str, marks: Mapping[str, int]) -> list[dict[str, Any]]:
    return [{"query_id": query_id, "key": key, "grade": mark} for key, mark in marks.items()]
