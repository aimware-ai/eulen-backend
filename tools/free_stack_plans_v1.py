"""The retrieval plans as they stood through the held-out round: frozen, and not production's.

`eulen/knowledge/external/plans.py` is production's and changed when C4 closed: one
language-agnostic plan replaced the English and Arabic ones. The evidence the campaigns recorded —
the tuning round's arms, the held-out round's `after` arm, the reports built from them — was made by
the plans below, and a tool that regenerates one of those reports must ask the plans it was made
under, not whatever production asks today. Reading production's tables from a campaign tool would
have rewritten the meaning of every committed arm the day production changed, which is what an
evidence record is not allowed to do.

This module is the pre-C4 `plans.py`'s `ENGLISH`, `ARABIC`, `PARKED`, `plans_for` and `select`,
unchanged in behaviour, with the per-entry `requires_translation` flag (which production no longer
has) carried as the set of providers it applied to.

**It is the past, not a fallback.** Nothing in `eulen/` imports it, and nothing new should: a
measurement of the plan production runs now goes through `tools.free_stack_lattice`.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Final

from eulen.knowledge.external.plans import ProviderPlan

ENGLISH: Final[tuple[ProviderPlan, ...]] = (
    ProviderPlan("openalex", "en", 1.0, ("strict", "broad"), max_calls=2),
    ProviderPlan("doaj", "en", 1.0, ("strict", "broad"), max_calls=2),
    ProviderPlan("crossref", "en", 1.0, ("strict",)),
    ProviderPlan("arxiv", "en", 1.0, ("strict",)),
    ProviderPlan("springer", "en", 1.0, ("strict",)),
)
"""The English plan: every provider that indexes English, minus PubMed (which the tuning round
removed on 2026-09-27 for a negative contribution)."""

ARABIC: Final[tuple[ProviderPlan, ...]] = (
    ProviderPlan("openalex", "ar", 1.0, ("strict", "broad"), max_calls=2),
    ProviderPlan("doaj", "ar", 1.0, ("strict", "broad"), max_calls=2),
    ProviderPlan("crossref", "en", 1.0, ("strict",)),
)
"""The Arabic plan: the two Arabic-capable surfaces asked in Arabic, Crossref in English terms."""

ARABIC_REQUIRES_TRANSLATION: Final = frozenset({"crossref"})
"""Which entries of `ARABIC` were skipped when the router supplied no English terms."""

PARKED: Final[tuple[ProviderPlan, ...]] = (
    ProviderPlan("pubmed", "en", 1.0, ("strict", "relaxed")),
)
"""Configured and tested but named by no plan."""

PLANS: Final = MappingProxyType({"en": ENGLISH, "ar": ARABIC})

DEFAULT_LANGUAGE: Final = "en"


def plans_for(language: str) -> tuple[ProviderPlan, ...]:
    """The plan for a BCP-47 primary subtag, falling back to English."""
    return PLANS.get(language.strip().casefold().split("-")[0], PLANS[DEFAULT_LANGUAGE])


def select(
    language: str,
    *,
    available: frozenset[str],
    translated: bool,
) -> tuple[ProviderPlan, ...]:
    """The providers the plan consulted, in its order.

    An Arabic plan's entry that required translation was dropped when the router supplied no
    English terms.
    """
    chosen = []
    arabic = language.strip().casefold().split("-")[0] == "ar"
    for plan in plans_for(language):
        if plan.provider not in available:
            continue
        if arabic and plan.provider in ARABIC_REQUIRES_TRANSLATION and not translated:
            continue
        chosen.append(plan)
    return tuple(chosen)


__all__ = [
    "ARABIC",
    "ARABIC_REQUIRES_TRANSLATION",
    "DEFAULT_LANGUAGE",
    "ENGLISH",
    "PARKED",
    "PLANS",
    "ProviderPlan",
    "plans_for",
    "select",
]
