"""Which provider gets asked what, per language: the rung's retrieval plan.

**Why this is a table rather than a branch.** The rung used to fan out to every available provider
on every turn, with the same query, regardless of language or of what each provider actually
indexes. `eval/papers/free-stack-probes.json` shows what that cost: for an Arabic question,
PMC discarded the query terms and answered with its whole 2.4M-record subset, arXiv had no
Arabic corpus to search, and Springer's open-access API returned `404` for Arabic input — three
wasted round trips, and one of them actively harmful, on every Arabic turn.

**Weights are neutral; participation is the lever.** Every `weight` below is `1.0`, because under
rank decay a lower weight does not express a preference — it removes a provider from the page
entirely. The argument, and the measurement that forced it, are at the foot of this file. Which
providers run at all is what the table decides.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from eulen.knowledge.external.query import RELAXED_TERMS, QueryPlan, Rung

MAX_CALLS_CEILING: Final = 2
"""Provider calls a single turn may make to one vendor, once expansion is accounted for.

Two, not one, because a relaxation ladder that cannot fall through is not a ladder: the Arabic
open-access corpus is small enough that a strict conjunction over a four-concept question
routinely returns nothing, and the measured fix is to ask a second, broader question rather than
to accept the empty answer. Two, not three, because OpenAlex bills every search against a
$1/day budget (§10.7.2) and the rung's own deadline is 8 seconds shared across six providers.
"""


@dataclass(frozen=True, slots=True)
class ProviderPlan:
    """One provider's instructions for one language."""

    provider: str
    language: str
    """The language to ask this provider in — not always the question's.

    Crossref is the only entry asked in another language, and only for an Arabic question: its
    index is metadata, so an English term set is a fair question to ask of it. Providers whose
    corpora cannot hold Arabic are not asked at all, which is a routing decision rather than a
    translation one.
    """

    weight: float
    """This provider's contribution per ranked result in the fusion (`fusion.py`)."""

    rungs: tuple[str, ...]
    """Ladder rungs to walk, in order, until one answers. Names match `query.Rung.name`."""

    requires_translation: bool = False
    """Whether this provider is skipped when its language has no terms for the question.

    True for Crossref in the Arabic plan — the one translated provider that measured worth asking.
    Skipping is the honest outcome when no translation exists: the alternative is to ask an English
    index an Arabic question, which the probes show returns not a worse answer but a `404`, a `406`,
    or an arbitrary slice of a 2.4-million-record subset.
    """

    max_calls: int = 1

    def __post_init__(self) -> None:
        if self.weight < 0.0:
            raise ValueError(f"{self.provider!r} has a negative weight")
        if not self.rungs:
            raise ValueError(f"{self.provider!r} has no rungs to walk")
        if not 1 <= self.max_calls <= MAX_CALLS_CEILING:
            raise ValueError(
                f"{self.provider!r} asks for {self.max_calls} calls, outside 1..{MAX_CALLS_CEILING}"
            )


ENGLISH: Final[tuple[ProviderPlan, ...]] = (
    # Full text, broadest coverage, and the only surface with real Arabic depth (§10.7.1).
    # Two rungs, not three: the budget is spent on precision first and recall second, and a
    # `relaxed` rung in between would consume the second call without reaching the one that
    # answers a question whose vocabulary the corpus does not share. Measured — an Arabic
    # question found nothing until the disjunction ran, and `("strict", "relaxed", "broad")`
    # truncated at two calls never got there.
    ProviderPlan("openalex", "en", 1.0, ("strict", "broad"), max_calls=2),
    # Full text over vetted open-access journals, and the credibility stack's positive signal.
    ProviderPlan("doaj", "en", 1.0, ("strict", "broad"), max_calls=2),
    # PubMed is deliberately **not asked**: the page's own measurement of its participation is
    # negative. Under the shipping weights, removing it raises English nDCG@10 by
    # +0.0861 [+0.0562, +0.1183] (`eval/papers/free-stack-ndcg-contribution.md`, re-derived in
    # `eval/launch/free_stack_production.json`), because a biomedical corpus answering every
    # discipline fills page slots with works graded relevant at 0.11, against OpenAlex's 0.35
    # and Crossref's 0.69. A weight cannot express that — below `w ≈ 0.87` a weight is an
    # elimination, not a preference — so the participation table is where it is expressed. The
    # provider module, its tests and its pacing row stay: it is the surface a *measured*
    # per-query topic route would re-enter through, and no such route exists yet.
    # Metadata only — Crossref indexes titles and references, and its abstracts are sparse
    # enough that roughly one in ten of its rows survives `_as_candidate` at all.
    ProviderPlan("crossref", "en", 1.0, ("strict",)),
    # Preprints: no peer review, and §22.4's disclosure has to say so.
    ProviderPlan("arxiv", "en", 1.0, ("strict",)),
    # Open-access Springer. It returned ten records per query that Eulen kept none of, which
    # looked like a provider with nothing to offer; the records were real and the abstract was
    # an object rather than the string `clean_abstract` accepts, so the provider was discarding
    # its own results. Fixed, and it now contributes.
    ProviderPlan("springer", "en", 1.0, ("strict",)),
)
"""The English plan: every provider that indexes English, minus PubMed.

Language does not decide participation in English — the page's own measurement does, and PubMed's
is negative (see the note where its entry would sit)."""

