"""Reasoning levels: exactly what the served model supports (§9.5, §32.34).

**The provider decides the set, not a fixed Eulen ladder.** [DECIDED — founder, 2026-11-07]
A level is the literal value sent as `reasoning_effort`, and the levels a deployment offers
are the ones its served model accepts, declared once in configuration
(`config.base.inference_reasoning_levels`) and compared with the provider's own catalogue at
readiness (`inference.client.InferenceClient.probe`). Nothing in the product names a level
the configuration does not list, so a model that accepts different levels is a configuration
change rather than a code change, and no level is ever sent that the model silently treats as
another one.

**Why the vocabulary lives here rather than in inference (B10).** A hold is priced before a
turn runs, so `eulen.accounts.pricing.holds` needs the level a turn will be sent at, while
`eulen.inference` needs the same set to decide what to send. Whoever owned it, one of the two
would import upward, so it lives beneath both.

**One set, two kinds of caller.** A student chooses a level for their own turns, within what
their tier permits (`entitlements.permitted_levels`). Eulen's own calls — the router, the
memory judge, titling — and the background work a student caused but did not set a level for
run at the configured internal level. That is why `inference.reasoning.effort_for` takes a
purpose as well as a level.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from config.base import AppSettings

NONE: Final = "none"
"""The level that switches thinking off. Providers list it apart from their thinking efforts
(DeepSeek's `effort.supported_levels` omits it), so readiness exempts it from the comparison
with the provider's catalogue."""


class UnsupportedReasoningLevelError(ValueError):
    """A level the served model does not accept was asked for.

    Raised at the API boundary as the request's own validation failure, never mapped onto
    a neighbouring level: a level that silently became another would be a setting that means
    something other than what the student chose.
    """

    def __init__(self, level: str, levels: Sequence[str]) -> None:
        self.level = level
        self.levels = tuple(levels)
        super().__init__(f"Reasoning level {level!r} is not one of {list(levels)}.")


@dataclass(frozen=True, slots=True)
class ReasoningLevels:
    """The served model's levels, least to most intensive, with the two the product names."""

    levels: tuple[str, ...]
    default: str
    """Where a student starts, and what a stored level the model no longer accepts reads as."""

    internal: str
    """What Eulen's own calls run at."""

    def __post_init__(self) -> None:
        if not self.levels or len(set(self.levels)) != len(self.levels):
            raise ValueError(f"Reasoning levels must be distinct and non-empty: {self.levels}")
        for level in (self.default, self.internal):
            if level not in self.levels:
                raise UnsupportedReasoningLevelError(level, self.levels)

    def require(self, level: str) -> str:
        """`level`, if the served model accepts it; `UnsupportedReasoningLevelError` if not."""
        if level not in self.levels:
            raise UnsupportedReasoningLevelError(level, self.levels)
        return level

    def resolve(self, stored: str | None) -> str:
        """The level a stored preference means today.

        `None` is a student who never chose, and reads as the default. A stored level the
        served model no longer accepts — the model changed underneath it — also reads as the
        default, and the stored value is left alone so that a model that accepts it again
        restores the student's own choice.
        """
        if stored is None or stored not in self.levels:
            return self.default
        return stored

    @property
    def thinking(self) -> tuple[str, ...]:
        """The levels at which the model thinks — every level but `none`."""
        return tuple(level for level in self.levels if level != NONE)


def reasoning_levels(settings: AppSettings) -> ReasoningLevels:
    """The deployment's levels, from the settings surface."""
    return ReasoningLevels(
        levels=tuple(settings.inference_reasoning_levels),
        default=settings.inference_default_reasoning_level,
        internal=settings.inference_internal_reasoning_level,
    )


__all__ = [
    "NONE",
    "ReasoningLevels",
    "UnsupportedReasoningLevelError",
    "reasoning_levels",
]
