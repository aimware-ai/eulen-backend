"""Which provider gets asked what: the rung's retrieval plan (§10.7).

**The student's language does not constrain the retrieval language or the source language.** It
decides how Eulen understands the question and how it answers; it does not decide what language
the strongest scholarship is written in, and most of it is English. So the plan is the same for
every question language: the router derives the English representation of the question
(`RoutingDecision.retrieval_terms`, `retrieval_phrases`), the same providers are asked in English
that an English question would ask, the best papers are retrieved wherever they are written, and
the *answer* is written in the student's language.

**An Arabic question also keeps one Arabic-native source.** Not because Arabic questions need
Arabic papers, but because the evidence says the Arabic surface finds relevant work the English
representation does not reach — for topics whose literature is regional or Arabic-language — and
the reranker, which reads the student's own question, places it well. It is one provider asked once
more, in Arabic (`NATIVE`), beside the English plan; it is the whole plan for an Arabic question
the router could give no English terms for.

**Which providers, and why only those.** No provider is here by right. Each is named by this file
only if the held-out evidence (`eval/launch/free-stack-v2/decision.json`, pre-registered in
`eval/papers/FREE_STACK_LANGUAGE_AGNOSTIC_PREREGISTRATION.md`) and its operational record support
it, and a provider that is inferior, unreliable, slow, redundant or harmful is *parked* (below)
rather than kept for its name. The selection rule is the pre-registered one: among the
configurations that are statistically non-inferior to the best, the one with the fewest providers.

**Two tiers: a baseline that is always asked, and enrichment that may be absent.** `PRIMARY` and
`NATIVE` are the baseline (plan A4) — reliable providers, every one of which the turn waits for. A
provider that is good but fails the availability gate is not parked for that: `ENRICHMENT` lists the
ones the evidence says raise the page (`eval/launch/free-stack-v3/enrichment-confirm.json`), and
`select_enrichment` offers them only if the deployment names them. They are asked beside the
baseline and the turn waits for them only a bounded grace after it (`AcademicSource`); whatever
happens to them — refused, slow, failing, abandoned — the page is then exactly the baseline's. **A
deployment names none by default**: a provider's terms are the founders' to settle before it is
switched on, and a credential's presence alone must never do it.

**Weights are neutral; participation is the lever.** Every `weight` below is `1.0`, because under
rank decay a lower weight does not express a preference — it removes a provider from the page
entirely. The argument, and the measurement that forced it, are at the foot of this file. Which
providers run at all is what the table decides.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from eulen.knowledge.external.language import primary
from eulen.knowledge.external.query import RELAXED_TERMS, QueryPlan, Rung

MAX_CALLS_CEILING: Final = 2
"""Provider calls a single turn may make to one vendor, once expansion is accounted for.

Two, not one, because a relaxation ladder that cannot fall through is not a ladder: a strict
conjunction over a four-concept question routinely returns nothing on a narrow corpus, and the
measured fix is to ask a second, broader question rather than to accept the empty answer. Two, not
three, because OpenAlex bills every search against a daily budget (§10.7.2) and the rung's own
deadline is 8 seconds shared across the providers.
"""


MAX_ATTEMPTS_CEILING: Final = 3
"""Tries the rung may make at one provider within one consultation, including the first.

