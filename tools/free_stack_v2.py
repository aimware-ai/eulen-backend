"""The free academic stack's v2 campaign: gate, discover, pool, grade (C4).

```
uv run --env-file .env python -m tools.free_stack_v2 gate     --network <label>
uv run --env-file .env python -m tools.free_stack_v2 discover --split heldout --network <label>
uv run --env-file .env python -m tools.free_stack_v2 pool     --split heldout
uv run --env-file .env python -m tools.free_stack_v2 grade    --split heldout
```

Then `tools.free_stack_router` (which must run *before* `discover`, because the `after` arm asks
what production asks), `tools.free_stack_rank`, and `tools.free_stack_report`.

**What `discover` does differently from the tuning campaign, and why each difference is there.**

- *The `after` arm is the production request.* The router's own decision — the detected language,
  the English terms, the scope hint — is what plans the query (`eulen/chat/turn.py`'s `ground`), and
  providers are asked at `retrieval_candidate_limit`, not at ten. The tuning arm passed no terms and
  asked for ten; a held-out number about an arm production does not run would confirm nothing about
  production.
- *Providers outside the production plan are asked too, and marked `extra`.* Whether PubMed belongs
  in the English plan, and whether the three providers removed from the Arabic plan belong there,
  are decisions of the tuning set. Confirming them needs the providers' answers, so they are
  recorded beside the plan's — and never consulted by the production replay.
- *Every call is observed* (`tools.free_stack_trace`): a refusal is a `rate_limited` cell with the
  vendor's status and `Retry-After`, not an empty list; time is split into the pacer's wait and the
  vendor's answer; the HTTP underneath is recorded without its query string.
- *A refused provider is waited for within a bound and then left alone.* Three refusals in a row
  open a circuit, and the sweep moves on; `--retry-unmeasured` later re-asks only the cells that
  are missing. There is no other route to a number for a provider that will not answer.
- *The `before` arm is the tuning campaign's own function* (`free_stack_retrieval.discover_before`),
  run under an HTTP capture: it swallows a non-200 into an empty list, so its outcome is read from
  the exchanges instead. Its legacy request shapes are pre-registered and unchanged.

**Pacing is the deployment's.** Rates come from `pacing.POLICIES`, and the two arms share one pacer
per provider, so the campaign's combined request rate to arXiv is one per three seconds — not one
per three seconds per arm, which is how the tuning campaign came to be refused by it.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import random
from collections import Counter
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.events.activity import Activity
from eulen.knowledge import routing
from eulen.knowledge.external import query
from eulen.knowledge.external.language import (
    MINIMUM_SAMPLE_LETTERS,
    LanguageResolver,
    letter_count,
    primary,
    script_ratio,
)
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.plans import ProviderPlan
from eulen.knowledge.external.providers import AcademicProvider
from eulen.knowledge.runtime import authenticated_providers, build_academic_providers
from tools import clients
from tools import free_stack_data as data
from tools import free_stack_explore as explore
from tools import free_stack_lattice as lattice
from tools import free_stack_plans_v1 as plans
from tools import free_stack_provenance as provenance
from tools import free_stack_split as split
from tools import free_stack_trace as trace
from tools.free_stack_retrieval import discover_before, key_of
from tools.paper_retrieval_comparison import (
    GRADE_BATCH,
    GRADE_PROMPT,
    Limiter,
    Work,
    grade_batch,
    grading_text,
)
from tools.spend import recorder as spend_recorder

SEED: Final = 20260930
"""Seeds the grading shuffle, so a resumed run grades in the order a fresh one would have."""

TIMEOUT: Final = 30.0
"""Seconds one provider call may take — the harness's, longer than the rung's share, because a
measurement wants the vendor's answer and not Eulen's patience."""

CANARY: Final = {"en": "photosynthesis", "ar": "البناء الضوئي"}
"""The reachability gate's question, per language: common, unambiguous, and answered by every
provider that indexes the language."""

ENGLISH_EXTRAS: Final = ("pubmed",)
ARABIC_EXTRAS: Final = ("pubmed", "springer", "arxiv")
"""The providers a plan does not consult that the campaign asks anyway, per query language."""

COMPLETION_LIMIT: Final = 10
"""How many pairs short of a complete pool a query may be for `needed_pairs` to finish it."""

ENGLISH_ARM_POLICIES: Final[tuple[ProviderPlan, ...]] = (
    ProviderPlan("openalex", "en", 1.0, ("strict", "broad"), max_calls=2),
    ProviderPlan("doaj", "en", 1.0, ("strict", "broad"), max_calls=2),
)
"""What the `english` arm asks of an Arabic question, frozen here rather than read from `plans`.

The plan tables are about to change on the strength of this arm's evidence, and an arm whose
definition moved with them could not be reproduced. These are the English plan's own OpenAlex and
DOAJ entries as they stood when the arm was designed
(`FREE_STACK_LANGUAGE_AGNOSTIC_PREREGISTRATION.md` §4)."""


ADDED_ARM_POLICIES: Final[Mapping[str, tuple[ProviderPlan, ...]]] = {
    "added-en": (
        ProviderPlan("core", "en", 1.0, ("strict", "broad"), max_calls=2),
        ProviderPlan("semanticscholar", "en", 1.0, ("relaxed", "strict"), attempts=3),
    ),
    "added-ar": (
        ProviderPlan("core", "ar", 1.0, ("strict", "broad"), max_calls=2),
        ProviderPlan("semanticscholar", "ar", 1.0, ("relaxed", "strict"), attempts=3),
    ),
}
"""What the `added-en` and `added-ar` arms ask of CORE and Semantic Scholar, frozen here rather
than read from `plans.ENRICHMENT`: the plan tables change on the strength of this arm's evidence,
and an arm whose definition moved with them could not be reproduced."""

SEMANTIC_SCHOLAR_RETRY: Final = trace.Retry(
    rate_limited_attempts=6,
    transient_attempts=2,
    max_wait_seconds=120.0,
    backoff_seconds=(1.1, 1.1, 10.0, 30.0, 90.0),
)
"""How the campaign retries Semantic Scholar's gateway refusals.

