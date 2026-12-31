"""Best-effort enrichment above the baseline (`FREE_STACK_ENRICHMENT_PREREGISTRATION.md` §4).

The guarantee under test is one sentence: **whatever happens to an enrichment provider, the
baseline's page is the page.** Every way an enrichment unit can fail to contribute — it errors, it
is refused, it answers one language and fails the other, it is too slow, it never answers — is run
against the real `AcademicSource._harvest` and its result compared, candidate for candidate and
score for score, with a harvest that never consulted the unit.

The fan-out is the real one; the providers are scripted (`test_hierarchy.StubProvider`) and the gate
is a double that fails open, so what is measured is the rung's own bookkeeping and timing.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import pytest

from config import Environment, load_settings
from eulen.data.redis import RedisConnection
from eulen.knowledge.external import plans
from eulen.knowledge.external.academic import AcademicSource, _Disposition
from eulen.knowledge.external.credibility import CredibilitySignals
from eulen.knowledge.external.language import LanguageResolver
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.pacing import (
    POLICIES,
    PacingDecision,
    PacingRefusal,
    ProviderPacer,
)
from eulen.knowledge.external.plans import ProviderPlan
from eulen.knowledge.external.providers import ProviderRateLimitedError
from eulen.knowledge.external.query import QueryPlan
from eulen.knowledge.rerank import NoReranker
from tests.eulen.knowledge.external.conftest import RecordingCredits
from tests.eulen.knowledge.external.test_hierarchy import StubProvider, candidate, request

BASELINE_SOURCES = {"openalex-en", "crossref-en", "openalex-ar"}
ENGLISH_TERMS = ("intervention", "recovery")


def baseline_providers() -> list[StubProvider]:
    return [
        StubProvider("openalex", candidates=(candidate("10.1/a", "Alpha", "alpha " * 30),)),
        StubProvider("crossref", candidates=(candidate("10.1/b", "Beta", "beta " * 30),)),
    ]


def enrichment_provider(
    name: str,
    doi: str,
    *,
    delay: float = 0.0,
    fails: bool = False,
    after: asyncio.Event | None = None,
) -> SlowStub:
    return SlowStub(
        name,
        candidates=(candidate(doi, f"From {name}", f"{name} " * 30),),
        delay=delay,
        fails=fails,
        after=after,
    )


@dataclass
class SlowStub(StubProvider):
    """A scripted provider that takes `delay` seconds, and notes being cancelled."""

    delay: float = 0.0
    cancelled: list[str] = field(default_factory=list)
    rate_limited_in: frozenset[str] = frozenset()
    """The languages it answers with a `429` that states no wait."""
    after: asyncio.Event | None = None
    """When given, its `delay` starts only once this is set, so it is timed from another stub."""
    answered: asyncio.Event | None = None
    """Set the moment it has answered, for a stub timed from it."""

    async def search(
        self,
        plan: QueryPlan,
        *,
        policy: ProviderPlan,
        language: str,
        limit: int,
        timeout: float,
    ) -> tuple[ExternalCandidate | CredibilitySignals, ...]:
        try:
            if self.after is not None:
                await self.after.wait()
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled.append(policy.language)
            raise
        if policy.language in self.rate_limited_in:
            raise ProviderRateLimitedError(self.provider_name, status=429, retry_after=None)
        found = await super().search(
            plan, policy=policy, language=language, limit=limit, timeout=timeout
        )
        if self.answered is not None:
            self.answered.set()
        return found


class RefusingGate:
    """The pacing gate refusing the named vendors, and recording what reached it from inside."""

    def __init__(self, *refused: str) -> None:
        self._refused = frozenset(refused)
        self.interrupted: list[str] = []

    def reserve(self, vendor: str, **_kwargs: object) -> object:
        allowed = vendor not in self._refused

        @asynccontextmanager
        async def _gate() -> AsyncIterator[PacingDecision]:
            try:
                yield PacingDecision(
                    allowed=allowed, refusal=None if allowed else PacingRefusal.RATE
                )
            except asyncio.CancelledError:
                self.interrupted.append(vendor)
                raise

        return _gate()


def real_pacer() -> ProviderPacer:
    """The production policy table over a broker that is not configured, so the gate fails open: the
    providers here carry their real rows (`retry_delay_seconds` is Semantic Scholar's own)."""
    settings = load_settings(Environment.TEST).model_copy(update={"redis_url": None})
    return ProviderPacer(RedisConnection(settings), policies=dict(POLICIES))


def rung(
    *providers: StubProvider,
    enrichment: frozenset[str] = frozenset(),
    grace: float = 0.0,
    pacer: object | None = None,
    arabic_ceiling: int | None = None,
) -> AcademicSource:
    return AcademicSource(
        providers=list(providers),
        pacer=pacer if pacer is not None else real_pacer(),  # type: ignore[arg-type]
        database=object(),  # type: ignore[arg-type]
        metering=RecordingCredits().as_service(),
        reranker=NoReranker(),
        resolver=LanguageResolver(arabic_ratio=0.25),
        english_configuration="english",
        arabic_configuration="arabic",
        candidate_limit=20,
        rerank_ceiling=40,
        authenticated=frozenset({"semanticscholar", "core"}),
        arabic_rerank_ceiling=arabic_ceiling,
        enrichment=enrichment,
        enrichment_grace_seconds=grace,
    )


def arabic() -> object:
    return request(
        language="ar", query="هل يحسن التدخل معدلات التعافي", translated_terms=ENGLISH_TERMS
    )


async def baseline_only(language: str = "en") -> object:
    asked = request() if language == "en" else arabic()
    return await rung(*baseline_providers())._harvest(asked)  # type: ignore[arg-type]


# ----------------------------------------------------------------------- the plan ---

CORE_AND_S2 = frozenset({"core", "semanticscholar"})


def test_no_provider_is_enrichment_until_the_deployment_names_it() -> None:
    chosen = plans.select_enrichment(
        "ar", available=CORE_AND_S2, translated=True, enabled=frozenset()
    )

    assert chosen == {}


def test_an_english_question_asks_each_unit_in_english_only() -> None:
    chosen = plans.select_enrichment(
        "en", available=CORE_AND_S2, translated=True, enabled=CORE_AND_S2
    )

    assert {provider: [p.language for p in group] for provider, group in chosen.items()} == {
        "core": ["en"],
        "semanticscholar": ["en"],
    }


def test_an_arabic_question_asks_each_unit_in_english_and_in_arabic() -> None:
    chosen = plans.select_enrichment(
        "ar", available=CORE_AND_S2, translated=True, enabled=CORE_AND_S2
    )

    assert {provider: [p.language for p in group] for provider, group in chosen.items()} == {
        "core": ["en", "ar"],
        "semanticscholar": ["en", "ar"],
    }


def test_an_arabic_question_with_no_english_terms_is_asked_each_unit_in_arabic_alone() -> None:
    """The baseline's own rule: an English index is not asked the raw Arabic question."""
    chosen = plans.select_enrichment(
        "ar", available=CORE_AND_S2, translated=False, enabled=CORE_AND_S2
    )

    assert {provider: [p.language for p in group] for provider, group in chosen.items()} == {
        "core": ["ar"],
        "semanticscholar": ["ar"],
    }


@pytest.mark.parametrize("language", ["fr", "tr", "", "de-CH"])
def test_another_language_is_enriched_like_english(language: str) -> None:
    for translated in (True, False):
        chosen = plans.select_enrichment(
            language, available=CORE_AND_S2, translated=translated, enabled=CORE_AND_S2
        )
        assert {p.language for group in chosen.values() for p in group} == {"en"}


def test_a_provider_the_deployment_cannot_call_or_did_not_name_is_absent() -> None:
    chosen = plans.select_enrichment(
        "en", available=frozenset({"core"}), translated=True, enabled=CORE_AND_S2
    )
    assert set(chosen) == {"core"}

    only = plans.select_enrichment(
        "en", available=CORE_AND_S2, translated=True, enabled=frozenset({"semanticscholar"})
    )
    assert set(only) == {"semanticscholar"}


def test_the_enrichment_table_is_what_the_campaign_asked() -> None:
    """The evidence is of these entries; a different rung ladder or attempt count here would be a
    configuration nobody measured."""
    from tools import free_stack_v2 as campaign

    asked = {
        (policy.provider, policy.language, policy.rungs, policy.max_calls, policy.attempts)
        for policies in campaign.ADDED_ARM_POLICIES.values()
        for policy in policies
    }
    named = {
        (policy.provider, policy.language, policy.rungs, policy.max_calls, policy.attempts)
        for policy in plans.ENRICHMENT
    }

    assert named == asked


# --------------------------------------------------------- an unnamed provider is unasked ---


async def test_a_provider_the_deployment_did_not_name_is_never_consulted() -> None:
    core = enrichment_provider("core", "10.9/core")
    source = rung(*baseline_providers(), core)

    harvest = await source._harvest(request())

    assert core.calls == []
    assert harvest.consulted == ()
    assert {outcome.source for outcome in harvest.outcomes} == {"openalex-en", "crossref-en"}


async def test_a_background_request_is_never_asked_for_enrichment() -> None:
    """Enrichment's capacity is a few requests a second across the fleet and the evidence is of
    turns a student waited on: a sweep or a Deep Research batch does not spend it."""
    core = enrichment_provider("core", "10.9/core")
    source = rung(*baseline_providers(), core, enrichment=frozenset({"core"}), grace=0.5)

    harvest = await source._harvest(request(background=True))

    assert core.calls == []
    assert harvest.consulted == ()


# ------------------------------------------------------------- delivery and fusion ---


async def test_an_enrichment_unit_that_answers_inside_the_grace_is_fused_in() -> None:
    core = enrichment_provider("core", "10.9/core")
    source = rung(*baseline_providers(), core, enrichment=frozenset({"core"}), grace=0.5)

    harvest = await source._harvest(request())

    keys = {candidate_.canonical_id for candidate_ in harvest.candidates}
    assert "doi:10.9/core" in keys
    assert harvest.delivered == ("core",)
    assert harvest.consulted == ("core",)
    assert {outcome.source for outcome in harvest.outcomes} == {
        "openalex-en",
        "crossref-en",
        "core-en",
    }


async def test_an_arabic_question_fuses_both_lists_of_a_delivered_unit() -> None:
    core = enrichment_provider("core", "10.9/core")
    source = rung(*baseline_providers(), core, enrichment=frozenset({"core"}), grace=0.5)

    harvest = await source._harvest(arabic())  # type: ignore[arg-type]

    assert core.asked_in.count("en") == 1 and core.asked_in.count("ar") == 1
    assert harvest.delivered == ("core",)
    assert {o.source for o in harvest.outcomes if o.source.startswith("core")} == {
        "core-en",
        "core-ar",
    }


# ------------------------------------- whatever enrichment does, the baseline is the page ---


async def assert_the_page_is_the_baselines(source: AcademicSource, language: str = "en") -> None:
    asked = request() if language == "en" else arabic()
    harvest = await source._harvest(asked)  # type: ignore[arg-type]
    reference = await baseline_only(language)

    assert harvest.candidates == reference.candidates  # type: ignore[attr-defined]
    assert harvest.delivered == ()
    assert not harvest.all_failed


@pytest.mark.parametrize("language", ["en", "ar"])
async def test_an_enrichment_provider_that_errors_leaves_the_baselines_page(language: str) -> None:
    core = enrichment_provider("core", "10.9/core", fails=True)
    source = rung(*baseline_providers(), core, enrichment=frozenset({"core"}), grace=0.5)

    await assert_the_page_is_the_baselines(source, language)


@pytest.mark.parametrize("language", ["en", "ar"])
async def test_an_enrichment_provider_the_gate_refuses_leaves_the_baselines_page(
    language: str,
) -> None:
    core = enrichment_provider("core", "10.9/core")
    providers = [*baseline_providers(), core]
    source = rung(*providers, enrichment=frozenset({"core"}), grace=0.5, pacer=RefusingGate("core"))

    await assert_the_page_is_the_baselines(source, language)
    assert core.calls == []


@pytest.mark.parametrize("language", ["en", "ar"])
async def test_an_enrichment_provider_that_is_throttled_leaves_the_baselines_page(
    language: str,
) -> None:
    """A single-attempt provider's `429` is a failure of that unit, and only of that unit."""
    core = enrichment_provider("core", "10.9/core")
    core.rate_limited_in = frozenset({"en", "ar"})
    source = rung(*baseline_providers(), core, enrichment=frozenset({"core"}), grace=0.5)

    await assert_the_page_is_the_baselines(source, language)
    harvest = await source._harvest(request() if language == "en" else arabic())  # type: ignore[arg-type]
    assert {o.disposition for o in harvest.outcomes if o.source.startswith("core")} == {
        _Disposition.FAILED
    }


async def test_a_semantic_scholar_that_keeps_refusing_is_left_out_after_the_grace() -> None:
    """Its plan allows three tries, each after the pacing interval: the second try does not fit a
    grace of half a second, so the unit is abandoned and the baseline's page is the page."""
    semantic = enrichment_provider("semanticscholar", "10.9/s2")
    semantic.rate_limited_in = frozenset({"en"})
    source = rung(
        *baseline_providers(), semantic, enrichment=frozenset({"semanticscholar"}), grace=0.3
    )

    harvest = await source._harvest(request())
    reference = await baseline_only("en")

    assert harvest.candidates == reference.candidates  # type: ignore[attr-defined]
    assert harvest.delivered == ()
    entry = next(o for o in harvest.outcomes if o.source == "semanticscholar-en")
    assert entry.disposition is _Disposition.ABANDONED


async def test_a_unit_with_one_language_missing_contributes_none_of_its_lists() -> None:
    """All or nothing: the evidence measured whole units, and the English list alone would be a
    page nobody graded."""
    core = enrichment_provider("core", "10.9/core")
    core.rate_limited_in = frozenset({"ar"})
    source = rung(*baseline_providers(), core, enrichment=frozenset({"core"}), grace=0.5)

    harvest = await source._harvest(arabic())  # type: ignore[arg-type]
    reference = await baseline_only("ar")

    assert harvest.candidates == reference.candidates  # type: ignore[attr-defined]
    assert harvest.delivered == ()
    assert harvest.consulted == ("core",)
    dispositions = {
        o.source: o.disposition for o in harvest.outcomes if o.source.startswith("core")
    }
    assert dispositions == {"core-en": _Disposition.ANSWERED, "core-ar": _Disposition.FAILED}


@pytest.mark.parametrize("language", ["en", "ar"])
async def test_an_enrichment_provider_that_is_too_slow_is_abandoned_and_the_page_is_the_baselines(
    language: str,
) -> None:
    core = enrichment_provider("core", "10.9/core", delay=30.0)
    source = rung(*baseline_providers(), core, enrichment=frozenset({"core"}), grace=0.05)

    started = time.monotonic()
    await assert_the_page_is_the_baselines(source, language)

    assert time.monotonic() - started < 2.0, "the turn waited for the enrichment provider"
    assert sorted(core.cancelled) == sorted(["en"] if language == "en" else ["en", "ar"]), (
        "the abandoned call was cancelled, not left running"
    )


async def test_an_abandoned_unit_is_recorded_as_such_and_is_not_a_failure() -> None:
    core = enrichment_provider("core", "10.9/core", delay=30.0)
    gate = RefusingGate()
    source = rung(
        *baseline_providers(), core, enrichment=frozenset({"core"}), grace=0.05, pacer=gate
    )

    harvest = await source._harvest(request())

    entry = next(o for o in harvest.outcomes if o.source == "core-en")
    assert entry.disposition is _Disposition.ABANDONED
    assert harvest.failed == 0
    assert gate.interrupted == ["core"], (
        "the gate saw a cancellation, which it never reads as failure"
    )


async def test_the_grace_is_waited_after_the_baseline_not_before_it() -> None:
    """The baseline takes 0.2 s. A unit that answers 0.05 s after it is delivered with a grace of
    0.15 s — shorter than the baseline, so it can only have been waited for after the baseline —
    and one that answers 0.5 s after it is abandoned when a grace of 0.02 s runs out.

    Each unit is timed from the baseline's answer rather than from the start of the turn, and each
    margin is wide: two clocks set 0.05 s apart lost that race on a loaded machine, where the
    baseline itself answered late."""

    def baseline(answered: asyncio.Event) -> list[StubProvider]:
        return [
            SlowStub(
                "openalex",
                candidates=(candidate("10.1/a", "Alpha", "alpha " * 30),),
                delay=0.2,
                answered=answered,
            ),
            SlowStub(
                "crossref",
                candidates=(candidate("10.1/b", "Beta", "beta " * 30),),
                delay=0.2,
                answered=answered,
            ),
        ]

    first, second = asyncio.Event(), asyncio.Event()
    behind = enrichment_provider("core", "10.9/core", delay=0.05, after=first)
    far_behind = enrichment_provider("core", "10.9/core", delay=0.5, after=second)

    generous = await rung(
        *baseline(first), behind, enrichment=frozenset({"core"}), grace=0.15
    )._harvest(request())
    stingy = await rung(
        *baseline(second), far_behind, enrichment=frozenset({"core"}), grace=0.02
    )._harvest(request())

    assert generous.delivered == ("core",)
    assert stingy.delivered == ()


async def test_a_zero_grace_waits_for_no_one_but_keeps_what_has_already_arrived() -> None:
    baseline = [
        SlowStub("openalex", candidates=(candidate("10.1/a", "Alpha", "alpha " * 30),), delay=0.1),
        SlowStub("crossref", candidates=(candidate("10.1/b", "Beta", "beta " * 30),), delay=0.1),
    ]
    quick = enrichment_provider("core", "10.9/core")
    slow = enrichment_provider("semanticscholar", "10.9/s2", delay=30.0)
    source = rung(*baseline, quick, slow, enrichment=CORE_AND_S2, grace=0.0)

    started = time.monotonic()
    harvest = await source._harvest(request())

    assert time.monotonic() - started < 2.0
    assert harvest.delivered == ("core",)
    assert harvest.consulted == ("core", "semanticscholar")


# --------------------------------------- the rung's verdict does not read enrichment wrongly ---


async def test_an_abandoned_unit_does_not_make_an_all_failed_baseline_look_empty() -> None:
    failing = [
        StubProvider("openalex", fails=True),
        StubProvider("crossref", fails=True),
    ]
    core = enrichment_provider("core", "10.9/core", delay=30.0)
    source = rung(*failing, core, enrichment=frozenset({"core"}), grace=0.05)

    harvest = await source._harvest(request())

    assert harvest.all_failed
    assert harvest.candidates == ()


async def test_enrichment_that_answers_over_a_failed_baseline_still_gives_the_rung_a_page() -> None:
    failing = [
        StubProvider("openalex", fails=True),
        StubProvider("crossref", fails=True),
    ]
    core = enrichment_provider("core", "10.9/core")
    source = rung(*failing, core, enrichment=frozenset({"core"}), grace=0.5)

    harvest = await source._harvest(request())

    assert not harvest.all_failed
    assert {c.canonical_id for c in harvest.candidates} == {"doi:10.9/core"}


async def test_enrichment_is_never_the_plan_by_itself() -> None:
    """With no baseline provider the rung plans nothing, whatever enrichment is named."""
    core = enrichment_provider("core", "10.9/core")
    source = rung(core, enrichment=frozenset({"core"}), grace=0.5)

    harvest = await source._harvest(request())

    assert harvest.outcomes == ()
    assert core.calls == []


# ---------------------------------------------------- nothing outlives a cancelled turn ---


async def test_a_cancelled_harvest_cancels_the_enrichment_it_started() -> None:
    core = enrichment_provider("core", "10.9/core", delay=30.0)
    slow = [
        SlowStub("openalex", candidates=(), delay=30.0),
        SlowStub("crossref", candidates=(), delay=30.0),
    ]
    source = rung(*slow, core, enrichment=frozenset({"core"}), grace=1.0)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(source._harvest(request()), timeout=0.1)
    await asyncio.sleep(0)

    assert core.cancelled == ["en"]


# ----------------------------------------------------------------- the depth per language ---


def test_the_rerank_ceiling_is_arabics_own_where_one_is_set() -> None:
    source = rung(*baseline_providers(), arabic_ceiling=80)

    assert source._ceiling_for("ar") == 80
    assert source._ceiling_for("ar-JO") == 80
    assert source._ceiling_for("en") == 40
    assert source._ceiling_for("fr") == 40


def test_the_rerank_ceiling_is_one_number_where_arabic_has_none() -> None:
    source = rung(*baseline_providers())

    assert source._ceiling_for("ar") == 40
    assert source._ceiling_for("en") == 40
