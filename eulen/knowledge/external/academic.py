"""Rung 3 of §10.1.1's hierarchy: the academic source stack (§10.7, §10.7.1, §10.8,
§10.11, §32.40, §32.41, §32.73).

**One rung, several providers, and the difference matters to the descent.** §10.1.1 ranks
*sources*, and "the academic literature" is one source from a student's point of view even
though reaching it means calling OpenAlex, DOAJ, Crossref, PubMed, arXiv and Springer.
Registering six rungs would make the rung ceiling meaningless — three rungs of
budget would be spent before the personal-material rung was reached — and would put five
`retrieval_events` rows about Eulen's plumbing in front of every question.

**Providers are consulted concurrently, and each one is bounded on its own.** They are
independent services with independent latencies, and a serial fan-out would make the rung as
slow as its slowest member on every turn. Concurrency alone was not enough, though: the rung
used to wrap the whole gather in one deadline *and* hand every provider the same value, so a
single slow provider and the rung's own backstop raced — and when the backstop won, the
gather was cancelled and **every** other provider's results were destroyed while the rung
recorded `error`. The fan-out now has three separate bounds, and the salvage follows from
them:

1. **Each provider call gets most of the rung's remaining budget, and not all of it**
   (`_PROVIDER_SHARE`). One provider's slowness can no longer consume the time the others
   need, and because they run concurrently the fan-out as a whole finishes inside that share.
2. **Ranking gets whatever is left of the rung's deadline** — which is not a formality: the
   ranking stage (language resolution, two `source_records` round trips, materialisation
   and a cross-encoder pass) used to run *outside* any timeout at all, so the rung could
   overrun the descent's shared budget on its own.
3. **The rung keeps one backstop at its full deadline.** With both stages bounded well
   inside it, reaching it now means a defect in Eulen's own code or broker rather than a slow
   vendor, and it is logged as such.

**Enrichment never delays or degrades the baseline.** The providers `plans.PRIMARY` and
`plans.NATIVE` name are the baseline and the fan-out waits for all of them, as it always did. The
ones `plans.ENRICHMENT` names — good but unreliable, so best-effort — are started at the same
instant and waited for only `enrichment_grace_seconds` *after the baseline has finished* (and never
past the providers' share of the turn). A unit that has not answered by then is **abandoned**:
cancelled, its candidates left out, and not counted against the vendor, because a cancellation is
Eulen's impatience and not a verdict. A unit contributes all or nothing — every consultation of it
answered in time, or none of its lists is fused — so the page is always the page of one of the
*arrival states* the evidence measured (`tools.free_stack_enrichment`), and with no unit delivered
it is the baseline's page exactly: fusion is then a function of the baseline's lists alone, in the
same order. Enrichment is only ever consulted beside a baseline; it is never the plan by itself.

**Every provider also passes §32.73's pacing gate before it is asked.** A provider whose
vendor is cooling down, whose day's allowance is spent, or whose single flight slot another
replica holds is *not called* — and a provider that is not called is neither a success nor a
failure, which is why `not_checked`/`rate_limited` became reachable here. Reporting `error`
would blame a vendor nobody asked; `empty` would claim the literature had nothing when Eulen
never looked (§10.11).

**The order of the stages is the order of the guarantees, and it is not rearrangeable:**

1. **Plan, then fan out** across the providers this language's plan selects from those available,
   each asked in its own query language and query shape (`plans.py`).
2. **Deduplicate and fuse** by canonical identifier (`fusion.py`), because one paper reached
   through three providers is one paper — and the positions it held in each are summed onto it
   rather than counted as three independent observations.
3. **Exclude retracted sources** (§32.40) — *before* ranking, because exclusion is not a
   penalty and a retracted paper must not be able to rank at all.
4. **Refine by credibility** (§10.7) — DOAJ membership, citation count and recency order the
   passages whose fused relevance scores are identical; they never reorder one the spine
   separates. There is deliberately no relevance floor here: a floor needs a calibrated
   relevance scale (`retrieval_relevance_floor` governs the corpus rungs, whose relevance is
   an absolute `[0, 1]` claim per candidate — `ranking.relevance`), and this rung's spine is
   a reciprocal-rank sum whose units are not a threshold anybody could set.
5. **Rerank** with the same cross-encoder the internal rungs use, then cut to what was asked
   for.
6. **Resolve language** (§10.7.1) — each paper that is left is labelled with the language its own
   text is written in, because the upstream flags are demonstrably noisy and several providers
   publish none. Nothing is dropped for being in a different language from the question.
7. **Materialise** what is left into `corpus_chunks`, so a passage can be cited and §10.12 can
   verify against the stored text.

Steps 1 and 2 are specific to this rung's multi-provider fan-out and stay here. Steps 3
through 7 are shared with rung 4 since §33.1 item 6's redesign, extracted to
`candidate_ranking.py` — both rungs produce the same `ExternalCandidate` shape and both
owe a retracted DOI the same exclusion, so the recipe is written once (§10.1.1's
no-duplicate-evidence-path principle, applied to how evidence is *ranked* rather than only
to where it is *sourced*).

Step 3 is a filter and comes before the ranking of 4 and 5. Doing
credibility as a penalty inside ranking would let a retracted paper rank fourth instead of
not at all, which is precisely what §32.40 refuses.

**Copy and prompts frame this as well-evidenced, never exhaustive** (§10.8). An independent
peer-reviewed replication measured a comparable literature-search tool's real-world sensitivity
averaging ~39.5% against a marketed ~95–97% — the same caution against implying completeness
applies here, and no combination of these six providers is a complete view
of the literature. Nothing this rung returns implies completeness, and `SourceKind.ACADEMIC`'s
disclosure — "peer-reviewed **or preprint** literature" — is what the model reads, except for a
candidate identified as a preprint server's deposit, which is described as a preprint
(`preprints`).

**Unavailable providers are skipped, not failed** (§10.1.1). An unset Springer key, an
OpenAlex key that has not been provisioned and a provider an operator
has disabled are all the same thing here: fewer providers answered. The rung reports `empty`
when they all answered with nothing and `error` only when every provider that was consulted
failed — because "the literature has nothing on this" and "we could not reach the literature"
are different statements about a student's coursework (§10.11, §32.44). And when the plan
selects no provider at all — none is applicable to the turn's language and none was reachable
through translation, or the message holds nothing to search for — the rung reports
`not_checked`/`no_provider_selected`, because a rung that asked nobody must not claim the
literature was searched and came back bare.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum

from eulen.accounts.credits import CallClearance, CreditService
from eulen.accounts.pricing.vendors import billed_as
from eulen.data.engine import Database
from eulen.knowledge.charging import charge_vendor, charger, clear_vendor, conclude_vendor
from eulen.knowledge.external import candidate_ranking, plans, query
from eulen.knowledge.external.credibility import CredibilitySignals, CredibilityStore
from eulen.knowledge.external.fusion import fuse
from eulen.knowledge.external.language import LanguageResolver, primary
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.pacing import PacingRefusal, ProviderPacer
from eulen.knowledge.external.plans import ProviderPlan
from eulen.knowledge.external.preprint_resolution import PreprintResolver
from eulen.knowledge.external.providers import (
    AcademicProvider,
    ProviderError,
    ProviderRateLimitedError,
    candidates_in,
)
from eulen.knowledge.models import CapabilityState, NotCheckedReason
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Reranker
from eulen.knowledge.sources import SourceKind, SourceOutcome, SourceRequest, elapsed_ms

logger = logging.getLogger(__name__)

_PROVIDER_SHARE: float = 0.65
"""How much of the rung's remaining budget the network fan-out may take: 5.2 s of the 8-second
descent default, which leaves 2.8 s to rank.