ARABIC: Final[tuple[ProviderPlan, ...]] = (
    # The two surfaces §10.7.1 identified as Arabic-capable, and the only two the probes show
    # returning anything for an Arabic question without translation. Same two-rung budget as the
    # English plan, and for the same reason.
    ProviderPlan("openalex", "ar", 1.0, ("strict", "broad"), max_calls=2),
    ProviderPlan("doaj", "ar", 1.0, ("strict", "broad"), max_calls=2),
    # Asked in English terms where the router supplied them. Crossref's index is metadata and
    # language-agnostic, so an English term set is a fair question to ask of it — and measured, it
    # is the one translated provider that answers well: 55% of its positions graded relevant
    # against the Arabic questions, against 21% for OpenAlex's own Arabic answers.
    ProviderPlan("crossref", "en", 1.0, ("strict",), requires_translation=True),
    # PubMed, Springer and arXiv are **not** asked an Arabic question, and the measurement is why.
    #
    # Asked in translated English terms they answered at 3.4%, 3.0% and unmeasurably respectively —
    # and volume is what makes a bad provider destructive under rank-fair fusion, because PubMed
    # returned 7.6 positions per query, so its eighth position competes with OpenAlex's eighth. On
    # the same 50 Arabic questions: OpenAlex alone 0.289 precision@10, OpenAlex + Crossref 0.357
    # (+0.068 [+0.030, +0.108] and nDCG +0.074 [+0.021, +0.138], both excluding zero), and adding
    # all four translated providers 0.213 (-0.075 [-0.156, -0.004]).
    #
    # A weight cannot express this. Below about 0.87 a provider's *best* work scores under a
    # full-weight provider's tenth, so a smaller weight is a silent removal rather than a
    # preference — which is why the correction is participation, not weighting. The direction is
    # mechanistic: PubMed's corpus is biomedical English, and its Arabic behaviour was already
    # documented as degenerate rather than merely poor. The magnitude is a tuning-set estimate and
    # is not confirmed on held-out queries.
)
"""The Arabic plan: the Arabic surfaces reachable directly, and the one translated provider that
measured worth asking. Arabic is the plan where participation matters most, because the providers
that cannot index Arabic are not merely weaker there — asked anyway, they return volume that
displaces the Arabic evidence that works."""

PARKED: Final[tuple[ProviderPlan, ...]] = (
    # PubMed left the English plan on 2026-09-27 (see the note in `ENGLISH`) and no plan names
    # it now. Its parameters stay declared so that the surface is *parked* rather than absent:
    # the provider is still built, registered and tested, and a future per-query topic route
    # re-enters through this entry. Nothing here is returned by `plans_for` or `select`, so a
    # parked provider is never consulted, and its absence from a page is a decision rather than
    # a gap.
    ProviderPlan("pubmed", "en", 1.0, ("strict", "relaxed")),
)
"""Surfaces that are configured and tested but that no plan consults, and the measurement that
parked each one.

The distinction is the one `test_provider_guards` enforces: every registered provider is either
named by a plan or parked here, and never neither. A provider that quietly vanished from the
tables would take its rung ladder, its pacing row and its tests out of the architecture without
saying so.
"""