Three, because the provider's share of the rung is half of an 8-second descent and a retry has to
wait out the vendor's pacing interval (about a second) and then make a call that can itself take
one to two seconds; a fourth try cannot finish inside the share.
"""


@dataclass(frozen=True, slots=True)
class ProviderPlan:
    """One provider's instructions for one language."""

    provider: str
    language: str
    """The language to ask this provider in — not the student's.

    `en` for every provider in `PRIMARY`: an English-native index is asked the English
    representation of the question whatever language it was written in. `ar` is used by exactly one
    entry, the native source, which asks the Arabic surface an Arabic question.
    """

    weight: float
    """This provider's contribution per ranked result in the fusion (`fusion.py`)."""

    rungs: tuple[str, ...]
    """Ladder rungs to walk, in order, until one answers. Names match `query.Rung.name`."""

    max_calls: int = 1

    attempts: int = 1
    """How many times the rung tries this provider when it is refused with a rate limit that states
    no wait (`ProviderRateLimitedError` without `retry_after`), the first try included.

    **One for every provider but one.** A `429` from a vendor whose limit Eulen honours means "you
    are too fast", and trying again at once would answer it with the thing it complained about.
    Semantic Scholar's gateway refuses a quarter to a half of requests whatever their spacing
    (`FREE_STACK_CORE_S2_PREREGISTRATION.md` §3), so for it a refusal means "try again" and one
    attempt is a coin flip. Each attempt re-enters the pacing gate (`AcademicSource._fetch`), so
    retries are paid for out of the same cumulative rate as first tries — they never hide behind one
    reservation. A vendor that *states* a wait is obeyed, not retried.
    """

    @property
    def source(self) -> str:
        """The provider asked in one language: what fusion, logs and outcomes are keyed by.

        Keyed by provider alone, an Arabic question's two questions to OpenAlex — its English
        representation and its own words — would be one entry that overwrote the other.
        """
        return f"{self.provider}-{self.language}"

    def __post_init__(self) -> None:
        if self.weight < 0.0:
            raise ValueError(f"{self.provider!r} has a negative weight")
        if not self.rungs:
            raise ValueError(f"{self.provider!r} has no rungs to walk")
        if not 1 <= self.max_calls <= MAX_CALLS_CEILING:
            raise ValueError(
                f"{self.provider!r} asks for {self.max_calls} calls, outside 1..{MAX_CALLS_CEILING}"
            )
        if not 1 <= self.attempts <= MAX_ATTEMPTS_CEILING:
            raise ValueError(
                f"{self.provider!r} asks for {self.attempts} attempts, "
                f"outside 1..{MAX_ATTEMPTS_CEILING}"
            )


PRIMARY: Final[tuple[ProviderPlan, ...]] = (
    # Full text and the broadest coverage. Two rungs, not three: the budget is spent on precision
    # first and recall second, and a `relaxed` rung in between would consume the second call
    # without reaching the one that answers a question whose vocabulary the corpus does not share.
    ProviderPlan("openalex", "en", 1.0, ("strict", "broad"), max_calls=2),
    # Metadata plus the abstracts that survive; small per query and the highest-yield source per
    # call in the evidence. Asked in English terms, so it needs no Arabic corpus to serve an Arabic
    # question.
    ProviderPlan("crossref", "en", 1.0, ("strict",)),
)
"""The plan for every question that has, or is written in, English."""

NATIVE: Final[tuple[ProviderPlan, ...]] = (
    # The Arabic-native surface, asked in Arabic. Beside the English plan it is the configuration
    # that scored best on the page a student sees, by a margin no other configuration came within;
    # alone it is the plan for an Arabic question with no English representation (the router was
    # unavailable or found no concepts), where there is nothing else to ask.
    ProviderPlan("openalex", "ar", 1.0, ("strict", "broad"), max_calls=2),
)
"""What an Arabic question is asked in Arabic, in addition to `PRIMARY` where English terms exist
and instead of it where they do not. Another language has no native surface here."""

PARKED: Final[tuple[ProviderPlan, ...]] = (
    # DOAJ: negative in both languages on held-out questions — the page is worse with it fused
    # than without — and its Arabic surface was the second half of the plan this file replaces.
    # It answers reliably and quickly; the pages it contributes are worse than the pages without it.
    ProviderPlan("doaj", "en", 1.0, ("strict", "broad"), max_calls=2),
    # PubMed: a biomedical corpus answering every discipline, and the slowest provider measured
    # (p90 7.4 s against a 4 s ceiling). Negative outside `medicine_health`; not positive inside it.
    ProviderPlan("pubmed", "en", 1.0, ("strict", "relaxed")),
    # arXiv: one request every three seconds across the whole deployment, refused on the first
    # attempt often enough to fail the availability gate, and no measurable contribution.
    ProviderPlan("arxiv", "en", 1.0, ("strict",)),
    # Springer: a daily allowance of 400 calls, which at any real load takes part in a few per cent
    # of turns; where it did take part its contribution was not positive.
    ProviderPlan("springer", "en", 1.0, ("strict",)),
)
"""Surfaces that are configured and tested but that no plan consults, and the measurement that
parked each one.

The distinction is the one `test_provider_guards` enforces: every registered provider is either
named by a plan (`PRIMARY`, `NATIVE`, `ENRICHMENT`) or parked here, and never neither. A provider
that quietly vanished from the tables would take its rung ladder, its pacing row and its tests out
of the architecture without saying so. Parking is reversible by a line in `PRIMARY`; the evidence
that would justify one is a measured per-discipline route (`tools.free_stack_decide`, decision D3).
"""