The first two retries are production's (`ProviderPlan.attempts` is 3, spaced by the pacing
interval, 1.1 s), so whether a cell was answered *within production's policy* can be read from its
first three attempts. The later ones (10, 30 and 90 s) are not production's: they exist so a list
is obtained whenever the vendor will eventually give one, because the *quality* of what Semantic
Scholar returns is measured apart from whether production would have been able to ask in time."""


def retry_for(campaign: Campaign, provider: str) -> trace.Retry:
    """The retry policy for `provider`: its own where it has one, else the campaign's.

    A campaign given a non-default policy (a test's fast one) keeps it for every provider.
    """
    if provider == "semanticscholar" and campaign.retry is trace.DEFAULT_RETRY:
        return SEMANTIC_SCHOLAR_RETRY
    return campaign.retry


@dataclass(frozen=True, slots=True)
class Decision:
    """The router's classification of one query, as production would have received it."""

    query_id: str
    language: str
    """The language the query was written in, from the authored set."""

    detected: str | None
    hint: str | None
    terms: tuple[str, ...]
    phrases: tuple[str, ...]
    needs_retrieval: bool

    @property
    def translated(self) -> tuple[str, ...]:
        """The terms `eulen/chat/turn.py` hands retrieval: phrases first, then terms."""
        return (*self.phrases, *self.terms)

    @property
    def asked_language(self) -> str:
        """The language retrieval plans by: the router's detection, else the query's own."""
        return self.detected or self.language


def load_decisions(split_: data.Split) -> dict[str, Decision]:
    """The router's recorded decisions, one per query."""
    decisions: dict[str, Decision] = {}
    for event in data.load_events(data.router_path(split_)):
        if event.get("kind") != "decision":
            continue
        decision = routing.RoutingDecision.model_validate(event["decision"])
        decisions[str(event["query_id"])] = Decision(
            query_id=str(event["query_id"]),
            language=str(event["language"]),
            detected=decision.detected_language,
            hint=decision.scope_hint,
            terms=tuple(decision.retrieval_terms),
            phrases=tuple(decision.retrieval_phrases),
            needs_retrieval=decision.needs_retrieval,
        )
    return decisions


def load_queries(split_: data.Split, *, per_language: int = 0) -> list[split.Query]:
    """The split's questions; `per_language` takes the first N of each language (a smoke run)."""
    rows = split.queries_of(split_.value)
    if not per_language:
        return list(rows)
    kept: list[split.Query] = []
    for language in split.LANGUAGES:
        kept.extend([row for row in rows if row.language == language][:per_language])
    return kept


class PacerLimiter(Limiter):
    """The tuning campaign's `before` arm, paced by the campaign's own pacer.

    `discover_before` takes a `Limiter` per provider. Handing it one that delegates to the shared
    `Pacer` is what makes both arms count against one vendor budget — separate limiters would
    double the request rate to a provider that asks for one call every three seconds.
    """

    def __init__(self, pacer: trace.Pacer, provider: str) -> None:
        super().__init__(0)
        self._pacer = pacer
        self._provider = provider

    async def acquire(self) -> None:
        await self._pacer.acquire(self._provider)


def append(path: Path, events: Iterable[Mapping[str, Any]]) -> None:
    """Append events to a log, one JSON object per line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        for event in events:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")


# ----------------------------------------------------------------------- gate ---


async def gate(*, network: str) -> int:
    """Ask each provider one canary question, once, and record whether it answers now.

    The answer decides nothing by itself; it is the first line of a campaign's evidence about which
    providers were measurable from where it ran. One try and no waiting: the question is whether
    the provider answers *now*, and a gate that retried would report a provider reachable that a
    real query could not reach on its first attempt.
    """
    settings = load_settings(Environment.LOCAL)
    authenticated = authenticated_providers(settings)
    rows: list[dict[str, Any]] = []
    async with trace.web(headers={"User-Agent": settings.fetch_user_agent}, timeout=60.0) as client:
        providers = {p.name: p for p in build_academic_providers(settings, client)}
        pacer = trace.Pacer({name: name in authenticated for name in providers})
        for name, provider in providers.items():
            for language in ("en", "ar"):
                if language == "ar" and name not in {"openalex", "doaj"}:
                    continue
                rows.append(await _probe(provider, language, pacer, network=network))
    head = provenance.header(
        "gate",
        split=None,
        network=network,
        settings=settings,
        inputs={},
    )
    append(data.runs_path(), [head])
    append(data.gates_path(), [{**row, "run": head["run"]} for row in rows])
    for row in rows:
        print(  # noqa: T201 — this is a CLI
            f"{row['provider']:9} {row['language']} {row['outcome']:13} "
            f"status={row['status']} call_ms={row['call_ms']}"
        )
    return 0


async def _probe(
    provider: AcademicProvider, language: str, pacer: trace.Pacer, *, network: str
) -> dict[str, Any]:
    if not provider.available():
        return {
            "kind": "gate",
            "provider": provider.name,
            "language": language,
            "network": network,
            "checked_at": datetime.now(UTC).isoformat(),
            "outcome": trace.Outcome.UNAVAILABLE.value,
            "measurable": False,
            "status": None,
            "call_ms": None,
            "note": "no credential is configured for this provider",
            "attempts": [],
        }
    question = query.build(CANARY[language])
    policy = plans.ProviderPlan(provider.name, language, 1.0, ("strict",), max_calls=1)
    record = await trace.observe(
        provider,
        question,
        policy=policy,
        language=language,
        limit=5,
        timeout=TIMEOUT,
        pacer=pacer,
        retry=trace.NO_RETRY,
    )
    last = record.attempts[-1]
    return {
        "kind": "gate",
        "provider": provider.name,
        "language": language,
        "network": network,
        "checked_at": (record.started_at or datetime.now(UTC)).isoformat(),
        "outcome": record.outcome.value,
        "measurable": record.measured,
        "status": last.status,
        "retry_after": last.retry_after,
        "call_ms": last.call_ms,
        "note": None,
        "attempts": [attempt.as_dict() for attempt in record.attempts],
    }


# ------------------------------------------------------------------- discover ---


def measurement_policies(
    language: str, *, available: frozenset[str], translated: bool
) -> tuple[tuple[ProviderPlan, ...], tuple[ProviderPlan, ...]]:
    """`(production plan, extra providers asked only for measurement)` for one query.

    The plan is exactly `plans.select`. The extras are the providers that plan does not consult and
    the tuning campaign's decisions removed or parked — asked with the parameters the plan tables
    already declare for them, and only where production could have asked them: an Arabic query
    reaches an English-only provider only through translated terms.
    """
    production = plans.select(language, available=available, translated=translated)
    arabic = language.strip().casefold().startswith("ar")
    wanted = ARABIC_EXTRAS if arabic else ENGLISH_EXTRAS
    if arabic and not translated:
        return production, ()
    declared = {policy.provider: policy for policy in (*plans.ENGLISH, *plans.PARKED)}
    planned = {policy.provider for policy in production}
    extras = tuple(declared[name] for name in wanted if name in available and name not in planned)
    return production, extras


def passes_the_pre_c4_gate(candidate: ExternalCandidate, resolver: LanguageResolver) -> bool:
    """Whether the language check production ran until C4 would have kept `candidate`.

    Reproduced here, exactly, because the held-out round was measured under it and the campaign
    must still be able to say what it would have done to a list recorded now: an Arabic-labelled
    candidate was dropped unless its own text was Arabic at the configured ratio, a sample too
    short to measure was kept, and any other label was not checked.
    """
    if primary(candidate.language) != "ar":
        return True
    sample = f"{candidate.title} {candidate.text}".strip()
    if letter_count(sample) < MINIMUM_SAMPLE_LETTERS:
        return True
    return script_ratio(sample) >= resolver.arabic_ratio


def refs_of(
    candidates: Sequence[ExternalCandidate], resolver: LanguageResolver
) -> tuple[data.WorkRef, ...]:
    """A provider's raw list as `WorkRef`s, in the order it returned them.

    Not deduplicated: production fuses the raw list, and a duplicate identity in it scores at each
    position. Deduplication by grade key happens once, on the page (`Replay.order`).
    """
    return tuple(
        data.WorkRef(
            key=key_of(candidate),
            canonical_id=candidate.canonical_id,
            rank=rank,
            chars=len(candidate.text),
            verified=passes_the_pre_c4_gate(candidate, resolver),
            signals=data.Signals.of(candidate.signals),
            language=resolver.resolve(
                candidate.language, title=candidate.title, abstract=candidate.text
            ).language,
        )
        for rank, candidate in enumerate(candidates)
    )


def text_lines(query_id: str, candidates: Sequence[ExternalCandidate]) -> list[dict[str, Any]]:
    """The text of each returned work, for the scratch file the pool step reads."""
    return [
        {
            "query_id": query_id,
            "key": key_of(candidate),
            "title": candidate.title,
            "abstract": candidate.text[:1800],
            "url": candidate.url,
            "doi": candidate.canonical_id.removeprefix("doi:")
            if candidate.canonical_id.startswith("doi:")
            else "",
            "language": candidate.language,
            "chars": len(candidate.text),
        }
        for candidate in candidates
    ]


def call_event(
    record: trace.CallRecord,
    *,
    run: str,
    split_: data.Split,
    arm: str,
    row: split.Query,
    asked_language: str,
    policy: ProviderPlan | None,
    extra: bool,
    refs: Sequence[data.WorkRef],
) -> dict[str, Any]:
    return {
        "kind": "call",
        "schema": data.SCHEMA,
        "run": run,
        "split": split_.value,
        "arm": arm,
        "query_id": row.id,
        "language": row.language,
        "asked_language": asked_language,
        "provider": record.provider,
        "extra": extra,
        "outcome": record.outcome.value,
        "wait_ms": record.wait_ms,
        "call_ms": record.call_ms,
        "started_at": record.started_at.isoformat() if record.started_at else None,
        "note": record.note,
        "policy": None
        if policy is None
        else {
            "language": policy.language,
            "rungs": list(policy.rungs),
            "max_calls": policy.max_calls,
            "weight": policy.weight,
            "requires_translation": primary(policy.language) != primary(asked_language),
        },
        "attempts": [attempt.as_dict() for attempt in record.attempts],
        "works": [ref.as_dict() for ref in refs],
    }


@dataclass(slots=True)
class Campaign:
    """Everything one `discover` invocation shares across queries."""

    settings: AppSettings
    client: httpx2.AsyncClient
    providers: dict[str, AcademicProvider]
    pacer: trace.Pacer
    circuit: trace.Circuit
    resolver: LanguageResolver
    split_: data.Split
    run: str
    retry: trace.Retry

    @property
    def available(self) -> frozenset[str]:
        return frozenset(name for name, provider in self.providers.items() if provider.available())


async def ask_policy(
    campaign: Campaign,
    row: split.Query,
    question: query.QueryPlan,
    language: str,
    policy: ProviderPlan,
    *,
    arm: str,
    extra: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One provider asked one planned question, observed, as `(call event, text lines)`."""
    name = policy.provider
    provider = campaign.providers[name]
    if not campaign.circuit.allow(name):
        record = trace.skipped(
            name,
            trace.Outcome.UNMEASURED,
            "the provider's circuit is open after repeated refusals",
            at=datetime.now(UTC),
        )
    else:
        record = await trace.observe(
            provider,
            question,
            policy=policy,
            language=language,
            limit=campaign.settings.retrieval_candidate_limit,
            timeout=TIMEOUT,
            pacer=campaign.pacer,
            retry=retry_for(campaign, name),
        )
        campaign.circuit.record(name, record.outcome)
    refs = refs_of(record.candidates, campaign.resolver)
    event = call_event(
        record,
        run=campaign.run,
        split_=campaign.split_,
        arm=arm,
        row=row,
        asked_language=language,
        policy=policy,
        extra=extra,
        refs=refs,
    )
    return event, text_lines(row.id, record.candidates)


async def _gathered(
    jobs: Sequence[Awaitable[tuple[dict[str, Any], list[dict[str, Any]]]]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """`ask_policy` calls run together, as `(call events, text lines)` in the order asked."""
    events: list[dict[str, Any]] = []
    texts: list[dict[str, Any]] = []
    for event, lines in await asyncio.gather(*jobs):
        events.append(event)
        texts.extend(lines)
    return events, texts


def _question(row: split.Query, decision: Decision) -> query.QueryPlan:
    """The planned question for one query, in the language the router decided to ask it in."""
    return query.build(row.text, topic=decision.hint, translated=decision.translated)


async def ask_after(
    campaign: Campaign,
    row: split.Query,
    decision: Decision,
    *,
    only: frozenset[str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The production request for one query, plus the measurement extras.

    Returns `(call events, text lines)`.
    """
    language = decision.asked_language
    question = _question(row, decision)
    production, extras = measurement_policies(
        language, available=campaign.available, translated=bool(question.translated)
    )
    jobs = [
        ask_policy(campaign, row, question, language, policy, arm="after", extra=extra)
        for extra, group in ((False, production), (True, extras))
        for policy in group
        if only is None or policy.provider in only
    ]
    return await _gathered(jobs)


async def ask_english(
    campaign: Campaign,
    row: split.Query,
    decision: Decision,
    *,
    only: frozenset[str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The English representation of an Arabic question, asked of OpenAlex and DOAJ.

    Nothing for an English question — its `after` arm already asked every provider in English — and
    nothing for an Arabic one the router supplied no English terms for, which has no English
    representation to ask with. That is the case the plan's fallback exists for, and asking an
    English index the raw Arabic question is what the probes showed returns `404`, `406` or an
    arbitrary slice of a whole subset.
    """
    language = decision.asked_language
    if primary(language) != "ar":
        return [], []
    question = _question(row, decision)
    if not question.translated:
        return [], []
    jobs = [
        ask_policy(campaign, row, question, language, policy, arm="english", extra=False)
        for policy in ENGLISH_ARM_POLICIES
        if policy.provider in campaign.available and (only is None or policy.provider in only)
    ]
    return await _gathered(jobs)


async def ask_added(
    campaign: Campaign,
    row: split.Query,
    decision: Decision,
    *,
    arm: str,
    only: frozenset[str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """CORE and Semantic Scholar, asked in one language (`data.ARMS`' `added-en` or `added-ar`).

    `added-en` is an English question as written, or an Arabic one's English terms — and nothing
    for an Arabic question the router supplied no English terms for, as the `english` arm.
    `added-ar` is an Arabic question's own words, and nothing for an English question.
    """
    language = decision.asked_language
    arabic = primary(language) == "ar"
    if arm == "added-ar" and not arabic:
        return [], []
    question = _question(row, decision)
    if arm == "added-en" and arabic and not question.translated:
        return [], []
    jobs = [
        ask_policy(campaign, row, question, language, policy, arm=arm, extra=False)
        for policy in ADDED_ARM_POLICIES[arm]
        if policy.provider in campaign.available and (only is None or policy.provider in only)
    ]
    return await _gathered(jobs)


async def ask_before(
    campaign: Campaign,
    row: split.Query,
    *,
    only: frozenset[str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The tuning campaign's `before` arm, read through the HTTP it made."""
    limiters: dict[str, Limiter] = {
        name: PacerLimiter(campaign.pacer, name) for name in data.PROVIDERS
    }
    wanted = frozenset(name for name in data.PROVIDERS if only is None or name in only)
    asked = frozenset(name for name in wanted if campaign.circuit.allow(name))
    with trace.capture() as captured:
        found = await discover_before(
            campaign.client,
            campaign.settings,
            text=row.text,
            language=row.language,
            limiters=limiters,
            only=asked,
        )
    events: list[dict[str, Any]] = []
    texts: list[dict[str, Any]] = []
    for name in data.PROVIDERS:
        if name not in wanted:
            continue
        if name not in asked:
            record = trace.skipped(
                name,
                trace.Outcome.UNMEASURED,
                "the provider's circuit is open after repeated refusals",
                at=datetime.now(UTC),
            )
            works: list[Work] = []
        else:
            exchanges = tuple(
                exchange
                for exchange in captured.exchanges
                if trace.HOST_PROVIDER.get(exchange.host) == name
            )
            works = found.per_provider.get(name, [])
            outcome, status, retry_after = trace.outcome_of(
                exchanges,
                produced=len(works),
                exception=found.failures.get(name),
                no_match_status=data.NO_MATCH_PROVIDERS.get(name),
            )
            campaign.circuit.record(name, outcome)
            record = trace.CallRecord(
                provider=name,
                outcome=outcome,
                attempts=(
                    trace.Attempt(
                        outcome=outcome,
                        wait_ms=0,
                        call_ms=sum(exchange.elapsed_ms for exchange in exchanges),
                        status=status,
                        retry_after=retry_after,
                        failure=found.failures.get(name),
                        exchanges=exchanges,
                    ),
                ),
                started_at=datetime.now(UTC),
                note="the tuning campaign's legacy request shape, one call, no retry",
            )
        refs = tuple(
            data.WorkRef(
                key=work.key,
                canonical_id=work.key,
                rank=work.rank,
                chars=len(work.abstract),
                verified=True,
            )
            for work in works
        )
        events.append(
            call_event(
                record,
                run=campaign.run,
                split_=campaign.split_,
                arm="before",
                row=row,
                asked_language=row.language,
                policy=None,
                extra=False,
                refs=refs,
            )
        )
        texts.extend(
            {
                "query_id": row.id,
                "key": work.key,
                "title": work.title,
                "abstract": work.abstract[:1800],
                "url": work.url,
                "doi": work.doi,
                "language": work.language,
                "chars": len(work.abstract),
            }
            for work in works
        )
    return events, texts


def pending(
    calls: Mapping[str, data.QueryRecord],
    row: split.Query,
    arm: str,
    *,
    retry_unmeasured: bool,
    redo: frozenset[str] = frozenset(),
) -> frozenset[str] | None:
    """Which providers still need asking for `(arm, row)`; `None` means all, empty means done.

    A first pass asks everything for a query it has no events for. A retry pass asks only the
    providers whose recorded cell is not a measurement (and is not merely unavailable — a missing
    credential does not clear by asking again). `redo` names providers whose recorded cells are
    asked again even though they are measurements — for a provider whose integration was corrected
    after the cells were recorded. The old events stay in the file, and the later one is the cell:
    the file is append-only, and the run header says which providers were redone.
    """
    record = calls.get(row.id)
    cells = record.cells(arm) if record else {}
    if not cells:
        return None if not retry_unmeasured else frozenset()
    wanted = {name for name in redo if name in cells}
    if retry_unmeasured:
        wanted |= {
            name
            for name, cell in cells.items()
            if not cell.measured and cell.outcome is not trace.Outcome.UNAVAILABLE
        }
    return frozenset(wanted)


async def discover(
    split_: data.Split,
    *,
    network: str,
    per_language: int,
    arms: Sequence[str],
    retry_unmeasured: bool,
    retry: trace.Retry,
    redo: frozenset[str] = frozenset(),
) -> int:
    settings = load_settings(Environment.LOCAL)
    queries = load_queries(split_, per_language=per_language)
    needs_router = any(arm in ("after", "english", "added-en", "added-ar") for arm in arms)
    decisions = load_decisions(split_) if needs_router else {}
    missing = [row.id for row in queries if needs_router and row.id not in decisions]
    if missing:
        print(  # noqa: T201 — this is a CLI
            f"unrunnable: no router decision for {len(missing)} queries "
            f"(first: {missing[0]}); run tools.free_stack_router first"
        )
        return 2

    async with trace.web(headers={"User-Agent": settings.fetch_user_agent}, timeout=60.0) as client:
        providers = {p.name: p for p in build_academic_providers(settings, client)}
        head = provenance.header(
            "discover",
            split=split_.value,
            network=network,
            settings=settings,
            inputs={
                "redo": ",".join(sorted(redo)),
                "queries": split.digest(split.queries_of(split_.value)),
                "router": provenance.input_digest(data.router_path(split_))
                if data.router_path(split_).exists()
                else "absent",
            },
        )
        append(data.runs_path(), [head])
        campaign = Campaign(
            settings=settings,
            client=client,
            providers=providers,
            pacer=trace.Pacer(
                {name: name in authenticated_providers(settings) for name in providers}
            ),
            circuit=trace.Circuit(),
            resolver=LanguageResolver(arabic_ratio=settings.arabic_verification_ratio),
            split_=split_,
            run=str(head["run"]),
            retry=retry,
        )
        calls = data.load_calls(data.calls_path(split_))
        tally: Counter[str] = Counter()
        for row in queries:
            for arm in arms:
                todo = pending(calls, row, arm, retry_unmeasured=retry_unmeasured, redo=redo)
                if todo is not None and not todo:
                    continue
                if arm == "after":
                    events, texts = await ask_after(campaign, row, decisions[row.id], only=todo)
                elif arm == "english":
                    events, texts = await ask_english(campaign, row, decisions[row.id], only=todo)
                elif arm in ADDED_ARM_POLICIES:
                    events, texts = await ask_added(
                        campaign, row, decisions[row.id], arm=arm, only=todo
                    )
                else:
                    events, texts = await ask_before(campaign, row, only=todo)
                append(data.calls_path(split_), events)
                append(data.texts_path(split_), texts)
                tally.update(f"{arm}/{event['outcome']}" for event in events)
                print(  # noqa: T201 — this is a CLI
                    f"{row.id} {arm} "
                    + " ".join(f"{e['provider']}={e['outcome']}" for e in events),
                    flush=True,
                )
    print(json.dumps(dict(sorted(tally.items())), indent=2))  # noqa: T201 — this is a CLI
    return 0


# ------------------------------------------------------------------------ pool ---


def scratch_texts(split_: data.Split) -> dict[tuple[str, str], dict[str, Any]]:
    """The text of every work any provider returned, best-populated copy per work.

    The scratch file is a local working file — it holds the full text of everything `discover` was
    given, and only the graded pool's text is committed — so a stage that needs a work's text reads
    it from here and reports the works it could not find.
    """
    texts: dict[tuple[str, str], dict[str, Any]] = {}
    for event in data.load_events(data.texts_path(split_)):
        key = (str(event["query_id"]), str(event["key"]))
        held = texts.get(key)
        if held is None or int(event["chars"]) > int(held["chars"]):
            texts[key] = event
    return texts


def write_pool(split_: data.Split, stage: str, wanted: Mapping[str, set[str]]) -> tuple[int, int]:
    """Write the works in `wanted` that no earlier pool file holds, to this stage's file.

    Returns `(written, without_text)`. **A pool file is never rewritten to grow it**: every stage
    holds only what the stages before it did not, in sorted order and with a zeroed gzip timestamp,
    so what was graded stays byte-for-byte what was graded and the same evidence gives the same
    file.
    """
    earlier: set[tuple[str, str]] = set()
    for previous in data.POOL_STAGES[: data.POOL_STAGES.index(stage)]:
        path = data.works_path(split_, previous)
        if path.exists():
            earlier.update(pooled_keys(path))
    texts = scratch_texts(split_)
    lines: list[dict[str, Any]] = []
    without_text = 0
    for query_id in sorted(wanted):
        for work_key in sorted(wanted[query_id]):
            if (query_id, work_key) in earlier:
                continue
            found = texts.get((query_id, work_key))
            if found is None:
                without_text += 1
            else:
                lines.append(found)
    lines.sort(key=lambda line: (str(line["query_id"]), str(line["key"])))
    path = data.works_path(split_, stage)
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.GzipFile(path, "wb", mtime=0) as handle:
        for line in lines:
            handle.write((json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8"))
    return len(lines), without_text


def pooled_keys(path: Path) -> set[tuple[str, str]]:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        events = (json.loads(line) for line in handle if line.strip())
        return {(str(event["query_id"]), str(event["key"])) for event in events}


def discovery_year(split_: data.Split) -> int:
    """The calendar year the discovery ran in, which credibility recency is read at.

    A split with no discovery of its own is read at the year its other runs recorded, as its
    report is (`free_stack_report.Corpus`). Never at the clock's: everything that asks reads
    evidence already recorded, and has to give the same answer in a later year."""
    runs = [e for e in data.load_events(data.runs_path()) if e.get("split") == split_.value]
    years = [int(e["now_year"]) for e in runs if e.get("stage") == "discover"] or [
        int(e["now_year"]) for e in runs
    ]
    if not years:
        raise ValueError(f"no recorded run of the {split_.value} split says what year it ran in")
    return max(years)


def pool(split_: data.Split, stage: str = "") -> int:
    """Write the text of every work some derived arm could put on a page — and no other.

    **`stage=""`, the held-out round's pool.** `data.pool_keys` over every query: the top of every
    provider subset's page and the production shortlist.

    **`stage="-lattice"`, the language-agnostic family's** (pre-registration §5): the top ten of
    every configuration's page, fused, for the Arabic questions; `-lattice-english` is the same for
    the English ones and is written only if §8's trigger fires. **`stage="-reranked"`:** the top ten
    of every reranked page
    the ranking stage recorded. Each holds only what the stages before it did not, and the texts
    come from the scratch file `discover` wrote.
    """
    settings = load_settings(Environment.LOCAL)
    calls = data.load_calls(data.calls_path(split_))
    wanted: dict[str, set[str]] = {}
    if stage == "":
        year = discovery_year(split_)
        for query_id in sorted(calls):
            record = calls[query_id]
            cells = record.cells("after")
            keys: set[str] = set()
            if cells:
                production = tuple(
                    name
                    for name in data.PROVIDERS
                    if name in cells and not cells[name].extra and cells[name].measured
                )
                weights = dict.fromkeys(data.PROVIDERS, 1.0)
                keys |= data.pool_keys(
                    cells,
                    data.measured_providers(cells),
                    weights,
                    language=record.asked_language,
                    now_year=year,
                    production=production,
                    shortlist=settings.retrieval_rerank_candidates,
                    language_gate=True,
                )
            for cell in record.cells("before").values():
                keys.update(work.key for work in cell.works[: data.PAGE])
            wanted[query_id] = keys
    elif stage in ("-lattice", "-lattice-english", "-lattice-english-rest"):
        year = discovery_year(split_)
        configs = lattice.everything()
        language = frozenset({"ar" if stage == "-lattice" else "en"})
        scope = {"-lattice": "all", "-lattice-english": "complete"}.get(stage, "rest")
        for query_id in sorted(query_scope(split_, language, scope)):
            wanted[query_id] = lattice.keys_on_pages(calls[query_id], configs, now_year=year)
    elif stage == "-added":
        wanted = explore.pool_keys(split_, now_year=discovery_year(split_))
    elif stage == "-enriched":
        # The enrichment work's ranked pages (`FREE_STACK_ENRICHMENT_PREREGISTRATION.md` §5.1): the
        # top ten of each, from the file of their own.
        for event in data.load_events(data.enriched_ranked_path(split_)):
            if event.get("kind") == "ranked":
                wanted.setdefault(str(event["query_id"]), set()).update(
                    list(event["reranked"])[: data.PAGE]
                )
    else:
        # `-reranked` is the C4 family's ranked pages, `-added-reranked` the larger family's and
        # `-deep` the deeper shortlist's, so the committed file of one is never changed by ranking
        # more of another.
        for event in (
            e
            for path in data.lattice_ranked_paths(split_, added=True)
            for e in data.load_events(path)
        ):
            if event.get("kind") != "ranked":
                continue
            larger = str(event["config"]).startswith(lattice.FAMILY_PREFIX)
            deep = str(event["variant"]) == "deep"
            if (
                (stage == "-deep" and deep)
                or (stage == "-added-reranked" and larger and not deep)
                or (stage == "-reranked" and not larger and not deep)
            ):
                wanted.setdefault(str(event["query_id"]), set()).update(
                    list(event["reranked"])[: data.PAGE]
                )
    written, without_text = write_pool(split_, stage, wanted)
    print(  # noqa: T201 — this is a CLI
        f"wrote {written} works to {data.works_path(split_, stage)}"
        + (f"; {without_text} wanted works have no text on file" if without_text else "")
    )
    return 0 if not without_text else 1


def work_of(event: Mapping[str, Any]) -> Work:
    """One pooled or scratch line as the grader and the ranking stage read a work."""
    return Work(
        key=str(event["key"]),
        rank=0,
        title=str(event["title"]),
        abstract=str(event["abstract"]),
        passage="",
        url=str(event["url"]),
        doi=str(event["doi"]),
        authors=(),
        year=None,
        venue="",
        language=str(event["language"]),
    )


def load_works(split_: data.Split, *, enriched: bool = False) -> dict[tuple[str, str], Work]:
    """The pooled works, as the grader reads them, across every stage's file."""
    works: dict[tuple[str, str], Work] = {}
    for path in data.works_paths(split_, enriched=enriched):
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    event = json.loads(line)
                    works[(str(event["query_id"]), str(event["key"]))] = work_of(event)
    return works


def load_scratch(split_: data.Split) -> dict[tuple[str, str], Work]:
    """Every work's text from the local scratch file, for a stage that must rerank works nobody
    grades — the shortlist beneath a page."""
    return {key: work_of(event) for key, event in scratch_texts(split_).items()}


# ----------------------------------------------------------------------- grade ---


def grader_digest() -> str:
    """The grader prompt's identity: a grade attaches to the prompt that produced it."""
    return provenance.digest_text(GRADE_PROMPT)


def query_scope(split_: data.Split, languages: frozenset[str], scope: str) -> set[str]:
    """Which queries of these languages a step covers.

    `all` is every one; `complete` the ones the held-out round left at most `COMPLETION_LIMIT`
    pairs short of a fully graded pool (cheaper to finish than to drop); `rest` the others. The
    split lets the English questions be taken in two steps, the second only if the pre-registered
    trigger (§8) fires.
    """
    calls = data.load_calls(data.calls_path(split_))
    missing: Counter[str] = Counter(
        pair[0] for pair, mark in data.load_grades(data.grades_path(split_)).items() if mark < 0
    )
    chosen = {q for q, record in calls.items() if record.language in languages}
    if scope == "complete":
        return {q for q in chosen if missing[q] <= COMPLETION_LIMIT}
    if scope == "rest":
        return {q for q in chosen if missing[q] > COMPLETION_LIMIT}
    return chosen


def needed_pairs(
    split_: data.Split,
    languages: frozenset[str],
    scope: str = "all",
    *,
    whole_pool: bool = False,
    enriched: bool = False,
) -> set[tuple[str, str]]:
    """The `(query, work)` pairs a score on the language-agnostic family reads, for these languages.

    Every configuration's fused top ten and every reranked top ten the ranking stage recorded — and
    nothing else. The pool files hold more (the held-out round's whole pool, including the shortlist
    beneath each page), and grading what no score reads is spend without a decision behind it.
    """
    year = discovery_year(split_)
    configs = lattice.everything() if split_ is not data.Split.CONFIRM else ()
    pairs: set[tuple[str, str]] = set()
    calls = data.load_calls(data.calls_path(split_))
    covered = query_scope(split_, languages, scope)
    for query_id, record in calls.items():
        if query_id in covered:
            pairs.update(
                (query_id, key) for key in lattice.keys_on_pages(record, configs, now_year=year)
            )
    if split_ is not data.Split.TUNING:
        for query_id, keys in explore.pool_keys(split_, now_year=year).items():
            if query_id in covered:
                pairs.update((query_id, key) for key in keys)
    # A query the held-out round left one or two pairs short of a complete pool costs less to finish
    # than to drop, so its own missing pairs are needed too.
    grades = data.load_all_grades(split_, added=True, enriched=enriched)
    short: dict[str, list[tuple[str, str]]] = {}
    for pair, mark in grades.items():
        if mark < 0 and pair[0] in covered:
            short.setdefault(pair[0], []).append(pair)
    for missing in short.values():
        if len(missing) <= COMPLETION_LIMIT:
            pairs.update(missing)
    for event in (
        e
        for path in data.lattice_ranked_paths(split_, added=True, enriched=enriched)
        for e in data.load_events(path)
    ):
        if event.get("kind") == "ranked" and str(event["query_id"]) in covered:
            pairs.update(
                (str(event["query_id"]), key) for key in list(event["reranked"])[: data.PAGE]
            )
    if whole_pool:
        pairs.update(pair for pair in load_works(split_, enriched=enriched) if pair[0] in covered)
    return pairs


def grades_destination(
    split_: data.Split, *, languages: frozenset[str] | None, enriched: bool, into: str = ""
) -> Path:
    """Which grades file a run writes.

    The held-out round's pairs go to its own file, the language-agnostic close-out's to the added
    one, and the enrichment work's to theirs — a pair is written where the analysis that reads it
    looks. `into` states that choice outright, which is what a reconciliation needs: a pair pooled
    because a changed rule made it pageable belongs to the family whose pool grew, not to whichever
    default the command's other arguments happened to select.
    """
    if enriched:
        return data.enriched_grades_path(split_)
    if into:
        return {
            "round": data.grades_path(split_),
            "close-out": data.close_out_grades_path(split_),
            "added": data.added_grades_path(split_),
        }[into]
    if languages is None:
        return data.grades_path(split_)
    return data.added_grades_path(split_)


async def grade(
    split_: data.Split,
    *,
    network: str,
    concurrency: int,
    languages: frozenset[str] | None = None,
    scope: str = "all",
    whole_pool: bool = False,
    enriched: bool = False,
    selection: frozenset[str] = frozenset(),
    into: str = "",
) -> int:
    """Grade the pooled pairs that have no grade, blind, with the held-out round's grader.

    `languages` restricts grading to the pairs `needed_pairs` names for those question languages;
    without it every pooled pair is graded, which is what the held-out round did. `enriched` grades
    the enrichment work's pages, into the file of their own.

    `selection` restricts the run to named queries and `into` names the grades file to write, which
    together are how a pool that grew after a rule changed — a work that is only now pageable — is
    graded without re-grading anything the round already paid for: the pairs are the selection's
    own, and they are written to the file the family that reads them already uses.
    """
    settings = load_settings(Environment.LOCAL)
    if not settings.inference_api_key:
        print("unrunnable: INFERENCE_API_KEY is not set, so there is no grader")  # noqa: T201
        return 2
    works = load_works(split_, enriched=enriched)
    if selection:
        works = {pair: work for pair, work in works.items() if pair[0] in selection}
    needed = (
        needed_pairs(split_, languages, scope, whole_pool=whole_pool, enriched=enriched)
        if languages is not None
        else None
    )
    if needed is not None:
        works = {pair: work for pair, work in works.items() if pair in needed}
    queries = {row.id: row for row in load_queries(split_)}
    # A pair the grader could not grade is recorded as -1 and is regraded, not skipped: -1 is
    # missing evidence, and the latest line for a pair is the one that counts.
    done = {
        pair
        for pair, mark in data.load_all_grades(split_, added=True, enriched=enriched).items()
        if mark >= 0
    }
    destination = grades_destination(split_, languages=languages, enriched=enriched, into=into)
    pools: dict[str, list[Work]] = {}
    for (query_id, key), work in sorted(works.items()):
        if (query_id, key) not in done:
            pools.setdefault(query_id, []).append(work)

    head = provenance.header(
        "grade",
        split=split_.value,
        network=network,
        settings=settings,
        inputs={
            "grader_prompt": grader_digest(),
            "works": provenance.digest_text("\n".join(f"{q}\t{k}" for q, k in sorted(works))),
            "queries": ",".join(sorted(selection)),
            "into": into,
        },
    )
    append(data.runs_path(), [head])
    rng = random.Random(SEED)
    for pool_ in pools.values():
        rng.shuffle(pool_)

    client = clients.model(settings)
    semaphore = asyncio.Semaphore(max(1, concurrency))
    graded = 0
    async with clients.web(timeout=30) as http:
        spend = spend_recorder(settings, http, Activity.PAPER_RETRIEVAL_COMPARISON)

        async def one(query_id: str, batch: Sequence[Work]) -> None:
            nonlocal graded
            row = queries[query_id]
            async with semaphore:
                marks, usage = await grade_batch(
                    client,
                    settings,
                    {"language": row.language, "text": row.text, "id": row.id},
                    batch,
                )
            if usage is not None:
                await spend.record(usage)
            append(
                destination,
                [
                    {
                        "query_id": query_id,
                        "key": work.key,
                        "grade": mark,
                        "field": grading_text(work)[1],
                        "chars": len(grading_text(work)[0]),
                        "title": work.title[:200],
                        "run": head["run"],
                        "model": settings.inference_model,
                    }
                    for work, mark in zip(batch, marks, strict=True)
                ],
            )
            graded += len(batch)

        tasks = [
            one(query_id, batch)
            for query_id, pool_ in pools.items()
            for batch in data.chunks(pool_, GRADE_BATCH)
        ]
        for start in range(0, len(tasks), max(1, concurrency) * 8):
            await asyncio.gather(*tasks[start : start + max(1, concurrency) * 8])
            print(f"graded {graded} pairs", flush=True)  # noqa: T201 — this is a CLI
    final = data.load_all_grades(split_, added=True, enriched=enriched)
    ungraded = sum(
        1 for pair, value in final.items() if value < 0 and (needed is None or pair in needed)
    )
    print(json.dumps({"graded": graded, "still_ungraded": ungraded, **spend.report()}))  # noqa: T201
    return 0 if ungraded == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(command: argparse.ArgumentParser, *, needs_split: bool = True) -> None:
        if needs_split:
            command.add_argument("--split", choices=[s.value for s in data.Split], required=True)
        command.add_argument(
            "--network",
            default="unlabelled",
            help="a label for where this ran (no address is recorded)",
        )

    gate_command = sub.add_parser("gate", help="ask each provider one canary question")
    common(gate_command, needs_split=False)

    discover_command = sub.add_parser("discover", help="ask the providers, both arms")
    common(discover_command)
    discover_command.add_argument("--limit-queries", type=int, default=0, help="per language")
    discover_command.add_argument(
        "--arm",
        action="append",
        choices=list(data.ARMS),
        help="repeatable; default the two the held-out round was designed around",
    )
    discover_command.add_argument(
        "--retry-unmeasured", action="store_true", help="re-ask only the cells that are missing"
    )
    discover_command.add_argument(
        "--redo",
        action="append",
        choices=[*data.PROVIDERS, *data.ADDED_PROVIDERS],
        help="re-ask this provider's cells though they were measured (an integration corrected "
        "since); repeatable. The old events stay, and the later one is the cell",
    )

    pool_command = sub.add_parser("pool", help="write the graded pool's texts")
    common(pool_command)
    pool_command.add_argument(
        "--stage",
        choices=[
            "initial",
            "lattice",
            "lattice-english",
            "lattice-english-rest",
            "reranked",
            "added",
            "added-reranked",
            "deep",
            "enriched",
        ],
        default="initial",
        help="which pool file to write; each holds only works the earlier ones do not",
    )

    grade_command = sub.add_parser("grade", help="grade the pool, blind")
    common(grade_command)
    grade_command.add_argument("--concurrency", type=int, default=4)
    grade_command.add_argument(
        "--scope",
        choices=["all", "complete", "rest"],
        default="all",
        help="with --languages: every question, the nearly fully graded ones, or the others",
    )
    grade_command.add_argument(
        "--whole-pool",
        action="store_true",
        help="with --languages: also every other pooled pair of those questions, so their pools "
        "are complete (the held-out round's rule for a question to be scored)",
    )
    grade_command.add_argument(
        "--languages",
        choices=["ar", "en", "both"],
        help="grade only the pairs the language-agnostic family reads, for these questions",
    )
    grade_command.add_argument(
        "--enriched",
        action="store_true",
        help="with --languages: grade the enrichment work's pages, into the file of their own",
    )
    grade_command.add_argument(
        "--queries",
        default="",
        help=(
            "comma-separated query ids to restrict the run to, so a pool that grew is graded "
            "without re-grading pairs the round already paid for"
        ),
    )
    grade_command.add_argument(
        "--into",
        choices=["round", "close-out", "added"],
        default="",
        help="the grades file to write, for a pair that belongs to the family whose pool grew",
    )

    arguments = parser.parse_args(argv)
    if arguments.command == "gate":
        return asyncio.run(gate(network=arguments.network))
    chosen = data.Split(arguments.split)
    if arguments.command == "discover":
        return asyncio.run(
            discover(
                chosen,
                network=arguments.network,
                per_language=arguments.limit_queries,
                arms=tuple(arguments.arm or data.DEFAULT_ARMS),
                retry_unmeasured=arguments.retry_unmeasured,
                retry=trace.DEFAULT_RETRY,
                redo=frozenset(arguments.redo or ()),
            )
        )
    if arguments.command == "pool":
        return pool(
            chosen,
            {
                "initial": "",
                "lattice": "-lattice",
                "lattice-english": "-lattice-english",
                "lattice-english-rest": "-lattice-english-rest",
                "reranked": "-reranked",
                "added": "-added",
                "added-reranked": "-added-reranked",
                "deep": "-deep",
                "enriched": "-enriched",
            }[arguments.stage],
        )
    languages = (
        None
        if arguments.languages is None
        else frozenset({"ar", "en"} if arguments.languages == "both" else {arguments.languages})
    )
    return asyncio.run(
        grade(
            chosen,
            network=arguments.network,
            concurrency=arguments.concurrency,
            languages=languages,
            scope=arguments.scope,
            whole_pool=arguments.whole_pool,
            enriched=arguments.enriched,
            selection=frozenset(name for name in arguments.queries.split(",") if name),
            into=arguments.into,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "Campaign",
    "Decision",
    "PacerLimiter",
    "ask_after",
    "ask_before",
    "ask_english",
    "ask_policy",
    "discover",
    "gate",
    "grade",
    "grader_digest",
    "load_decisions",
    "load_queries",
    "load_scratch",
    "load_works",
    "measurement_policies",
    "needed_pairs",
    "pending",
    "pool",
    "refs_of",
    "scratch_texts",
    "write_pool",
]