PLANS: Final[MappingProxyType[str, tuple[ProviderPlan, ...]]] = MappingProxyType(
    {"en": ENGLISH, "ar": ARABIC}
)

DEFAULT_LANGUAGE: Final = "en"
"""The plan for a language with no table entry.

English rather than an empty plan, because an unrecognised subtag is a detection failure and
the honest response to it is the widest plan available, not no retrieval at all.
"""


def plans_for(language: str) -> tuple[ProviderPlan, ...]:
    """The plan for a BCP-47 primary subtag, falling back to English."""
    return PLANS.get(language.strip().casefold().split("-")[0], PLANS[DEFAULT_LANGUAGE])


def rungs_for(plan: QueryPlan, policy: ProviderPlan) -> tuple[Rung, ...]:
    """The ladder rungs a provider will walk, in order, bounded by its call budget.

    `policy.rungs` names rungs the analysis produced. A name the analysis did not produce — a
    `relaxed` rung for a one-term question, say — is absent rather than an error, because the
    ladder's shape depends on the question while the policy is fixed, and a fixed policy that
    raised on a short question would fail on exactly the questions that need no relaxation.
    """
    produced = {rung.name: rung for rung in plan.ladder()}
    chosen = [produced[name] for name in policy.rungs if name in produced]
    return tuple(chosen[: policy.max_calls])


def members_for(
    plan: QueryPlan, policy: ProviderPlan, rung: Rung, *, question_language: str
) -> tuple[str, ...]:
    """The members to search for on one rung, in the language this provider is asked in.

    A `strict` or `broad` rung takes every member; a `relaxed` rung takes the leading ones, which
    is what makes it a relaxation rather than a rephrasing. The member list itself comes from
    `QueryPlan.members_for`, so a provider asked in another language searches that language's
    terms rather than the student's.
    """
    members = plan.members_for(policy.language, question_language=question_language)
    if rung.operator == "OR" or rung.name == "strict":
        return members
    return members[:RELAXED_TERMS]


"""Every weight above is `1.0`, and that is a correction rather than a default.

The first version graded the providers by corpus kind — 0.9 for DOAJ down to 0.5 for Springer —
which reads as "less important" and does not mean that here. A provider's rank-1 work scores
`weight / (K + 1)`, and a weight-`1.0` provider filling ten positions contributes from `1/61`
down to `1/70`, so a lower-weighted provider's *best* result only reaches the page when
`weight > 70/61`, about 0.87. Everything below that line is not down-weighted, it is eliminated:
measured, PubMed (0.8) filled **0.00** of the English top ten and Crossref (0.7) filled 0.36,
while the fused order was OpenAlex's own order in 8.82 of ten slots. Two providers were being
paid for and never seen.

A weight can only express a preference within a band narrow enough for the preference to survive
the rank decay, which for `K = 60` is a few per cent. Nothing here justifies a few per cent
difference, so expressing no preference is the honest choice: `K` makes fusion rank-fair, the
routing table decides who participates at all, and the previous weighting was an unearned prior
that silently became a filter.
"""


def select(
    language: str,
    *,
    available: frozenset[str],
    translated: bool,
) -> tuple[ProviderPlan, ...]:
    """The providers to consult, in the order the plan ranks them.

    `available` is the set of providers this deployment can actually call — the same set
    `disabled_retrieval_providers` and each provider's own `available()` already decide. This
    function never overrides that; it only narrows it.

    `translated` reports whether other-language terms exist for this turn. A plan entry marked
    `requires_translation` is dropped when they do not, which is what keeps an Arabic turn from
    spending three round trips on providers that answered it with a `404`, a `406`, or an
    arbitrary slice of everything.
    """
    chosen = []
    for plan in plans_for(language):
        if plan.provider not in available:
            continue
        if plan.requires_translation and not translated:
            continue
        chosen.append(plan)
    return tuple(chosen)


__all__ = [
    "ARABIC",
    "DEFAULT_LANGUAGE",
    "ENGLISH",
    "MAX_CALLS_CEILING",
    "PLANS",
    "ProviderPlan",
    "members_for",
    "plans_for",
    "rungs_for",
    "select",
]