ENRICHMENT: Final[tuple[ProviderPlan, ...]] = (
    # CORE: a conjunction over title and abstract, then a disjunction. Twenty results a search
    # (`core.PAGE_SIZE_MAXIMUM`): its latency is per result, and two rungs must fit the provider's
    # four-second share. Asked in English for every question and in Arabic as well for an Arabic one
    # — the two lists together are what raised the Arabic page by 0.083 (nDCG@10, sealed set).
    ProviderPlan("core", "en", 1.0, ("strict", "broad"), max_calls=2),
    ProviderPlan("core", "ar", 1.0, ("strict", "broad"), max_calls=2),
    # Semantic Scholar: one request over the leading words of the question, because its limit is one
    # request a second across everything (`pacing.POLICIES`) and its search is a conjunction that
    # empties on a full sentence. Up to three tries, because its `429` is load-shedding.
    ProviderPlan("semanticscholar", "en", 1.0, ("relaxed", "strict"), attempts=3),
    ProviderPlan("semanticscholar", "ar", 1.0, ("relaxed", "strict"), attempts=3),
)
"""Providers that raise the page and fail the availability gate: CORE and Semantic Scholar.

Each is a *unit*: its English consultation and, for an Arabic question, its Arabic one, which
contribute **all or nothing** — a unit whose every consultation answered inside the grace is fused
in, any other is left out whole (`AcademicSource._harvest`). The entries are the ones the campaign
asked (`tools.free_stack_v2.ADDED_ARM_POLICIES`, frozen there), so the evidence is of exactly this.
"""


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


def select_enrichment(
    language: str,
    *,
    available: frozenset[str],
    translated: bool,
    enabled: frozenset[str],
) -> dict[str, tuple[ProviderPlan, ...]]:
    """The enrichment units to consult, by provider: those the deployment names and can call.

    The same language rule as `select`: English consultations whenever the question has an English
    representation (or is not Arabic), and an Arabic one in addition for an Arabic question. A
    provider with no consultation left for this turn is absent rather than empty. `enabled` is the
    deployment's own list (`retrieval_enrichment_providers`); a provider not in it is never asked,
    whatever it holds a credential for.
    """
    arabic = primary(language) == "ar"
    units: dict[str, list[ProviderPlan]] = {}
    for policy in ENRICHMENT:
        if policy.provider not in enabled or policy.provider not in available:
            continue
        if policy.language == "ar" and not arabic:
            continue
        if policy.language == "en" and arabic and not translated:
            continue
        units.setdefault(policy.provider, []).append(policy)
    return {provider: tuple(group) for provider, group in units.items()}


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

    `translated` reports whether English terms exist for this turn. **The plan is `PRIMARY` for
    every question language**, asked in English: the question as written if it is English, the
    router's English representation if it is not. An Arabic question adds `NATIVE`, and when it has
    no English terms `NATIVE` is all it gets — asking an English index the raw Arabic question is
    what the probes measured returning a `404`, a `406` or an arbitrary slice of a whole subset.
    A question in any other language with no English terms is asked as written, as it always was:
    an unrecognised language is a detection failure, and the honest response is the widest plan,
    not none.
    """
    arabic = primary(language) == "ar"
    table = PRIMARY if translated or not arabic else ()
    if arabic:
        table = (*table, *NATIVE)
    return tuple(plan for plan in table if plan.provider in available)


__all__ = [
    "ENRICHMENT",
    "MAX_ATTEMPTS_CEILING",
    "MAX_CALLS_CEILING",
    "NATIVE",
    "PARKED",
    "PRIMARY",
    "ProviderPlan",
    "members_for",
    "rungs_for",
    "select",
    "select_enrichment",
]