The two stages have different variance: the fan-out is several third-party round trips whose
worst case nobody can bound, while ranking is local work over a bounded candidate set. The share
is what guarantees the ranking has time at all.

It was half, from when ranking wrote every candidate to the corpus first. Four seconds then cut
off providers that were about to answer: of 17 baseline calls over seven questions, English and
Arabic (2026-12-31, no bound), four took 4.0 to 4.7 s, all four answered, and on one question
those were both of the providers asked, which is a rung recorded as `error`.
"""


class _Disposition(StrEnum):
    """What one provider did, which is what the salvage is computed from."""

    ANSWERED = "answered"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    PACED_OUT = "paced_out"
    ABANDONED = "abandoned"
    """An enrichment provider still running when the grace ended: cancelled, and not a vendor's
    failure. Neither answered nor failed, so it is in neither count `_Harvest` keeps."""


@dataclass(frozen=True, slots=True)
class _ProviderOutcome:
    """One provider's contribution to the turn, including the ones that contributed nothing.

    **Two latencies, because they answer two different questions.** `wait_ms` is the time spent
    getting §32.73's leave to call — a single-flight slot another replica may hold, a token
    bucket that has to refill — and is a fact about Eulen's own pacing. `call_ms` is the time the
    provider took to answer once it was called, and is the only figure that is a fact about the
    vendor. One number covering both, which is what this record used to hold, read as a slow
    vendor when the vendor was being rate-limited by us, and it also swallowed the vendor-spend
    write that follows an answered call. `None` means the phase never happened or never finished
    being measured — a paced-out provider was never called, and a pacer that failed before it
    answered has no wait to report — which is not the same fact as zero.
    """

    source: str
    """The provider asked in one language (`ProviderPlan.source`): `openalex-en`, `openalex-ar`."""

    disposition: _Disposition
    wait_ms: int | None = None
    call_ms: int | None = None
    refusal: PacingRefusal | None = None
    attempts: int = 1
    """How many times the gate admitted a call to this provider for this consultation. One for every
    provider whose plan allows one (`ProviderPlan.attempts`); a retried provider's `call_ms` and
    `wait_ms` are the sums over its attempts, and the pacing interval Eulen slept between them is
    part of `wait_ms`."""

    failure: str | None = None
    """The exception class that took a `FAILED` provider out — never its message, which can carry
    a response body (§21.1). `ProviderRateLimitedError` and `ProviderRejectedError` are what
    separate a vendor asking to be left alone from a credential that no longer works."""

    reported: tuple[CredibilitySignals, ...] = ()
    """The retracted works it named and has no text of (`AcademicProvider.search`)."""


@dataclass(slots=True)
class _Timing:
    """Where one provider consultation's time went, filled in as it happens.

    Mutable and passed down rather than returned, because the phases end in three different ways —
    an answer, an exception, a timeout — and the two that raise cannot hand a value back. The
    caller reads it after the fact, whichever way the consultation ended.
    """

    wait_ms: int | None = None
    call_ms: int | None = None
    attempts: int = 0


class _ProviderTimeoutError(ProviderError):
    """The provider had its share of the rung and did not answer.

    **Raised inside the pacing context manager on purpose.** It is Eulen's own failure to get
    an answer, not a vendor signal, so it must count towards
    `ProviderPolicy.failure_threshold` — three in a row cools the vendor down — rather than
    cooling it down on the first occurrence the way an explicit `429` does. A tarpitting
    vendor would otherwise cost a slice of every turn forever without ever being backed off,
    and a single slow second on the network would remove a healthy source.
    """

    def __init__(self, provider: str, budget: float) -> None:
        super().__init__(provider, f"no answer within {budget:.1f}s")


@dataclass(frozen=True, slots=True)
class _UnitResult:
    """One enrichment provider's consultations: what each asked, returned and did, and whether the
    unit as a whole may be fused in."""

    delivered: bool
    entries: tuple[tuple[ProviderPlan, tuple[ExternalCandidate, ...], _ProviderOutcome], ...]


@dataclass(frozen=True, slots=True)
class _Harvest:
    """What the fan-out produced, and what every provider did."""

    candidates: tuple[ExternalCandidate, ...]
    outcomes: tuple[_ProviderOutcome, ...]
    delivered: tuple[str, ...] = ()
    """The enrichment providers whose lists were fused in. An enrichment provider absent from here
    and present in `outcomes` was consulted and left out."""
    consulted: tuple[str, ...] = ()
    """Every enrichment provider that was started this turn."""

    @property
    def reported(self) -> tuple[CredibilitySignals, ...]:
        """Every retraction a provider reported without a candidate, whether or not its list was
        fused in: a flag is a fact about the paper and no part of a ranking."""
        return tuple(each for outcome in self.outcomes for each in outcome.reported)

    @property
    def asked(self) -> int:
        """How many providers were called and gave a verdict: it answered or it failed.

        A refused one was never called, and an abandoned one was called but is no evidence of
        anything — the grace ended on it — so neither can make a rung look `empty` or `error`.
        """
        return sum(
            1
            for o in self.outcomes
            if o.disposition not in (_Disposition.PACED_OUT, _Disposition.ABANDONED)
        )

    @property
    def failed(self) -> int:
        """How many were called and did not answer, whether they errored or ran out of time."""
        return sum(
            1
            for o in self.outcomes
            if o.disposition in (_Disposition.FAILED, _Disposition.TIMED_OUT)
        )

    @property
    def paced_out(self) -> int:
        return sum(1 for o in self.outcomes if o.disposition is _Disposition.PACED_OUT)

    @property
    def all_failed(self) -> bool:
        """Whether every provider that was asked came back with an error.

        The distinction §10.11 turns on. Some providers failing and some returning nothing is
        `empty` — the stack was reached and had nothing. *Every* provider failing is `error`,
        because nothing was learned about whether the material exists.
        """
        return self.asked > 0 and self.failed == self.asked

    @property
    def nothing_asked(self) -> bool:
        """Whether §32.73's gate refused every provider this turn.

        A third state, not a shade of the other two: nothing was learned about the literature
        because Eulen chose not to look. Providers that were merely *unavailable* do not reach
        here — they are filtered out before the fan-out and the rung is skipped upstream as
        `source_unavailable` (§32.44).
        """
        return self.asked == 0 and self.paced_out > 0

    @property
    def nothing_planned(self) -> bool:
        """Whether the rung's own plan selected no provider to ask.

        Its own outcome, and not a shade of `nothing_asked`: nothing was learned about the
        literature here either, but not because Eulen declined a vendor — no provider the plan
        names was available in the deployment, or the message held nothing to ask one, so the plan
        was empty before a call could be planned (`_policies`).
        Recorded as `not_checked`/`no_provider_selected`, never `empty`: reporting "the
        literature had nothing" for a rung that asked nobody is the §10.11 false statement
        this rung exists to avoid.
        """
        return self.asked == 0 and self.paced_out == 0


class AcademicSource:
    """§10.1.1's rung 3, over §10.7's provider stack.

    Holds its collaborators for the life of the process and no per-turn state, so one
    instance serves every turn on the replica.
    """

    def __init__(
        self,
        *,
        providers: Sequence[AcademicProvider],
        pacer: ProviderPacer,
        database: Database,
        metering: CreditService,
        reranker: Reranker,
        resolver: LanguageResolver,
        english_configuration: str,
        arabic_configuration: str,
        candidate_limit: int,
        disabled: frozenset[str] = frozenset(),
        authenticated: frozenset[str] = frozenset(),
        rerank_ceiling: int = 0,
        arabic_rerank_ceiling: int | None = None,
        enrichment: frozenset[str] = frozenset(),
        enrichment_grace_seconds: float = 0.0,
        preprints: PreprintResolver | None = None,
    ) -> None:
        self._providers = tuple(providers)
        self._pacer = pacer
        self._database = database
        # §0.3: nothing reaches a provider except through the credit service. OpenAlex
        # bills $1 per 1,000 searches (§10.7.2), so this rung spends real money and the
        # register has to be able to say how much (§18.9 Group F).
        self._credits = metering
        self._reranker = reranker
        self._resolver = resolver
        self._preprints = preprints
        self._english = english_configuration
        self._arabic = arabic_configuration
        self._candidate_limit = candidate_limit
        self._disabled = disabled
        self._authenticated = authenticated
        self._rerank_ceiling = rerank_ceiling
        self._arabic_rerank_ceiling = arabic_rerank_ceiling
        self._enrichment = enrichment
        self._grace = max(0.0, enrichment_grace_seconds)
        self._store = CredibilityStore()

    @property
    def kind(self) -> SourceKind:
        return SourceKind.ACADEMIC

    def available(self) -> bool:
        """Whether any provider in the stack can be called at all (§10.1.1, §32.44).

        Any, not all. §10.7's stack is deliberately several sources so that no one of them is
        load-bearing — an unset Springer key must not take the rung down when arXiv,
        DOAJ, Crossref and PubMed need no key at all. The rung is unavailable only when
        nothing in it is, which in practice means a deployment that has disabled the lot.
        """
        return any(self.asks(provider) for provider in self._providers)

    async def search(self, request: SourceRequest) -> SourceOutcome:
        """Consult the academic stack within this rung's share of the budget (§10.11)."""
        started = time.monotonic()
        try:
            harvest = await asyncio.wait_for(
                self._harvest(request), timeout=request.deadline_seconds
            )
        except TimeoutError:
            # The backstop, and it should be unreachable: both stages below are bounded well
            # inside this one. Reaching it means Eulen's own code or broker hung, not that a
            # vendor was slow, so it is loud rather than routine.
            logger.error(
                "Academic rung exceeded its own deadline with both stages bounded; "
                "this is a defect rather than a slow vendor",
                extra={"retrieval_source": self.kind.value},
            )
            return self._outcome(CapabilityState.ERROR, (), started)
        except Exception:
            logger.warning(
                "Academic rung failed; the descent continues",
                exc_info=True,
                extra={"retrieval_source": self.kind.value},
            )
            return self._outcome(CapabilityState.ERROR, (), started)

        self._log_dispositions(harvest)

        if harvest.all_failed:
            # Every provider that was asked errored. Reporting `empty` here would be a false
            # statement about the literature rather than a vague one (§10.11).
            return self._outcome(CapabilityState.ERROR, (), started)
        if harvest.nothing_asked:
            return self._outcome(
                CapabilityState.NOT_CHECKED,
                (),
                started,
                reason=NotCheckedReason.RATE_LIMITED,
            )
        if harvest.nothing_planned:
            # No provider was asked, because the plan selected none for this turn or the message
            # held nothing to search for. Not `empty`: nothing was learned about the literature,
            # so claiming it had nothing would be a false statement about the student's
            # coursework (§10.11).
            return self._outcome(
                CapabilityState.NOT_CHECKED,
                (),
                started,
                reason=NotCheckedReason.NO_PROVIDER_SELECTED,
            )
        if not harvest.candidates and not harvest.reported:
            return self._outcome(CapabilityState.EMPTY, (), started)

        remaining = request.deadline_seconds - (time.monotonic() - started)
        if remaining <= 0:  # pragma: no cover — the fan-out is bounded at half the budget (:116)
            logger.warning(
                "The academic fan-out used the rung's whole budget; nothing was ranked",
                extra={"retrieval_source": self.kind.value},
            )
            return self._outcome(CapabilityState.ERROR, (), started)
        try:
            passages = await asyncio.wait_for(
                self._rank(
                    request,
                    harvest.candidates,
                    reported=harvest.reported,
                    deadline=time.monotonic() + remaining,
                ),
                timeout=remaining,
            )
        except TimeoutError:
            logger.warning(
                "Academic ranking did not finish inside the rung's budget; recorded as error "
                "rather than empty",
                extra={"retrieval_source": self.kind.value},
            )
            return self._outcome(CapabilityState.ERROR, (), started)
        if not passages:
            return self._outcome(CapabilityState.EMPTY, (), started)
        return self._outcome(CapabilityState.OK, passages, started)

    def _outcome(
        self,
        state: CapabilityState,
        passages: tuple[Passage, ...],
        started: float,
        *,
        reason: NotCheckedReason | None = None,
    ) -> SourceOutcome:
        return SourceOutcome(
            source=self.kind,
            rung=0,
            state=state,
            passages=passages,
            not_checked_reason=reason,
            latency_ms=elapsed_ms(started, time.monotonic()),
        )

    def asks(self, provider: AcademicProvider) -> bool:
        """Whether a descent asks `provider`: it is available, and this deployment has not
        disabled it. What `available` and each fan-out filter by, and what a role reports as the
        provider's state (`EULEN_MODULAR_MONOLITH.md` §5.3)."""
        return provider.available() and provider.name not in self._disabled

    def _log_dispositions(self, harvest: _Harvest) -> None:
        """One line per turn, not seven — carrying what each provider did and how long it took.

        A fan-out that logged a line per provider would turn every grounded answer into seven
        log records, and the thing an operator actually needs — *which* provider stopped
        answering, *why*, and *how slowly it is answering before it does* — is one compact
        mapping per fact.

        **At INFO whether or not everything answered.** It was DEBUG for a clean fan-out, so a
        healthy stack cost nothing; but a provider's latency is the one signal that drifts
        while it is still answering, and a line that only exists once something has failed cannot
        show the drift that preceded the failure. One line per grounded academic turn is a small
        price for that, and it is the line `academic_call_ms` is read from.

        `academic_call_ms` is the provider's own answer time and `academic_wait_ms` is the time
        Eulen's pacing made it wait (`_ProviderOutcome`); a provider missing from either map never
        reached that phase. `academic_failures` names the exception class of each provider that
        failed, so a `429` reads differently from a rejected credential without opening a stack
        trace.
        """
        logger.info(
            "Academic fan-out complete",
            extra={
                "retrieval_source": self.kind.value,
                "academic_dispositions": {
                    outcome.source: outcome.disposition.value for outcome in harvest.outcomes
                },
                "academic_call_ms": {
                    outcome.source: outcome.call_ms
                    for outcome in harvest.outcomes
                    if outcome.call_ms is not None
                },
                "academic_wait_ms": {
                    outcome.source: outcome.wait_ms
                    for outcome in harvest.outcomes
                    if outcome.wait_ms is not None
                },
                "academic_attempts": {
                    outcome.source: outcome.attempts
                    for outcome in harvest.outcomes
                    if outcome.attempts > 1
                },
                "academic_failures": {
                    outcome.source: outcome.failure
                    for outcome in harvest.outcomes
                    if outcome.failure is not None
                },
                "academic_paced_out": [
                    outcome.source for outcome in harvest.outcomes if outcome.refusal is not None
                ],
                "academic_enrichment": {
                    provider: "delivered" if provider in harvest.delivered else "left_out"
                    for provider in harvest.consulted
                },
            },
        )

    async def _harvest(self, request: SourceRequest) -> _Harvest:
        """The planned providers, concurrently, each inside its own share of the budget.

        **The plan is the same whatever language the question is in, and it is narrowed by
        availability.** A question is planned on the English representation the router derived, so
        an Arabic question asks the same providers an English one does (`plans.select`); the one
        exception is an Arabic question with no English terms, which is asked the Arabic-native
        surface because the English indexes answer the raw Arabic question with a `404`, a `406`
        or an arbitrary slice of a 2.4-million-record subset
        (`eval/papers/free-stack-probes.json`).

        No `return_exceptions` here and no gather-level cancellation to lose results to:
        `_consult_one` cannot raise, so the gather always completes and always returns one
        outcome per provider. That is the whole of the salvage guarantee — a provider that
        hangs, errors or is refused costs its own results and nothing else (§10.1.1).

        The query is analysed once, here, and the identical `QueryPlan` goes to every provider.
        Each renders it into its own syntax; none of them re-derives it, which is what keeps the
        per-turn query budget a property of the turn rather than of whichever provider ran last.

        The course a turn is about is left out: OpenAlex is first asked for the works that hold
        every word, and no abstract holds a course's name in two languages and its code. A question
        that is nothing but asking has nothing to look for, and is not one the literature had no
        answer to.
        """
        usable = [provider for provider in self._providers if self.asks(provider)]
        if not usable:
            return _Harvest(candidates=(), outcomes=())

        plan = query.build(request.query, topic=request.hint, translated=request.translated_terms)
        policies = self._policies(request.language, usable, plan)
        if not policies:
            return _Harvest(candidates=(), outcomes=())

        by_name = {provider.name: provider for provider in usable}
        budget = request.deadline_seconds * _PROVIDER_SHARE
        started = time.monotonic()
        # Interactive turns only: enrichment's capacity is a handful of requests a second across the
        # fleet (Semantic Scholar's is one), the evidence is of turns a student waited on, and a
        # background sweep or a Deep Research batch has no use for a wait it was not measured under.
        units = (
            {}
            if request.background
            else plans.select_enrichment(
                request.language,
                available=frozenset(by_name),
                translated=bool(plan.translated),
                enabled=self._enrichment,
            )
        )
        # Started first and at once: an enrichment provider's clock is the baseline's, so its
        # time is spent beside the baseline's and not after it.
        tasks = {
            provider: asyncio.create_task(
                self._consult_unit(by_name[provider], plan, group, request, budget)
            )
            for provider, group in units.items()
        }
        try:
            results = await asyncio.gather(
                *(
                    self._consult_one(by_name[policy.provider], plan, policy, request, budget)
                    for policy in policies
                )
            )
            settled = await self._settle_enrichment(
                units, tasks, grace=min(self._grace, budget - (time.monotonic() - started))
            )
        finally:
            # A backstop that cancelled this harvest, or an error in the baseline's own gather, must
            # not leave a vendor call running with nobody to read it.
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)

        per_provider: dict[str, tuple[ExternalCandidate, ...]] = {}
        weights = {policy.source: policy.weight for policy in policies}
        outcomes: list[_ProviderOutcome] = []
        for policy, (candidates, outcome) in zip(policies, results, strict=True):
            per_provider[policy.source] = candidates
            outcomes.append(outcome)
        for unit in settled.values():
            for policy, candidates, outcome in unit.entries:
                outcomes.append(outcome)
                if unit.delivered:
                    per_provider[policy.source] = candidates
                    weights[policy.source] = policy.weight
        return _Harvest(
            candidates=fuse(per_provider, weights=weights),
            outcomes=tuple(outcomes),
            delivered=tuple(provider for provider, unit in settled.items() if unit.delivered),
            consulted=tuple(settled),
        )

    async def _consult_unit(
        self,
        provider: AcademicProvider,
        plan: query.QueryPlan,
        group: tuple[ProviderPlan, ...],
        request: SourceRequest,
        budget: float,
    ) -> _UnitResult:
        """One enrichment provider's consultations, together. Never raises but to be cancelled.

        Its English and Arabic consultations run at once, as a baseline provider's two do, and the
        unit is *delivered* only if every one of them answered: the evidence measured whole units,
        and a unit with one list missing is a page nobody graded.
        """
        results = await asyncio.gather(
            *(self._consult_one(provider, plan, policy, request, budget) for policy in group)
        )
        entries = tuple(
            (policy, candidates, outcome)
            for policy, (candidates, outcome) in zip(group, results, strict=True)
        )
        delivered = all(outcome.disposition is _Disposition.ANSWERED for _p, _c, outcome in entries)
        return _UnitResult(delivered=delivered, entries=entries)

    async def _settle_enrichment(
        self,
        units: dict[str, tuple[ProviderPlan, ...]],
        tasks: dict[str, asyncio.Task[_UnitResult]],
        *,
        grace: float,
    ) -> dict[str, _UnitResult]:
        """Wait up to `grace` for the enrichment still running, and abandon what is left.

        The baseline has finished when this is called, so `grace` is how much longer the turn is
        willing to wait for providers it can do without. A unit that finished by then is what it
        reported; one that did not is cancelled and recorded as abandoned, with none of its lists.
        """
        pending = {task for task in tasks.values() if not task.done()}
        if pending and grace > 0.0:
            await asyncio.wait(pending, timeout=grace)
        settled: dict[str, _UnitResult] = {}
        for provider, task in tasks.items():
            if task.done() and not task.cancelled():
                settled[provider] = task.result()
                continue
            task.cancel()
            settled[provider] = _UnitResult(
                delivered=False,
                entries=tuple(
                    (
                        policy,
                        (),
                        _ProviderOutcome(source=policy.source, disposition=_Disposition.ABANDONED),
                    )
                    for policy in units[provider]
                ),
            )
        return settled

    def _policies(
        self,
        language: str,
        usable: Sequence[AcademicProvider],
        plan: query.QueryPlan,
    ) -> tuple[ProviderPlan, ...]:
        """The plans this turn will act on, ordered by the plan table.

        A provider whose policy was not selected is *not consulted*, and its absence is not
        recorded as a failure: nothing was asked of it, which is `_Disposition`'s
        `NOT_CHECKED`/`RATE_LIMITED` distinction applied to routing rather than to pacing. The
        outcome list simply has no entry for it, and the log line reports who was asked. Nor is one
        asked in a language the question has no words in: that would be charged as a search.

        When that leaves the list empty, no provider was asked at all and the rung reports
        `not_checked`/`no_provider_selected` — an empty plan is not an empty literature.
        """
        selected = plans.select(
            language,
            available=frozenset(provider.name for provider in usable),
            translated=bool(plan.translated),
        )
        return tuple(
            policy
            for policy in selected
            if plan.members_for(policy.language, question_language=language)
        )

    async def _consult_one(
        self,
        provider: AcademicProvider,
        plan: query.QueryPlan,
        policy: ProviderPlan,
        request: SourceRequest,
        budget: float,
    ) -> tuple[tuple[ExternalCandidate, ...], _ProviderOutcome]:
        """One provider, salvaged whatever happens to it. Never raises.

        The three failure paths are deliberately distinguished, because they lead to three
        different things happening to the vendor on the *next* turn: `_ProviderTimeoutError` and a
        transport error count towards the failure threshold, while a `429` or a rejected
        credential cool the vendor down at once — and the pacing context manager has already
        done that by the time the exception arrives here.
        """
        timing = _Timing()
        try:
            return await self._fetch(provider, plan, policy, request, budget, timing)
        except _ProviderTimeoutError:
            return (), _ProviderOutcome(
                source=policy.source,
                disposition=_Disposition.TIMED_OUT,
                wait_ms=timing.wait_ms,
                call_ms=timing.call_ms,
                attempts=max(1, timing.attempts),
            )
        except Exception as error:
            logger.info(
                "An academic provider failed; the rung continues without it",
                exc_info=True,
                extra={"academic_provider": provider.name},
            )
            return (), _ProviderOutcome(
                source=policy.source,
                disposition=_Disposition.FAILED,
                wait_ms=timing.wait_ms,
                call_ms=timing.call_ms,
                attempts=max(1, timing.attempts),
                failure=type(error).__name__,
            )

    async def _fetch(
        self,
        provider: AcademicProvider,
        plan: query.QueryPlan,
        policy: ProviderPlan,
        request: SourceRequest,
        budget: float,
        timing: _Timing | None = None,
    ) -> tuple[tuple[ExternalCandidate, ...], _ProviderOutcome]:
        """Consult one provider, trying again after a rate limit that states no wait.

        **A retry is a new reservation, never a second request under the first.** Each attempt
        passes the pacing gate on its own, so a retried provider spends the fleet's cumulative rate
        exactly as a first try does (Semantic Scholar's is "1 RPS on all endpoints"), and a gate
        that refuses the retry — another turn took the token — ends the consultation with the
        error that caused it, not with `paced_out`: the vendor *was* asked, and said no.

        Only a `ProviderRateLimitedError` with **no** `Retry-After` is retried, and only while the
        policy allows another attempt and the provider's share still has room for the wait and the
        call. A vendor that states how long to leave it alone is obeyed (the pacer has already
        cooled it down for that long), and every other failure — a rejected key, a timeout, a
        transport error — ends the consultation as it always did.
        """
        timing = timing if timing is not None else _Timing()
        started = time.monotonic()
        authenticated = provider.name in self._authenticated
        refused: ProviderRateLimitedError | None = None
        for attempt in range(1, policy.attempts + 1):
            timing.attempts = attempt
            remaining = budget - (time.monotonic() - started)
            try:
                candidates, outcome = await self._attempt(
                    provider, plan, policy, request, remaining, timing
                )
            except ProviderRateLimitedError as error:
                if attempt == policy.attempts or error.retry_after is not None:
                    raise
                delay = self._pacer.policy(provider.name).retry_delay_seconds(
                    authenticated=authenticated
                )
                if budget - (time.monotonic() - started) <= delay:
                    raise
                timing.wait_ms = (timing.wait_ms or 0) + int(delay * 1000)
                await asyncio.sleep(delay)
                refused = error
                continue
            if refused is not None and outcome.disposition is _Disposition.PACED_OUT:
                raise refused
            return candidates, replace(outcome, attempts=attempt)
        raise AssertionError("a plan allows at least one attempt")  # pragma: no cover

    async def _attempt(
        self,
        provider: AcademicProvider,
        plan: query.QueryPlan,
        policy: ProviderPlan,
        request: SourceRequest,
        budget: float,
        timing: _Timing,
    ) -> tuple[tuple[ExternalCandidate, ...], _ProviderOutcome]:
        """One pass through the gate and, if admitted, one call."""
        started = time.monotonic()
        clearance = await self._clearance(provider.name, request)
        if not clearance.allowed:
            return (), _ProviderOutcome(
                source=policy.source,
                disposition=_Disposition.PACED_OUT,
                refusal=PacingRefusal.COST_CEILING,
            )
        try:
            async with self._pacer.reserve(
                provider.name,
                timeout_seconds=budget,
                background=request.background,
                authenticated=provider.name in self._authenticated,
                unanswered=request.unanswered,
            ) as decision:
                timing.wait_ms = (timing.wait_ms or 0) + elapsed_ms(started, time.monotonic())
                if not decision.allowed:
                    await conclude_vendor(self._credits, request, clearance, billed=False)
                    return (), _ProviderOutcome(
                        source=policy.source,
                        disposition=_Disposition.PACED_OUT,
                        wait_ms=timing.wait_ms,
                        refusal=decision.refusal,
                    )
                called = time.monotonic()
                try:
                    found = await asyncio.wait_for(
                        provider.search(
                            plan,
                            policy=policy,
                            language=request.language,
                            limit=self._candidate_limit,
                            timeout=budget,
                        ),
                        timeout=budget,
                    )
                except TimeoutError as error:
                    # Converted inside the context manager so it is classified as Eulen's own
                    # failure rather than as a cancellation, which would neither count towards
                    # the threshold nor clear it.
                    raise _ProviderTimeoutError(provider.name, budget) from error
                finally:
                    # Closed before the spend write below, so `call_ms` is the vendor's time and
                    # nothing of Eulen's — and set on the exception paths too, because a provider
                    # that took four seconds to fail is a slow vendor as much as one that answered.
                    timing.call_ms = (timing.call_ms or 0) + elapsed_ms(called, time.monotonic())
                await self._record_vendor_call(provider.name, request, clearance=clearance)
                return candidates_in(found), _ProviderOutcome(
                    source=policy.source,
                    disposition=_Disposition.ANSWERED,
                    wait_ms=timing.wait_ms,
                    call_ms=timing.call_ms,
                    reported=tuple(each for each in found if isinstance(each, CredibilitySignals)),
                )
        except BaseException as failure:
            # A vendor that refused a call did not bill it. Anything else, including a call
            # abandoned mid-flight, may have been, and the student's ceiling is not told otherwise.
            await asyncio.shield(
                conclude_vendor(
                    self._credits,
                    request,
                    clearance,
                    billed=not isinstance(failure, ProviderRateLimitedError),
                )
            )
            raise

    async def _clearance(self, provider_name: str, request: SourceRequest) -> CallClearance:
        """Whether this provider's call may leave: one it bills for is checked first (§32.108)."""
        vendor = billed_as(provider_name)
        if vendor is None:
            return CallClearance(allowed=True)
        return await clear_vendor(
            self._credits, request, vendor=vendor, units=1, at=datetime.now(UTC)
        )

    async def _record_vendor_call(
        self,
        provider_name: str,
        request: SourceRequest,
        *,
        units: int = 1,
        clearance: CallClearance | None = None,
    ) -> None:
        """File a vendor's invoice line for a call that reached it (§18.9 Groups C, F).

        **Only a call that returned.** A paced-out call never left Eulen and a timed-out one
        cannot be known to have been billed; both are already counted as their own
        dispositions, and inventing spend for them would put a guess into the one register
        whose whole purpose is that it is measured. The understatement is bounded by the
        timeout count the harvest already reports beside it.

        **Charged to the action that caused it, at the catalogued price** (§18.6). A turn or
        Deep Research run pays exactly what its OpenAlex searches cost; a call with no
        student action behind it — a background sweep, the evaluation harness — is recorded
        as Eulen's (`eulen.knowledge.charging`).

        A provider that bills nothing — arXiv, Crossref, DOAJ, PubMed, Springer — resolves to
        no vendor and writes no row, so the register stays a list of things that cost money.
        """
        vendor = billed_as(provider_name)
        if vendor is None:
            return
        await charge_vendor(
            self._credits,
            request,
            vendor=vendor,
            units=units,
            at=datetime.now(UTC),
            step_key=uuid.uuid4().hex,
            clearance=clearance,
        )

    async def _rank(
        self,
        request: SourceRequest,
        candidates: Sequence[ExternalCandidate],
        *,
        reported: Sequence[CredibilitySignals] = (),
        deadline: float | None = None,
    ) -> tuple[Passage, ...]:
        """Steps 3 through 7 of this module's docstring — `candidate_ranking.rank`, which
        is where they now live, shared with rung 4 (§33.1 item 6).

        This wrapper exists only to supply the collaborators `candidate_ranking.rank` needs
        as this rung's own fields, and `self.kind.disclosure` as the one disclosure string
        every candidate here shares — rung 3 has never had rung 4's abstract-versus-passage
        distinction, so no candidate here arrives with its own. A preprint is the exception
        the shared stage makes (`preprints`), not something this rung sets.
        """
        return await candidate_ranking.rank(
            database=self._database,
            store=self._store,
            reranker=self._reranker,
            resolver=self._resolver,
            candidates=candidates,
            retractions=reported,
            query=request.query,
            wanted=request.wanted,
            met=request.papers,
            saved_by=request.library_of,
            disclosure=self.kind.disclosure,
            english_configuration=self._english,
            arabic_configuration=self._arabic,
            rerank_ceiling=self._ceiling_for(request.language),
            charge=charger(self._credits, request),
            preprints=self._preprints,
            deadline=deadline,
        )

    def _ceiling_for(self, language: str) -> int:
        """How many passages the reranker is given: Arabic's own if one is set, else the shared one.

        Per language because the evidence is (`FREE_STACK_ENRICHMENT_PREREGISTRATION.md` §7): a
        deeper shortlist helped Arabic questions and not English ones, and a setting that cannot say
        so would have to be wrong for one of them.
        """
        if self._arabic_rerank_ceiling is not None and primary(language) == "ar":
            return self._arabic_rerank_ceiling
        return self._rerank_ceiling


__all__ = ["AcademicSource"]
