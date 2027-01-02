"""What an answer is said to have used, in the unit both protocols report.

Only what the caller sent and what they received. Eulen reads far more than that to answer (what it
retrieved, its own rules, the drafts it discarded), and how much is its own business and no part of
what the caller controls. What a key has actually spent is on its usage page, in the share of the
allowance the app itself shows.

Files are not counted: what one holds is known only once it has been read.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from eulen.inference.tokens import count_text
from eulen.kit.events import Event, Passage, Thought


@dataclass(frozen=True, slots=True)
class Usage:
    sent: int
    answer: int = 0
    thought: int = 0
    """The reasoning and progress the caller was shown. Part of what they received."""

    @property
    def received(self) -> int:
        return self.answer + self.thought

    @property
    def total(self) -> int:
        return self.sent + self.received


class Meter:
    """What has been shown to the caller so far.

    The pieces are kept and counted once at the end, as one text: counted one by one, each piece
    would round up and a long answer would seem longer than it is."""

    def __init__(self, sent: int, *, thought: bool = True, told: Usage | None = None) -> None:
        """`thought` is whether the caller is shown the reasoning. `told` is what an earlier caller
        was already told of this same answer, which is then what this one is told too."""
        self._sent = sent
        self._counts_thought = thought
        self._told = told
        self._answer: list[str] = []
        self._thought: list[str] = []

    def take(self, event: Event) -> None:
        if isinstance(event, Passage):
            self._answer.append(event.text)
        elif isinstance(event, Thought) and self._counts_thought:
            self._thought.append(event.text)

    @property
    def sent(self) -> int:
        return self._sent

    @property
    def usage(self) -> Usage:
        if self._told is not None:
            return self._told
        return Usage(
            sent=self._sent,
            answer=count_text("".join(self._answer)),
            thought=count_text("".join(self._thought)),
        )


def sent(texts: Iterable[str]) -> int:
    return sum(count_text(text) for text in texts)


def within(text: str, limit: int) -> str:
    """The longest beginning of `text` that is at most `limit` tokens."""
    if count_text(text) <= limit:
        return text
    fits, over = 0, len(text)
    while over - fits > 1:
        middle = (fits + over) // 2
        if count_text(text[:middle]) <= limit:
            fits = middle
        else:
            over = middle
    return text[:fits]


__all__ = ["Meter", "Usage", "sent", "within"]
