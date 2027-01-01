"""What an answer is made of, before it has a protocol.

A runner (`runners.py`) turns one of Eulen's own workflows into these, and each protocol's module
(`chat_completions.py`, `responses.py`, `messages.py`) turns these into its own events. Neither side
knows the other, which is what lets six experiences and three protocols meet without eighteen
translations.

An answer is any number of `Thought`, `Passage` and `Quiet`, then exactly one ending: `Finished` or
`Failed`. Nothing follows an ending.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from eulen.kit.envelopes import Fault


@dataclass(frozen=True, slots=True)
class Source:
    """One verified citation: what an answer quoted, and where a reader finds it."""

    id: str
    title: str
    quote: str
    url: str | None = None
    """The page or paper itself, where it has a public address."""

    file_id: str | None = None
    """The caller's own file, where that is what was quoted."""

    file: int | None = None
    """That file's place among the files of the request (`asks.Ask.all_files`)."""

    page: int | None = None


@dataclass(frozen=True, slots=True)
class Thought:
    """Reasoning, or a step of a longer workflow's progress, as it happens."""

    text: str


@dataclass(frozen=True, slots=True)
class Passage:
    """A piece of the answer. `sources` are what its closing citation marker names, and `marker` is
    how many characters at its end that marker takes."""

    text: str
    sources: tuple[Source, ...] = ()
    marker: int = 0


@dataclass(frozen=True, slots=True)
class Quiet:
    """Nothing yet, and the work goes on: what keeps a connection open through a proxy."""


class Ending(StrEnum):
    COMPLETE = "complete"
    CUT_SHORT = "cut_short"
    """The answer is real and stops early: it reached a length bound."""

    STOPPED = "stopped"
    """Someone stopped it. What was written stands."""


@dataclass(frozen=True, slots=True)
class Finished:
    ending: Ending = Ending.COMPLETE


@dataclass(frozen=True, slots=True)
class Failed:
    fault: Fault


Event = Thought | Passage | Quiet | Finished | Failed


@dataclass(slots=True)
class Answer:
    """A whole answer, gathered from its events for a caller that did not stream it."""

    thoughts: list[str] = field(default_factory=list)
    passages: list[Passage] = field(default_factory=list)
    ending: Ending | None = None
    fault: Fault | None = None

    def take(self, event: Event) -> None:
        match event:
            case Thought(text):
                self.thoughts.append(text)
            case Passage():
                self.passages.append(event)
            case Finished(ending):
                self.ending = ending
            case Failed(fault):
                self.fault = fault
            case Quiet():
                pass

    @property
    def thought(self) -> str:
        return "".join(self.thoughts)

    @property
    def text(self) -> str:
        return "".join(passage.text for passage in self.passages)


__all__ = [
    "Answer",
    "Ending",
    "Event",
    "Failed",
    "Finished",
    "Passage",
    "Quiet",
    "Source",
    "Thought",
]
