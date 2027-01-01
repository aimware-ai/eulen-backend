"""The experiences the Kit offers, each under Eulen's own model name.

A protocol's "model" is where a caller says what they want. What Eulen has to offer is not one
model at several sizes but several ways of working, so each name here is a whole workflow: the
answer a student gets in Chat, a Deep Research report, a Council deliberation, a Writer draft, a
set of cards. A key is offered exactly what its owner's plan may use at that moment
(`accounts.entitlements`), and never a thing it would then be refused.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Final

from fastapi import status

from eulen.accounts.entitlements import TierEntitlements, permits
from eulen.accounts.errors import ErrorCode
from eulen.accounts.metering import Action
from eulen.kit.envelopes import MESSAGES, RefusedError
from eulen.kit.models import Experience

OPENED: Final = datetime(2027, 1, 2, tzinfo=UTC)
"""When the experiences were first offered under these names, which both protocols' model lists
carry."""

OWNER: Final = "eulen"


NAMES: Final[dict[Experience, str]] = {
    Experience.EULEN: "Eulen",
    Experience.DEEP_RESEARCH: "Eulen Deep Research",
    Experience.COUNCIL: "Eulen Council",
    Experience.WRITER: "Eulen Writer",
    Experience.FLASHCARDS: "Eulen Flashcards",
    Experience.QUIZ: "Eulen Quiz",
}

LONG: Final = frozenset({Experience.DEEP_RESEARCH, Experience.COUNCIL})
"""Experiences that take minutes, so a caller must follow or fetch them rather than wait on one
silent connection."""

CARDS: Final = frozenset({Experience.FLASHCARDS, Experience.QUIZ})

BACKGROUND: Final = frozenset({Experience.EULEN, *LONG})
"""Experiences whose work has a row of its own, so it goes on with nobody connected and is read
back by id."""


def included(entitlements: TierEntitlements) -> tuple[Experience, ...]:
    """What a plan may use now, in the order the lists give it."""
    allowed = {
        Experience.EULEN: True,
        Experience.DEEP_RESEARCH: permits(entitlements, Action.DEEP_RESEARCH),
        Experience.COUNCIL: entitlements.council,
        Experience.WRITER: True,
        Experience.FLASHCARDS: entitlements.card_sets,
        Experience.QUIZ: entitlements.card_sets,
    }
    return tuple(experience for experience in Experience if allowed[experience])


def named(model: str) -> Experience:
    """The experience a request names, or a refusal that lists them."""
    try:
        return Experience(model)
    except ValueError:
        raise RefusedError(
            f"There is no model called `{model}`. Use one of: {', '.join(Experience)}.",
            param="model",
            code="model_not_found",
            status_code=status.HTTP_404_NOT_FOUND,
        ) from None


def require(experience: Experience, entitlements: TierEntitlements) -> None:
    """Refuse an experience the plan does not include, before any work begins."""
    if experience not in included(entitlements):
        raise RefusedError(
            MESSAGES[ErrorCode.NOT_ENTITLED.value],
            param="model",
            code=ErrorCode.NOT_ENTITLED.value,
            status_code=status.HTTP_403_FORBIDDEN,
        )


def openai_model(experience: Experience) -> dict[str, object]:
    return {
        "id": experience.value,
        "object": "model",
        "created": int(OPENED.timestamp()),
        "owned_by": OWNER,
    }


def anthropic_model(experience: Experience) -> dict[str, object]:
    return {
        "type": "model",
        "id": experience.value,
        "display_name": NAMES[experience],
        "created_at": OPENED.isoformat().replace("+00:00", "Z"),
        "lifecycle": "active",
    }


__all__ = [
    "BACKGROUND",
    "CARDS",
    "LONG",
    "NAMES",
    "OPENED",
    "anthropic_model",
    "included",
    "named",
    "openai_model",
    "require",
]
