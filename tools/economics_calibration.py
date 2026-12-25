"""Measure what a turn costs, and derive the hold calibration from it (§18.5, §25.2).

```
uv run --env-file .env python -m tools.economics_calibration measure
uv run          python -m tools.economics_calibration derive
uv run          python -m tools.economics_calibration derive --check
```

**What a calibration is for.** A student is charged exactly what each call cost (§18.6); what a turn
*holds* before it starts is a prediction, sized to cover 97% of measured turns
(`eulen.accounts.pricing.holds.HOLD_QUANTILE`). The prediction comes from real turns, and this tool
is where they come from: `measure` puts the corpus threads through the shipping turn path at every
reasoning level the served model offers, with §25.2's stream collected in process and the post-turn
jobs driven the way `worker.py` drives them; `derive` turns what it collected into the calibration
record the product ships (`eulen/accounts/pricing/calibration/<provider>/<tier>/<model>.json`).

**Why the stream and not the ledger.** A turn's memory judge and title run after it
settles (§11.3) and are charged against its retention, so only the per-call stream has a
turn's whole cost in one place — the answer, the router, and the work after it.

**Tokens, never dollars.** The record holds every measured turn's token triple; holds are
priced from it at the instant they are taken, so a price change needs no re-measurement and
a model change needs a new one. `derive` reproduces the shipped record byte for byte from
the committed evidence, which is what makes the record checkable rather than trusted.

**What the record was measured under is part of the record.** `measure` records the
configuration the run used — `serving_configuration`'s settings and a digest of every
declared model-visible module (`_inputs`) — and `derive` copies it in unchanged. The
configuration is stated in `eval/economics/calibration.env`, which this job runs with
(`--env-file`) and `declared_configuration` reads back, so a record names the product it
describes rather than the machine that happened to produce it. A later change to any of
those inputs leaves the record self-consistent and wrong, which is why the suite compares
the record against the current tree and fails naming the record to re-measure.

**`derive --check` proves a record matches its evidence; the suite proves it matches the
product.** Alone, `--check` re-derives every committed record from the evidence the record
itself names and fails on one that differs, is filed under the wrong served model, or has no
evidence to derive from — with the served model read from the evidence's own `measure.json`,
never from the process's configuration, so the answer is the same on every machine. That
says nothing about whether the evidence still describes today's turns, which is what the
`inputs` comparison in `tests/` and the startup divergence report in `eulen.accounts.credits`
are for. §25.3's hold overrun rate remains the net under both.

**What `derive` does not do.** It sets nothing a student is charged. It writes the record
the holds read and a report of what those holds are at today's prices.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import io
import json
import random
import re
import subprocess
import sys
import tarfile
import tempfile
import traceback
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, Final

import httpx2

from config import Environment, described_environment, load_settings
from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.tinybird import build_cost_ledger_stream
from eulen.accounts.ledger import POST_TURN_PURPOSES
from eulen.accounts.models import Language, Role, User
from eulen.accounts.pricing.catalog import ModelKey, UnpricedModelError, default_catalog
from eulen.accounts.pricing.holds import (
    CALIBRATION_SCHEMA,
    HOLD_QUANTILE,
    HoldPolicy,
    calibration_path,
    committed_records,
    parse_calibration,
    quantile,
    serving_configuration,
)
from eulen.accounts.pricing.readiness import meter_for
from eulen.accounts.pricing.units import charge_credits, hold_credits
from eulen.accounts.reasoning import reasoning_levels
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import jobs as chat_jobs
from eulen.chat import service as chat_service
from eulen.chat.models import Generation
from eulen.chat.runtime import build_chat_runtime
from eulen.chat.streaming import EventKind
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.inference import wire
from eulen.inference.audience import Audience
from eulen.inference.runtime import build_inference_runtime
from eulen.knowledge.external import sanitize as boundary_sanitize
from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion import chunking, parsers
from eulen.knowledge.ingestion.runtime import build_ingestion_runtime
from eulen.knowledge.runtime import build_knowledge_runtime
from eulen.knowledge.sources import SourceKind
from tools import model_experience, thinking_effort
from tools.collector import COLLECTOR_TOKEN, Collector
from tools.evaluation import gold as gold_set
from tools.evaluation import tier1
from tools.scratch import ScratchDatabase, harness_redis

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "economics" / "holds"
"""Where the measurement the shipped record derives from lives. `eval/economics/` itself holds
the credit-model measurement (`REPORT.md`) that the holds replaced, which stays as it was
cited; a re-measurement replaces the files here, and the superseded ones are in history."""

ENVIRONMENT_FILE: Final = REPOSITORY_ROOT / "eval" / "economics" / "calibration.env"
"""The committed statement of the serving configuration a record is measured under.

The `calibrate` job runs `measure` and `derive` with `--env-file` pointed at it, and
`declared_configuration` is how the suite reads the same file to check the shipped record
against this product. One statement, two readers, so a calibration cannot be measured under
a configuration nobody can name afterwards.
"""


def declared_configuration(path: Path = ENVIRONMENT_FILE) -> dict[str, str]:
    """What `path` declares, as `AppSettings` field names, blank lines and `#` comments skipped.

    A reader rather than a second copy of the values: what the file says is what the job runs
    with, so a test that compares a record against this cannot pass while the job that produced
    it ran on something else.

    Field names rather than the file's variable names, because the caller applies this to a
    settings object — `model_copy` ignores a key that names no field, so returning `INFERENCE_MODEL`
    would silently check nothing. The two forms are the same word, which is what makes lowering the
    name here faithful rather than a translation.
    """
    declared: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, _, value = stripped.partition("=")
        declared[name.strip().lower()] = value.strip()
    return declared


RECONCILIATIONS: Final = DIRECTORY / "reconciled.json"
"""The registry modules whose file digest moved since the measurement without moving what they
send, each with the proof the suite executes (§25.2).

A module digest is taken over the whole file, so it moves for a docstring, a log line or a
dependency that leaves every byte a model reads exactly where it was. That coarseness is the
conservative direction and stays: an edit nobody has accounted for is still staleness, and
`derive --check` still refuses a measurement that does not match a record. What a whole-file
digest cannot express is the one thing merging independently validated work may legitimately
need — that a module changed *without* changing the turn — so that claim is made here, in the
open, and an entry only counts while the suite can execute its proof.

An entry names the digest the record holds and the digest the tree must have, both exactly, so
it goes stale by itself the moment either moves and cannot outlive the state it describes.
"""


def reconciliations() -> Mapping[str, Mapping[str, str]]:
    """The declared reconciliations, keyed by the module each is about; empty when there are none.

    Deliberately a reader and not a rule: what makes an entry good is a *proof*, and the proof
    is a test — this module does not decide, and must not, or the file would be a way to silence
    the staleness check. The suite reads it, runs each entry's proof, and fails when the proof
    does not hold.
    """
    if not RECONCILIATIONS.exists():
        return {}
    document: dict[str, Any] = json.loads(RECONCILIATIONS.read_text(encoding="utf-8"))
    modules = document.get("modules")
    if not isinstance(modules, dict):
        raise ValueError(f"{RECONCILIATIONS} has no `modules` mapping")
    return modules


DEFERRED_REMEASUREMENT: Final = DIRECTORY / "deferred_remeasurement.json"
"""A founder decision to carry the shipped record's staleness until a measurement is authorized.

Doubling the output caps (2026-11-05) makes every committed record stale in its `configuration`
half while no module has changed, and a record can only be made current by measuring again, which
costs provider spend. Re-measurement was therefore deferred explicitly, and the decision is
written down here rather than expressed as a lenient test: the file names the record it is about,
the record's digest, the configuration the record holds and the exact modules whose bytes have
moved, so it goes void by itself — a replaced record, a hand-edited deferral, or a third drifting
module all leave it describing a state this tree is no longer in, and the gate then fails as
before. It excuses nothing beyond that comparison: no other test reads it.
"""


def deferred_remeasurement() -> Mapping[str, Any] | None:
    """The declared deferral, or `None` when the shipped record's re-measurement is not deferred.

    A reader and not a rule, for the reason `reconciliations()` is one: whether the file still
    covers the tree is a question about the record and about git, which only the suite can answer.
    The shape is checked here so that a malformed file is a named error rather than a skip on a
    technicality.
    """
    if not DEFERRED_REMEASUREMENT.exists():
        return None
    document: dict[str, Any] = json.loads(DEFERRED_REMEASUREMENT.read_text(encoding="utf-8"))
    expected = {"record", "record_sha256", "configuration", "modules", "reason", "authorized_by"}
    if missing := expected - set(document):
        raise ValueError(f"{DEFERRED_REMEASUREMENT} does not name {sorted(missing)}")
    if not isinstance(document["configuration"], dict) or not isinstance(document["modules"], dict):
        raise ValueError(f"{DEFERRED_REMEASUREMENT} needs `configuration` and `modules` mappings")
    return document


EXIT_OK: Final = 0
EXIT_INCOMPLETE: Final = 1
EXIT_UNRUNNABLE: Final = 2


def measured_levels() -> tuple[str, ...]:
    """The reasoning levels a measurement runs by default: every level the served model
    offers (`config.base.inference_reasoning_levels`), each of which holds its own amount.

    A level, not the internal one alone: the internal level's calls are part of every turn's
    measured cost rather than a turn of their own. The evidence records the levels it measured
    under `dials`, and a record is keyed by exactly those (`calibration_record`)."""
    return reasoning_levels(load_settings(Environment.LOCAL)).levels


UNIT_ATTEMPTS: Final = 3
"""How many times a unit is run when the provider was unavailable for it, or answered nothing.

A multi-hour measurement must not be lost to a provider's bad minute, and a unit is a fresh
thread, so running it again measures the same turns. Two errors are repeated (`RETRIED`).
`provider_unavailable` is the bad minute. `empty_response` is a call that completed with no
answer text and no tool call. The student is charged nothing, the hold is released, and the
student's own message is kept so that their edit is the retry (`ErrorCode.EMPTY_RESPONSE`).
A turn that answered on its next attempt is therefore the turn a student pays for. Runs
41667618582 and 41691030415 each lost the whole measurement to one such turn. A unit that
failed any other way failed for a reason running it again would not change. Turns of an
attempt that failed are never indexed, so they cannot reach a record.

Three rather than two because the first full run lost a unit to a transient availability
failure twice in a row, and the cost of the third attempt is a rounding error against
losing the run: 1,476 calls measured three units per attempt, so even every unit retrying
twice would add a few percent, while a run that ends incomplete is four hours spent for
nothing and a measurement that cannot be calibrated from (`derive` refuses it)."""

PROVIDER_UNAVAILABLE: Final = "provider_unavailable"
EMPTY_RESPONSE: Final = "empty_response"
RETRIED: Final = tuple(f": {code}" for code in (PROVIDER_UNAVAILABLE, EMPTY_RESPONSE))
"""How a failure `UNIT_ATTEMPTS` repeats ends: `_run_unit` names a turn's error code last."""

DEFAULT_SEED: Final = 20260921
DEFAULT_CONCURRENCY: Final = 4

POST_TURN: Final = frozenset(purpose.value for purpose in POST_TURN_PURPOSES)
"""How a post-turn cost was recognised before the row said so itself.

Evidence measured from then on carries `post_turn` on every call (`CostEvent.post_turn`),
set by the path that charged it. This is the reading of evidence measured before that: the
purposes that only ever occur after a turn's answer. The memory embedding is not among them —
it shares `embedding` with an upload's chunks — which is exactly why the flag exists."""


@dataclass(frozen=True, slots=True)
class Unit:
    """One scenario, in one language, at one dial — one thread of dependent turns."""

    scenario_id: str
    language: str
    dial: str

    @property
    def key(self) -> str:
        return f"{self.scenario_id}|{self.language}|{self.dial}"


class _Enqueued:
    """The worker's queue, as far as one turn is concerned: it records the jobs instead.

    The harness has the jobs but no broker — the runtime it builds is given `None` — so a
    turn it drives would dispatch its post-turn work into nothing, and the measurement would
    be of a turn that never did it. Standing this in for the pool keeps the dispatch where
    production puts it: `extract_memory` enqueues the fact's embedding rather than making
    the call itself (§11.4), so what the harness measures is what the enqueue names rather
    than a list kept here that could drift from it.
    """

    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[str, ...], dict[str, Any]]] = []

    async def enqueue_job(
        self, name: str, *arguments: str, _queue_name: str | None = None, **options: Any
    ) -> None:
        self.jobs.append((name, arguments, options))


POST_TURN_JOBS: Final[dict[str, Callable[..., Awaitable[str]]]] = {
    "embed_memory": chat_jobs.embed_memory
}
"""Every job a turn enqueues for after itself, by the name it is enqueued under.

Only one, because the harness calls the others itself: `_follow_up` enqueues the memory judge, the
work record and the title after the conductor closes a turn, and the harness drives a turn without
the conductor (`_run_unit`). What the judge then enqueues — the embedding of the fact it stored — is
the queue's to run, and no harness call stands in for it.

A name missing here is a job production runs and the measurement would not, which is the
one failure this harness must never make quietly: `_drive_post_turn` raises rather than
skipping it. Whoever adds a post-turn job that a turn dispatches adds it here too."""


async def _drive_post_turn(context: dict[str, Any], queued: _Enqueued) -> None:
    """Run what a turn enqueued, as the worker would, including anything those jobs enqueue."""
    while queued.jobs:
        name, arguments, options = queued.jobs.pop(0)
        job = POST_TURN_JOBS.get(name)
        if job is None:
            raise RuntimeError(
                f"A turn enqueued {name!r}, which this harness cannot drive; its cost would "
                "be missing from the measurement."
            )
        await job(context, *arguments, **options)


async def _run_unit(
    runtime: Any,
    database: Database,
    *,
    unit: Unit,
    scenario: dict[str, Any],
    user_id: uuid.UUID,
) -> tuple[list[dict[str, Any]], str | None]:
    """One thread's turns and the post-turn work each of them causes.

    The turns are driven through `prepare`/`run` — what `chat/router.py` calls — and then
    `extract_memory`, `maintain_work_record` and `generate_title` are invoked with the runtime
    `worker.py` hands them, followed by whatever they enqueued (`_drive_post_turn`).
    `generate_title` guards on `thread.title_generated`, so calling it after every turn is what the
    router does rather than an approximation of it: the job itself decides that only the first turn
    pays for a title. The fact's embedding is enqueued by the judge and never called directly, so it
    reaches the measurement only through that queue.
    """
    async with database.session() as session:
        user = await session.get(User, user_id)
        if user is None:
            return [], f"{unit.key}: the evaluation account is missing"
        thread = await chat_service.create_thread(session, user_id)
        subscription = await resolve_subscription(session, user_id)
        session.expunge(user)
        session.expunge(thread)
        session.expunge(subscription)

    index: list[dict[str, Any]] = []
    for turn in scenario["turns"]:
        async with database.session() as session:
            path = await chat_service.active_path(session, thread.id)
            parent = path[-1] if path else None
            if parent is not None:
                session.expunge(parent)

        prepared = await runtime.runner.prepare(
            user=user,
            thread=thread,
            content=turn[unit.language],
            university=scenario["university"],
            major=scenario["major"],
            parent=parent,
            idempotency_key=None,
        )
        async for event in runtime.runner.run(prepared, subscription):
            if event.kind is EventKind.ERROR:
                return index, f"{unit.key} turn {turn['n']}: {event.data.get('code', 'unknown')}"

        # The post-turn work is what the retention pays for, and part of it is work another
        # part dispatches: the judge enqueues the embedding of the fact it stored (§11.4)
        # instead of making the call. The queue is this process's own so that the calls the
        # measurement attributes to the turn are the ones production would make, taken from
        # the places production takes them.
        queued = _Enqueued()
        context = {chat_jobs.STATE_KEY: replace(runtime, queue=queued, queue_of=lambda name: name)}
        await chat_jobs.extract_memory(context, str(prepared.user_message_id))
        async with database.session() as session:
            generation = await session.get(Generation, prepared.generation_id)
            reservation_id = generation.reservation_id if generation is not None else None
            answer_id = generation.message_id if generation is not None else None
        if answer_id is not None:
            # The job itself decides whether the record is due, as `generate_title` decides
            # whether a title is: calling it after every turn is what `conclude` does.
            await chat_jobs.maintain_work_record(context, str(answer_id))
            await chat_jobs.generate_title(context, str(answer_id))
        await _drive_post_turn(context, queued)
        if reservation_id is None:
            return index, f"{unit.key} turn {turn['n']}: the turn settled without a reservation"

        index.append(
            {
                "reservation_id": str(reservation_id),
                "unit": unit.key,
                "scenario_id": unit.scenario_id,
                "family": scenario["family"],
                "split": scenario["split"],
                "language": unit.language,
                "dial": unit.dial,
                "turn": turn["n"],
                "thread_id": str(thread.id),
            }
        )
    return index, None


def _revision() -> dict[str, Any]:
    """The commit a measurement ran from, and whether the tree differed from it.

    Read before the run writes anything into the tree, so the evidence's own files are not
    what makes it `dirty`. `None` where git cannot say, which a reader must not mistake for
    a clean tree.
    """

    def git(*arguments: str) -> str:
        return subprocess.run(
            ["git", *arguments],
            cwd=REPOSITORY_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    try:
        return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain"))}
    except (OSError, subprocess.CalledProcessError):
        return {"commit": None, "dirty": None}


def _origin(error: BaseException) -> str:
    """Where in the product an exception came from, so a failed unit names the call that
    failed and not only what it raised; empty where no frame is the product's."""
    for frame in reversed(traceback.extract_tb(error.__traceback__)):
        try:
            relative = Path(frame.filename).resolve().relative_to(REPOSITORY_ROOT)
        except ValueError:
            continue
        if relative.parts[0] == "eulen":
            return f" (at {relative.as_posix()}:{frame.lineno} in {frame.name})"
    return ""


def _modules() -> list[dict[str, str]]:
    """Every declared model-visible module and its digest, read from the working tree.

    The registry `[tool.eulen.model_experience]` already names exactly the modules that
    author or size what reaches a model, and `tools.model_experience` is what reads it, so a
    module added there enters this fingerprint in the same commit that requires it to declare
    its token cost. Taken over LF-normalised bytes, as `tools.paths.fingerprint` is, so a
    Windows checkout hashes a committed file the same as every other.
    """
    return [
        {
            "path": module.relative_to(REPOSITORY_ROOT).as_posix(),
            "sha256": hashlib.sha256(module.read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
        }
        for module in model_experience.declared_modules(REPOSITORY_ROOT)
    ]


def _routing_sends(module: Any) -> dict[str, Any]:
    """The four things `eulen/knowledge/routing.py` puts in front of a model, and what it returns.

    The classification request is assembled by its caller, so what this module contributes is
    the schema that travels in `response_format`, the instruction in both its forms, the source
    menu, and the decision the turn's retrieval then reads.
    """
    kinds = tuple(SourceKind)
    return {
        "schema": module.RoutingDecision.model_json_schema(),
        "instruction": module.instruction(kinds, escalation=False),
        "instruction_escalated": module.instruction(kinds, escalation=True),
        "source_menu": module.source_menu(kinds),
        "decision_json": module.as_json(
            module.RoutingDecision(
                needs_retrieval=True, detected_language="ar", retrieval_terms=["term"]
            )
        ),
    }


def _structured_sends(module: Any) -> dict[str, Any]:
    """What `eulen/inference/structured.py` puts in front of a model.

    Every structured call appends one user message, the instruction over the response model's
    schema, and asks for a JSON object. Those two constants are everything the module authors.
    """
    return {
        "instruction": module.SCHEMA_INSTRUCTION,
        "response_format": module.JSON_OBJECT_FORMAT,
    }


_CITED_ANSWERS: Final = (
    'Mitosis "keeps the chromosome number" [1] and meiosis "halves it" [2, p. 14].',
    "الانقسام «يحافظ على عدد الصبغيات» [1، ص 3] و“يختزل” [2] بينما «بلا مرجع» ليس استشهادًا.",
    'A term in "scare quotes" stays, and so does a bare [3].',
)
"""Answers in every citation form the module parses, a quotation with no number it must leave
alone, and a bare number it must remove (`strip_bare`, since 2026-10-23)."""


def _citations_sends(module: Any) -> dict[str, Any]:
    """What `eulen/knowledge/citations.py` puts in front of a model.

    One string directly: the corrective instruction a failed verification appends. And one
    indirectly: the answer a turn releases is the parsed and stripped text, and that text is
    the conversation history every later turn sends, so how the module reads and removes a
    citation is part of what a model reads. Which citations are *recorded* is not — the rows
    are read by the thread's sources, the exports and the metrics, never by a prompt.
    """
    return {
        "instruction": module.CORRECTIVE_INSTRUCTION,
        # The failed citations a retry names, one of each kind, the passage words it offers for a
        # near miss, and what it says of a quotation the passage holds nothing like, where the
        # module lists them.
        "named": (
            module.corrective(
                [
                    *(
                        module.Citation(
                            "cells divide into two daughter cell",
                            1,
                            3 if verdict is module.Verdict.PAGE_MISMATCH else None,
                            (0, 1),
                            verdict=verdict,
                        )
                        for verdict in module.Verdict
                        if verdict is not module.Verdict.VERIFIED
                    ),
                    module.Citation(
                        "photosynthesis fixes carbon in the stroma",
                        1,
                        None,
                        (0, 1),
                        verdict=module.Verdict.QUOTE_NOT_FOUND,
                    ),
                ],
                [
                    module.Passage(
                        chunk_id=uuid.UUID(int=1),
                        document_id=uuid.UUID(int=2),
                        document_title="Cell Biology",
                        text="In mitosis, cells divide into two daughter cells alike.",
                        disclosure="course material",
                        score=1.0,
                    )
                ],
            )
            if hasattr(module, "closest")
            else None
        ),
        "released": [
            {
                "citations": [
                    [citation.quote, citation.index, citation.page, list(citation.span)]
                    for citation in module.extract(answer)
                ],
                "uncited": module.strip_all(answer),
                # What a verified answer releases: its bare numbers removed, where the module
                # removes them.
                "verified": module.strip_bare(answer) if hasattr(module, "strip_bare") else None,
            }
            for answer in _CITED_ANSWERS
        ],
    }


_PAGE_SHAPES: Final = (
    (
        "https://example.edu/mitosis",
        "<html><head><title>Cell Division</title>"
        '<meta name="description" content="How cells divide."></head>'
        "<body><article><h1>Mitosis and meiosis</h1>"
        "<p>Mitosis keeps the chromosome number and meiosis halves it, which is why the two "
        "divisions are read as one cycle.</p>"
        "<p>Prophase, metaphase, anaphase and telophase name the stages of the first division, "
        "and the second has no S phase at all.</p>"
        "</article></body></html>",
    ),
    (
        "https://example.edu/fragmented",
        "<html><body><div><div><p>The mitochondrion is the site of oxidative "
        "phosphorylation.</p></div></div></body></html>",
    ),
    (
        "https://example.edu/plain",
        "<html><body><p>Glycolysis yields two pyruvate.</p></body></html>",
    ),
)
"""Three page shapes the surface is read over: meta and structured content, content buried in
nesting with no title, and a page short of `MINIMUM_DOCUMENT_CHARACTERS`.

The pages are fixed here rather than fetched, so the surface is recomputed without a network
and the same digest is reached from any revision that sends the same thing. They exercise what
`boundary.py` puts in front of a model — the extraction pass chosen, the text it produced, the
title, and how the text is chunked — over the shapes a real page arrives in.
"""


def _boundary_sends(module: Any) -> dict[str, Any]:
    """What `eulen/knowledge/external/boundary.py` puts in front of a model.

    The module authors no strings of its own, so what it sends is what it decides anyway: the
    text and chunks every external passage is taken from, and the title a citation is recorded
    with. Its own sanitiser runs first, as it does on the production path. How a page was
    fetched, and the verdicts that decide whether it becomes a document at all, are not
    model-facing.
    """
    lookup = module.sanitize.sanitize if hasattr(module, "sanitize") else boundary_sanitize.sanitize
    return {
        "pages": {
            url: {
                "title": module._title(lookup(markup), url),
                "text": text,
                "chunks": [list(chunk) for chunk in module.chunk_text(text)],
                "chunk_count": len(module.chunk_text(text)),
            }
            for url, markup in _PAGE_SHAPES
            for text in [module._extract_text(lookup(markup), url)[0]]
        }
    }


_RECAP_WEEKS: Final = (
    {
        "week_start": date(2026, 9, 28),
        "week_end": date(2026, 10, 4),
        "days_studied": 5,
        "turns": 42,
        "streak_days": 12,
        "topics": ("Cell division", "الكيمياء العضوية"),
        "task_results": ("Two new papers on CRISPR delivery",),
        "milestones": (7,),
    },
    {
        "week_start": date(2026, 9, 28),
        "week_end": date(2026, 10, 4),
        "days_studied": 1,
        "turns": 1,
        "streak_days": 1,
        "topics": (),
        "task_results": (),
        "milestones": (),
    },
)
"""Two weeks the recap is phrased over: every optional fact present, and none of them."""


def _recap_sends(module: Any) -> dict[str, Any]:
    """What `eulen/retention/recap.py` puts in front of a model.

    One call, the weekly phrasing request: its message array as the wire carries it, its
    purpose and its reasoning effort, in both languages. How the returned paragraph is cleaned
    decides what is stored and shown, never what a later call sends.
    """
    return {
        language.value: [
            {
                "messages": wire.serialise(request.messages, attachment_byte_budget=0),
                "purpose": request.purpose.value,
                "effort": request.effort,
            }
            for week in _RECAP_WEEKS
            for request in [
                module.build_request(
                    module.Facts(**week),
                    language,
                    reasoning_levels(load_settings(Environment.TEST)),
                )
            ]
        ]
        for language in Language
    }


_CHUNKED_SENTENCES: Final = tuple(
    f"Stage {number} of the cycle {'keeps' if number % 2 else 'halves'} the chromosome number"
    f"{', which the next stage reads' * (number % 6)}. "
    for number in range(1, 61)
)
"""Distinct sentences of uneven length (about 50 to 190 characters), so a moved boundary, or an
overlap budget that now does or does not carry a paragraph forward, moves the text."""


def _chunked_documents() -> tuple[tuple[str, parsers.ParsedDocument], ...]:
    """Three documents the chunker is read over: two born-digital pages with headings, a paragraph
    long enough to be split and a run of short paragraphs the overlap carries forward, an Arabic
    page, and a document with no pages at all (a DOCX's shape)."""
    long_paragraph = "".join(_CHUNKED_SENTENCES)

    def block(
        text: str, *, kind: parsers.BlockKind = parsers.BlockKind.TEXT, page: int | None = None
    ) -> parsers.ParsedBlock:
        # A block on a page carries its rectangle (§10.4); the chunker reads neither as text.
        bbox = Rect(top=0.1, left=0.1, width=0.8, height=0.2) if page is not None else None
        return parsers.ParsedBlock(text, kind=kind, page=page, bbox=bbox)

    return (
        (
            "en",
            parsers.ParsedDocument(
                pages=(
                    parsers.ParsedPage(
                        number=1,
                        blocks=(
                            block("Cell division", kind=parsers.BlockKind.HEADING, page=1),
                            block(long_paragraph, page=1),
                        ),
                    ),
                    parsers.ParsedPage(
                        number=2,
                        blocks=(
                            block("Prophase", kind=parsers.BlockKind.HEADING, page=2),
                            *(block(sentence, page=2) for sentence in _CHUNKED_SENTENCES[:30]),
                        ),
                    ),
                ),
                page_count=2,
            ),
        ),
        (
            "ar",
            parsers.ParsedDocument(
                pages=(
                    parsers.ParsedPage(
                        number=1,
                        blocks=(
                            block("الانقسام الخلوي", kind=parsers.BlockKind.HEADING, page=1),
                            block("يحافظ الانقسام المتساوي على عدد الصبغيات. " * 30, page=1),
                        ),
                    ),
                ),
                page_count=1,
            ),
        ),
        (
            "en",
            parsers.ParsedDocument(
                blocks=(
                    block("A note without pages", kind=parsers.BlockKind.HEADING),
                    block("".join(_CHUNKED_SENTENCES[10:22])),
                ),
            ),
        ),
    )


def _chunking_sends(module: Any) -> dict[str, Any]:
    """What `eulen/knowledge/ingestion/chunking.py` puts in front of a model.

    The text of every passage a document is retrieved as, the page a citation names and the
    order a document is read back in — its boundaries and its overlap included, because they
    decide how many tokens a passage carries. Quality flags are not here: a model never reads
    one, and how they rank a candidate is `ranking.py`'s, which declares nothing to a model.
    """
    return {
        "documents": [
            [
                {"text": piece.text, "order": piece.order_index, "page": piece.page}
                for piece in module.chunk(document, language=language)
            ]
            for language, document in _chunked_documents()
        ]
    }


_PROFILES: Final[tuple[dict[str, Any], ...]] = (
    {
        "display_name": "Rana",
        "audience": Audience(
            role=Role.STUDENT,
            university="Jordan University",
            major="Pharmacy",
            academic_year=2,
            country="Jordan",
        ),
        "residence": "Irbid",
        "course": ("This conversation is about the course Pharmacology (PHA 201).",),
        "mentioned": ("Biochemistry (PHA 110)",),
        "grading": "At Jordan University, a course is passed at 50 out of 100.",
    },
    {"audience": Audience(major="Pharmacy")},
    {"audience": Audience(university="Jordan University")},
    {"audience": Audience(major="Pharmacy", university="Jordan University")},
    {},
)
"""Every shape `Profile.lines()` phrases: all of its fields at once, the major and the
university each alone and together, and the empty profile that yields no region B at all."""

_PARTICIPANTS: Final = (
    {"label": "Rana", "role": "owner", "started_thread": True, "asking": True},
    {"label": "Yousef", "role": "contributor"},
    {"label": "Sara", "role": "reader", "started_thread": True},
    {"label": "Omar", "role": "contributor", "asking": True},
)
"""Every note a participant line can carry, so each combination is phrased once."""

_MANY_PARTICIPANTS: Final = tuple(
    {"label": f"member {index}", "role": "reader"} for index in range(52)
)
"""More than `MAX_LISTED_PARTICIPANTS`, so the overflow summary is exercised rather than
only the cap that produces it."""

_CLOCK_INSTANT: Final = datetime(2026, 3, 15, 14, 37, tzinfo=UTC)
"""One instant, so the clock fixtures differ only in the zone — the one thing they exist
to vary."""


def _context_sends(module: Any) -> dict[str, Any]:
    """What `eulen/inference/context.py` puts in front of a model (§8.2, §8.3, §16.5.1).

    Every framing string this module authors, as its own builders compose it: region B in
    both of its shapes — the private block one student gets alone, and the shared block
    whose first half the whole group reads and whose second is marked private to the
    asker — region C with and without a compaction summary, the turn's clock line, and the
    `[from …]` mark a shared history carries. The fixtures reach every branch those
    builders have, including the zone that does not resolve and the crowd past the
    listing cap, so a sentence added to any of them moves this digest while a docstring
    rewritten beside them does not.

    The three caps that bound how much of somebody else's content reaches a model are
    named as bounds: `MEMORY_TOP_K` and `VERBATIM_TAIL` are applied before this module is
    ever called, so no fixture can exercise them, while `MAX_LISTED_PARTICIPANTS` is
    exercised by the crowd above and is recorded anyway because it is a cap a reader of
    this surface will want to see stated.

    Not here, and each for its own reason: `assemble`'s priority order and the budget
    arithmetic beneath it emit no text of their own and are sized by the configuration the
    record carries beside the modules; region A is `prompt.py`'s, the retrieved-passage
    block is `knowledge/passages.py`'s, and how a message is carried is `wire.py`'s —
    three modules that declare their own surface.
    """
    profiles = [module.Profile(**shape) for shape in _PROFILES]
    full, major_only, university_only, both, _bare = profiles
    participants = tuple(module.Participant(**shape) for shape in _PARTICIPANTS)
    crowd = tuple(module.Participant(**shape) for shape in _MANY_PARTICIPANTS)

    def content(message: Any) -> str | None:
        return None if message is None else message.content

    return {
        "bounds": {
            "memory_top_k": module.MEMORY_TOP_K,
            "verbatim_tail": module.VERBATIM_TAIL,
            "max_listed_participants": module.MAX_LISTED_PARTICIPANTS,
        },
        "profile_lines": [list(profile.lines()) for profile in profiles],
        "attributed": [
            module.attributed("ما هو الانقسام؟", "Rana"),
            module.attributed("Where am I?", "Rana"),
        ],
        "region_b_private": [
            content(module.region_b(profile, memories, situation))
            for profile, memories, situation in (
                (
                    full,
                    ("Prefers worked examples.",),
                    module.Situation(redirected_by="Yousef"),
                ),
                (full, (), None),
                (module.Profile(), ("Prefers worked examples.",), None),
                (module.Profile(), (), module.Situation(redirected_by="Yousef")),
                (module.Profile(), (), None),
                (major_only, (), None),
                (university_only, (), None),
                (both, (), None),
            )
        ],
        "region_b_shared": [
            content(module.region_b(profile, (), situation))
            for profile, situation in (
                (
                    full,
                    module.Situation(
                        group="Pharmacology 201 study group",
                        participants=participants,
                        asker="Rana",
                        redirected_by="Yousef",
                    ),
                ),
                (
                    full,
                    module.Situation(
                        group="Pharmacology 201 study group",
                        participants=participants,
                    ),
                ),
                (
                    module.Profile(),
                    module.Situation(
                        group="Pharmacology 201 study group",
                        participants=participants,
                        asker="Rana",
                    ),
                ),
                (
                    full,
                    module.Situation(
                        group="A very large cohort",
                        participants=crowd,
                        asker="Rana",
                    ),
                ),
            )
        ],
        "history": [
            [
                {"role": str(message.role), "content": message.content}
                for message in module.history(messages, summary)
            ]
            for messages, summary in (
                (
                    (
                        module.Message.user("ما هو الانقسام؟"),
                        module.Message.assistant("الانقسام هو ..."),
                        module.Message.user("And meiosis?"),
                    ),
                    None,
                ),
                (
                    (module.Message.user("And meiosis?"),),
                    "The student asked how mitosis and meiosis differ.",
                ),
            )
        ],
        "clock": [
            content(module.clock_message(module.Moment(at=at, timezone_name=zone)))
            for at, zone in (
                (_CLOCK_INSTANT, None),
                (_CLOCK_INSTANT, "UTC"),
                (_CLOCK_INSTANT, "Asia/Amman"),
                (_CLOCK_INSTANT, "Not/AZone"),
            )
        ],
    }


_SOURCE_FILES: Final[tuple[tuple[str, str], ...]] = (
    (
        "python",
        '"""A module."""\n\nimport math\n\n\n# The area of a ring.\n@cache\n'
        "def ring(outer, inner):\n    big = math.pi * outer**2\n\n"
        "    return big - math.pi * inner**2\n\n\nclass Circle:\n"
        + "".join(
            f"    def scaled_{index}(self, factor):\n        radius = self.radius * factor\n\n"
            f"        return Circle(radius + {index})\n\n"
            for index in range(24)
        ),
    ),
    (
        "markdown",
        "[ref]: https://example.org/a\n\n# Mitosis\n\nCells divide in four phases.\n\n"
        "```python\ndef phase(cell):\n\n    return cell.split()\n```\n\n"
        "- prophase\n  - chromatin condenses\n- metaphase\n",
    ),
    ("source", "server:\n  port: 80\n\n  host: example\n  limits:\n    cpu: 2\n"),
    ("python", 'def unfinished(value):\n    first = value\n\n    return """never closed\n'),
    (
        "go",
        "package main\n\ntype Service struct {\n"
        + "".join(
            f"\t// Scale{index} scales by {index}.\n"
            f"\tfunc (s *Service) Scale{index}(v int) int {{\n"
            f"\t\traw := `}} {{`\n\n\t\treturn v * {index}\n\t}}\n\n"
            for index in range(24)
        )
        + "}\n",
    ),
    (
        "script",
        "function match(value) {\n  const opener = /[{(]/;\n\n  return `${value} }` + '}';\n}\n\n"
        "const next = () => {\n  return 1;\n};\n",
    ),
    (
        "rust",
        "fn longest<'a>(a: &'a str, b: &'a str) -> &'a str {\n    let raw = r#\"} {\"#;\n\n"
        "    if a.len() > b.len() { a } else { b }\n}\n",
    ),
    (
        "c_like",
        "int close(void) {\n    char brace = '}';\n\n    return puts(\"}\");  /* { */\n}\n",
    ),
    (
        "jvm",
        'class Shapes {\n    String block() {\n        String t = """\n  } {\n  """;\n\n'
        "        return t;\n    }\n}\n",
    ),
    ("php", "<?php\n\nfunction render($x) {\n    # {\n\n    return '}';\n}\n"),
    ("css", '.quote::after {\n  content: "}";\n\n  color: red;\n}\n'),
    ("c_like", "int broken(void) {\n    if (x) {\n\n    return 1;\n}\n"),
)
"""The files `source.py` is read over: a Python module with a decorated, commented function
and a class longer than a chunk, a Markdown file with a reference definition, a heading, a
paragraph, a fenced block and a nested list, an indented YAML file, and a Python file the
tokenizer refuses; then one file per bracket family, holding brackets in each string and
comment form that family has (the Go one longer than a chunk, so divided at its members), and
a C file whose brackets do not balance — one per branch the module takes."""


def _source_sends(module: Any) -> dict[str, Any]:
    """What `eulen/knowledge/ingestion/source.py` puts in front of a model.

    The blocks each file is divided into, with the kind the chunker reads them as: the units
    `chunking.py` packs, and therefore where every passage of a text-route upload begins and
    ends. Which syntax a file is read along is part of it, so the type-and-name decision is
    recorded too.
    """
    syntaxes = {syntax.value: syntax for syntax in parsers.TextSyntax}
    return {
        "files": [
            [
                {"text": block.text, "kind": block.kind.value}
                for block in module.structured_blocks(
                    text, syntaxes[syntax], target_characters=chunking.DEFAULT_CHARACTERS
                )
            ]
            for syntax, text in _SOURCE_FILES
        ],
        "syntax": {
            f"{mime} {name}": module.syntax_for(mime, name).value
            for mime in ("text/plain", "text/markdown", "text/x-source")
            for name in (
                "notes.md",
                "solver.py",
                "config.yaml",
                "main.go",
                "app.tsx",
                "lib.rs",
                "Main.kt",
                "vector.hpp",
                "index.php",
                "site.css",
                "deploy.sh",
                None,
            )
        },
    }


class _Composed(Exception):  # noqa: N818 - a signal, not a failure
    """A request has been composed, and no provider is called in a surface."""


def _council_sends(module: Any) -> dict[str, Any]:
    """What `eulen/agent/council.py` puts in front of a model (§13.2, §13.3).

    Every request of one session, in both languages, as the session's own methods compose them
    from literal takes and reviews. Each method stops at its call, so nothing is sent and nothing
    is stored. What a session holds is not here, because no model ever reads it.
    """

    requests: list[Any] = []

    async def complete(request: Any) -> None:
        requests.append(request)
        raise _Composed

    async def check() -> None:
        return None

    panelists = len(module.PANELIST_ROLES)
    takes = [f"take {position}" for position in range(panelists)]
    reviews = [f"review {position}" for position in range(panelists)]
    sent: dict[str, Any] = {}
    for language in (Language.EN, Language.AR):
        execution = object.__new__(module._Execution)
        execution.turn = SimpleNamespace(complete=complete)
        execution.guard = SimpleNamespace(check=check)
        execution.prefix = (module.region_a(language), wire.Message.user("the question"))
        for call in (
            *(execution._take(index, "high") for index in range(panelists)),
            *(execution._review(index, "high", takes) for index in range(panelists)),
            execution._synthesise("high", takes, reviews),
        ):
            try:
                call.send(None)
            except _Composed:
                continue
        sent[language.value] = [
            {
                "messages": wire.serialise(request.messages, attachment_byte_budget=0),
                "purpose": request.purpose.value,
                "effort": request.effort,
            }
            for request in requests
        ]
        requests.clear()
    return sent


_MODEL_FACING: Final[dict[str, Callable[[Any], dict[str, Any]]]] = {
    "eulen/agent/council.py": _council_sends,
    "eulen/knowledge/routing.py": _routing_sends,
    "eulen/inference/structured.py": _structured_sends,
    "eulen/knowledge/citations.py": _citations_sends,
    "eulen/knowledge/external/boundary.py": _boundary_sends,
    "eulen/retention/recap.py": _recap_sends,
    "eulen/knowledge/ingestion/chunking.py": _chunking_sends,
    "eulen/inference/context.py": _context_sends,
    "eulen/knowledge/ingestion/source.py": _source_sends,
}
"""What each module a reconciliation covers sends, as the proof recomputes it.

Only a module that a reconciliation names needs an entry. A reconciliation whose module has
none is refused rather than trusted, because the whole point of `reconciled.json` is that its
claim is executed — an entry that could not be recomputed would be a promise, not a proof. A
module that decides how much of somebody else's page reaches a model declares its surface
through the same functions its own path uses, which is why `boundary.py` names it.
"""


def _model_facing_surface(path: str) -> str | None:
    """The digest of what `path` sends to a model, or `None` where nothing extracts it.

    Taken from the module rather than from its source, so an edit that changes what a model
    reads changes this and one that does not leaves it where it was. That distinction is exactly
    what a whole-file digest cannot make, and why a reconciliation has to state it.
    """
    extract = _MODEL_FACING.get(path)
    if extract is None:
        return None
    module = importlib.import_module(path.removesuffix(".py").replace("/", "."))
    return hashlib.sha256(
        json.dumps(extract(module), sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


_SURFACE_AT_REVISION_CHILD: Final = """
import importlib
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
path = sys.argv[2]
sys.path.insert(0, str(root))
calibration = importlib.import_module("tools.economics_calibration")
print(json.dumps({"surface": calibration._model_facing_surface(path)}))
"""
"""What a child process runs to score one module as a past revision sent it.

A child, never the session: importing a past revision replaces `eulen` and `tools` wholesale
in `sys.modules`, and a pytest session holds live references to both.
"""

_CHILD_VARIABLE_NAMES: Final[tuple[str, ...]] = (
    "PATH",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "PATHEXT",
    "COMSPEC",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PYTHONIOENCODING",
    "PYTHONUTF8",
)
"""The names the scoring child's environment may hold: enough to start an interpreter, nothing more.

Handed to `config.described_environment`, which is the one place this process reads its own
environment (§30.3) — an allowlist rather than a list of variables to strip, because settings
are added over time and the next credential added would otherwise be inherited without anyone
deciding it should be. A name this tuple does not hold is absent.
"""

_CHILD_ENVIRONMENT: Final[dict[str, str]] = described_environment(only_names=_CHILD_VARIABLE_NAMES)
"""The environment the scoring child runs in.

The child **imports a past revision's code and runs its extractors**, and that revision is
any ancestor of HEAD — so a commit reachable from a pull request's history reaches this
process, and in the gate it would otherwise inherit every credential the job exports. The
allowlist above is what it holds instead, and the default is that a name the child did not
ask for is one it cannot read.

What the child needs is nothing but an interpreter: the extractors are pure functions over a
module and their fixtures are literals in this file, so no configuration belongs to the
computation. A revision that reads a credential while scoring fails here rather than being
scored with one.
"""


_IMPORT_DATA: Final = (
    "eulen/inference/tokenizer_cache",
    "eulen/inference/assets/deepseek_v4_tokenizer.zip",
)
"""The data `surface_at_revision` materialises: the tokenizer a revision's own import reads —
DeepSeek's published tokenizer (`eulen.inference.tokens.TOKENIZER_ARCHIVE`) from 2026-12-15, and
the rank file of the stand-in encoding revisions before it counted with."""


def surface_at_revision(path: str, commit: str) -> str | None:
    """The model-facing digest `path` sent at `commit`, recomputed rather than believed.

    A reconciliation claims the module *sent* then what it sends now. What it sent is a property
    of that revision's whole tree — the module and the helpers its extractor reads — so this
    scores `path` against the tree's own `_model_facing_surface`, not today's. Scoring the old
    module with today's definition would attribute a change in the definition to the module, and
    could pass a reconciliation that ought to fail. When the definition itself moves, existing
    entries fail and are re-derived here: a changed definition is a changed question.

    `commit` must name a commit reachable from HEAD, so an entry can only ever point at a
    revision this history was measured at.

    Only the revision's Python sources are materialised, and its tokenizer where the revision
    ships one (`_IMPORT_DATA`). A surface is computed by importing modules and running
    extractors whose fixtures are literals in this file, so no corpus, asset or cached model
    belongs to the computation — and this repository carries hundreds of megabytes of them. The
    tokenizer is the exception because importing a recent tree needs it: `eulen.services.skills`
    counts its skills' tokens at import, and without it every revision since could not be
    scored at all. A revision that reads any other data file while scoring fails here rather
    than quietly being scored from a partial tree.
    """

    def git(*arguments: str) -> bytes:
        return subprocess.run(
            ["git", *arguments],
            cwd=REPOSITORY_ROOT,
            capture_output=True,
            check=True,
        ).stdout

    try:
        resolved = git("rev-parse", "--verify", f"{commit}^{{commit}}").decode().strip()
    except subprocess.CalledProcessError as error:
        # The whole gate died here as a bare exit 128 when CI's checkout did not carry the
        # revision: the name of what was missing was in a subprocess traceback rather than
        # in the failure. A proof that cannot see its revision is a fact about the checkout,
        # and the reader is told which it is.
        raise ValueError(
            f"{commit} is not in this checkout's history, so its surface cannot be recomputed "
            f"from it: a shallow clone does not carry that revision — fetch it, or re-measure "
            f"and record the revision the new measurement was taken at"
        ) from error
    if (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", resolved, "HEAD"],
            cwd=REPOSITORY_ROOT,
            capture_output=True,
        ).returncode
        != 0
    ):
        raise ValueError(
            f"{commit} is not an ancestor of HEAD, so nothing in this history was measured there"
        )

    # Named only where the revision has it: `git archive` refuses a path that matches nothing.
    data = [item for item in _IMPORT_DATA if git("ls-tree", resolved, "--", item).strip()]
    blob = git("archive", resolved, "--", "*.py", *data)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
            sources = (
                member
                for member in archive.getmembers()
                if member.isfile()
                and (
                    member.name.endswith(".py")
                    or any(
                        member.name == item or member.name.startswith(f"{item}/")
                        for item in _IMPORT_DATA
                    )
                )
            )
            archive.extractall(root, filter="data", members=sources)
        result = subprocess.run(
            [sys.executable, "-c", _SURFACE_AT_REVISION_CHILD, str(root), path],
            cwd=root,
            capture_output=True,
            text=True,
            env=_CHILD_ENVIRONMENT,
        )
    if result.returncode != 0:
        raise RuntimeError(f"scoring {path} as it was at {commit} failed: {result.stderr}")
    verdicts = [line for line in result.stdout.splitlines() if line.strip()]
    if not verdicts:
        raise RuntimeError(f"scoring {path} as it was at {commit} produced no verdict")
    surface: str | None = json.loads(verdicts[-1])["surface"]
    return surface


def _inputs(settings: AppSettings) -> dict[str, Any]:
    """What the evidence was measured under: the serving configuration, and the modules.

    Recorded by `measure` into `measure.json` and copied verbatim into the record by
    `derive`, so the record describes the product it was measured from and a later change
    to either half is a fact a reader can check rather than a hope.
    """
    return {"configuration": serving_configuration(settings), "modules": _modules()}


MEASUREMENT_WINDOWS: Final[dict[str, float]] = {
    "credits_max_5h": 1_000_000.0,
    "credits_max_5d": 1_000_000.0,
    "web_search_credits_max_5h": 1_000_000.0,
    "web_search_credits_max_5d": 1_000_000.0,
}
"""Windows no measurement can reach. The accounts a measurement runs under are on Max."""


@dataclass(frozen=True, slots=True)
class Kept:
    """What a resumed measurement keeps from the run it resumes: every unit that completed,
    its turns, and every call those turns made."""

    run: str | None
    units: frozenset[str]
    turns: tuple[dict[str, Any], ...]
    calls: tuple[dict[str, Any], ...]


_UNIT_KEY: Final = re.compile(r"[^ :]+")
"""A failure's unit: the `SCENARIO|LANGUAGE|LEVEL` it opens with (`_run_unit`, `measure`)."""


def resumable(
    previous: Path,
    *,
    inputs: Mapping[str, Any],
    split: str,
    seed: int,
    dials: tuple[str, ...],
    languages: tuple[str, ...],
) -> Kept | str:
    """The completed work of the measurement in `previous`, or why none of it can be kept.

    **A resumed run measures only what is missing** — the units that failed or never ran —
    and keeps every unit that completed (the project's resumable-work rule). Kept work is
    valid only where it measured the same thing: the same serving configuration and modules
    (`_inputs`), and the same split, seed, levels and languages. A cost stream that lost or
    refused rows cannot say which turns it shortened, so it keeps nothing. A unit with any
    failure keeps nothing, turns or calls, because a failed unit's surviving turns are not a
    random sample of it.
    """
    document = _measurement(previous)
    if document is None:
        return f"{previous} holds no measure.json to resume from"
    if document.get("inputs") != inputs:
        return "the previous measurement ran under different inputs, so none of it is this one"
    for name, value in (
        ("split", split),
        ("seed", seed),
        ("dials", list(dials)),
        ("languages", list(languages)),
    ):
        if document.get(name) != value:
            return f"the previous measurement's {name} differs ({document.get(name)!r})"
    failures = [str(failure) for failure in document.get("failures") or ()]
    if document.get("calls_refused") or any(
        failure.startswith("incomplete cost stream") for failure in failures
    ):
        return "the previous cost stream lost rows, so no turn of it is known complete"
    failed = {match.group(0) for f in failures if (match := _UNIT_KEY.match(f)) is not None}
    turns = [row for row in _lines(previous / "turns.jsonl") if row["unit"] not in failed]
    reservations = {row["reservation_id"] for row in turns}
    calls = [
        call
        for call in _lines(previous / "calls.jsonl")
        if call.get("reservation_id") in reservations
    ]
    run = document.get("run")
    return Kept(
        run=None if run is None else str(run),
        units=frozenset(row["unit"] for row in turns),
        turns=tuple(turns),
        calls=tuple(calls),
    )


async def measure(
    *,
    dials: tuple[str, ...],
    languages: tuple[str, ...],
    scenario_filter: tuple[str, ...],
    split: str,
    seed: int,
    concurrency: int,
    limit: int | None,
    run: str | None = None,
    directory: Path = DIRECTORY,
    unit_filter: tuple[str, ...] = (),
    resume: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run the corpus and keep every model call §25.2's stream carries.

    `run` is the CI run that produced the measurement, passed in rather than read from the
    environment: `config/` is the only package that may touch `os.environ` (§30.3), and this
    tool is not it. The workflow knows its own run id and states it.
    """
    corpus = thinking_effort.load_corpus()
    # "all" is the calibration default rather than a split: the held-out/primary division
    # exists to keep a *selection* honest, and nothing is being selected here. Estimating a
    # weight is better served by every scenario the corpus has.
    scenarios = [s for s in corpus["scenarios"] if split == "all" or s["split"] == split]
    if scenario_filter:
        scenarios = [s for s in scenarios if s["id"] in scenario_filter]
    if not scenarios:
        return EXIT_UNRUNNABLE, {"error": f"no scenarios match split {split!r}"}

    base = load_settings(Environment.LOCAL)
    if base.inference_base_url is None or base.inference_model is None:
        return EXIT_UNRUNNABLE, {"error": "The inference provider is not configured."}
    if base.database_url is None:
        return EXIT_UNRUNNABLE, {"error": "DATABASE_URL is not set, so there is nowhere to run."}

    units = [
        Unit(scenario_id=s["id"], language=language, dial=dial)
        for s in scenarios
        for language in languages
        for dial in dials
    ]
    if unit_filter:
        units = [unit for unit in units if unit.key in unit_filter]
    random.Random(seed).shuffle(units)
    if limit is not None:
        units = units[:limit]

    kept: Kept | None = None
    if resume is not None:
        found = resumable(
            resume,
            inputs=_inputs(base.model_copy(update=dict(MEASUREMENT_WINDOWS))),
            split=split,
            seed=seed,
            dials=dials,
            languages=languages,
        )
        if isinstance(found, str):
            return EXIT_UNRUNNABLE, {"error": f"cannot resume from {resume}: {found}"}
        kept = found
        units = [unit for unit in units if unit.key not in kept.units]

    revision = _revision()
    by_id = {s["id"]: s for s in scenarios}
    scratch_database = ScratchDatabase(base.database_url, prefix="eulen_calibration")
    failures: list[str] = []
    lost = 0
    index: list[dict[str, Any]] = []

    directory.mkdir(parents=True, exist_ok=True)
    with Collector() as collector:
        settings = base.model_copy(
            update={
                "database_url": scratch_database.url,
                "analytics_api_url": collector.url,
                "analytics_token": COLLECTOR_TOKEN,
                # A corpus puts most scenarios under one account. What is measured is what a turn
                # costs, so no plan's window may stop the measurement of one.
                **MEASUREMENT_WINDOWS,
            }
        )
        await scratch_database.create()
        try:
            database = Database(settings)
            redis = harness_redis(settings)
            async with httpx2.AsyncClient() as http:
                # The product's own metering service, so a measured turn is priced, held and
                # settled exactly as a student's is — including its startup comparison of the
                # record it ships. That is why `parse_calibration` reads a record with no
                # `inputs` as one whose configuration is unknown rather than refusing it: the
                # harness runs beside the record it is about to replace, and a reader that
                # refused the old shape could never produce the new one.
                stream = build_cost_ledger_stream(settings, http)
                metering = CreditService(
                    settings,
                    BucketEngine(redis),
                    stream,
                    database=database,
                    overage_purchasable=False,
                )
                inference = build_inference_runtime(settings, database, redis, metering)
                knowledge = build_knowledge_runtime(settings, database, redis, metering, http)
                runtime = build_chat_runtime(
                    settings,
                    database,
                    redis,
                    inference,
                    knowledge,
                    build_ingestion_runtime(settings, http),
                    ObjectStorage(settings),
                    None,
                    None,
                )
                try:
                    gold = gold_set.load(gold_set.default_directory(REPOSITORY_ROOT))
                    async with database.session() as session:
                        await tier1.load_corpus(session, gold)
                    # One account per (scope, language, dial): `dial` is part of the key
                    # because it is stored on the user, and a single account cannot sit at
                    # two positions of the dial at once.
                    students: dict[tuple[Any, ...], uuid.UUID] = {}
                    for dial in dials:
                        for scope, user_id in (
                            await thinking_effort._students(database, scenarios, dial=dial)
                        ).items():
                            students[(*scope, dial)] = user_id

                    queue: asyncio.Queue[Unit] = asyncio.Queue()
                    for unit in units:
                        queue.put_nowait(unit)
                    lock = asyncio.Lock()
                    # A student may have `metering_max_concurrent_actions` in flight and no
                    # more (§18.5), and the corpus puts most scenarios under one account: a
                    # worker that took a fourth unit of it would be refused, and the refusal
                    # would be the harness's, not a turn's. Each unit is one action at a time.
                    gates = {
                        account: asyncio.Semaphore(settings.metering_max_concurrent_actions)
                        for account in students.values()
                    }

                    async def worker(worker_index: int) -> None:
                        while True:
                            try:
                                unit = queue.get_nowait()
                            except asyncio.QueueEmpty:
                                return
                            scenario = by_id[unit.scenario_id]
                            key = (
                                scenario["university"],
                                scenario["major"],
                                unit.language,
                                unit.dial,
                            )
                            try:
                                rows: list[dict[str, Any]] = []
                                failure: str | None = None
                                async with gates[students[key]]:
                                    for _ in range(UNIT_ATTEMPTS):
                                        rows, failure = await _run_unit(
                                            runtime,
                                            database,
                                            unit=unit,
                                            scenario=scenario,
                                            user_id=students[key],
                                        )
                                        if failure is None or not failure.endswith(RETRIED):
                                            break
                            except Exception as error:
                                reason = f"{error!r}{_origin(error)}"
                                failures.append(f"{unit.key}: {reason}")
                                print(f"[{worker_index}] FAILED {unit.key}: {reason}", flush=True)  # noqa: T201
                                continue
                            async with lock:
                                index.extend(rows)
                                if failure is not None:
                                    failures.append(failure)
                            print(  # noqa: T201
                                f"[{worker_index}] {unit.key} {len(rows)} turns "
                                f"({len(index)} indexed)",
                                flush=True,
                            )

                    await asyncio.gather(*(worker(i) for i in range(max(1, concurrency))))
                    # The stream's own count of rows it could not append: a call the
                    # collector never saw because the request never reached it.
                    lost = stream.lost_events
                finally:
                    await database.dispose()
                    await redis.close()
        finally:
            await scratch_database.drop()
        rows = list(collector.rows)
        refused = collector.refused_rows

    if refused or lost:
        # A row that never arrived is a call the measurement did not see, and the turns it
        # belonged to would then be summed from a partial stream — a hold sized below what
        # the traffic costs. Recorded as a failure so `derive` refuses the evidence for the
        # same reason it refuses a failed unit.
        failures.append(
            f"incomplete cost stream: {refused} row(s) refused by the collector, "
            f"{lost} failed to append"
        )

    if kept is not None:
        index = [*kept.turns, *index]
        rows = [*kept.calls, *rows]

    calls = directory / "calls.jsonl"
    with calls.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    index_path = directory / "turns.jsonl"
    with index_path.open("w", encoding="utf-8") as handle:
        for row in index:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    payload = {
        "wrote": [str(calls), str(index_path)],
        "split": split,
        "dials": list(dials),
        "languages": list(languages),
        "scenarios": len(scenarios),
        "units": len(units),
        "turns_indexed": len(index),
        "calls_collected": len(rows),
        "calls_refused": refused,
        "seed": seed,
        "concurrency": concurrency,
        "provider": settings.inference_provider,
        "service_tier": settings.inference_service_tier,
        "model": settings.inference_model,
        "revision": revision,
        "run": run,
        "inputs": _inputs(settings),
        "failures": failures,
    }
    if kept is not None:
        payload["resumed"] = {"from_run": kept.run, "units_kept": len(kept.units)}
    return (EXIT_INCOMPLETE if failures else EXIT_OK), payload


# ---------------------------------------------------------------- deriving ---


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _is_post_turn(call: Mapping[str, Any]) -> bool:
    """Whether one measured call is work its turn's retention pays for (§11.3).

    The row says so itself where it can (`CostEvent.post_turn`). Evidence measured before
    that flag existed does not carry it and is read by purpose, which is how this was
    derived until the memory embedding showed a purpose cannot decide it.
    """
    recorded = call.get("post_turn")
    if recorded is not None:
        return bool(recorded)
    return call["purpose"] in POST_TURN


def calibration_record(directory: Path, key: ModelKey, inputs: Mapping[str, Any]) -> dict[str, Any]:
    """The calibration record `directory`'s evidence supports, for `key`.

    Every turn in `turns.jsonl`, in its order: the sum of every call the turn caused — the
    answer, the router, the memory judge, the title, the memory embedding — and, separately,
    the sum of the work that runs after it, which its retention pays for — both keyed by the
    level the turn was sent at. Dated by the last
    call measured, so the same evidence always yields the same record.

    **What is post-turn is read from the row, not inferred from its purpose.** The judge and
    the title have purposes of their own, but the memory embedding's purpose is shared with an
    upload's chunks — which belong to the turn that uploaded them — so only the row can say
    which it was (`_is_post_turn`). Reading by purpose instead counted the embedding into the
    turn and out of the retention, which measured both figures wrong in the same direction.

    `inputs` is the measurement's own record of what it ran under, copied in unchanged. It is
    a parameter rather than read here so that the record is a function of its evidence and
    nothing else — the caller has already had to decide what a measurement without one means.

    **An indexed turn with no measured call is refused, not skipped.** `turns.jsonl` is the
    list of turns the run drove; a turn with no call was driven and not measured. Dropping it
    would quietly shrink the sample — one dial could lose half its turns and still derive as
    if it had not — so the evidence is refused instead.
    """
    index = _lines(directory / "turns.jsonl")
    calls = _lines(directory / "calls.jsonl")
    whole: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    after: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    for call in calls:
        reservation = call.get("reservation_id")
        if reservation is None:
            continue
        triple = (
            int(call["input_tokens"]),
            int(call["cached_input_tokens"]),
            int(call["output_tokens"]),
        )
        for bucket in (whole, after) if _is_post_turn(call) else (whole,):
            total = bucket[reservation]
            for position, value in enumerate(triple):
                total[position] += value
    measured = directory / "measure.json"
    document = json.loads(measured.read_text(encoding="utf-8")) if measured.exists() else {}
    # Every level the measured deployment offered, which a record must cover: a level left
    # unmeasured would be held at its hard bounds without anyone deciding so. A measurement
    # from before the configuration recorded its levels states the dials it ran instead.
    configured = ((document.get("inputs") or {}).get("configuration") or {}).get("reasoning_levels")
    stated = configured.get("levels") if isinstance(configured, dict) else document.get("dials")
    levels = (
        [str(level) for level in stated]
        if isinstance(stated, list)
        else list(dict.fromkeys(str(row["dial"]) for row in index))
    )
    turns: dict[str, list[list[int]]] = {level: [] for level in levels}
    post_turn: dict[str, list[list[int]]] = {level: [] for level in levels}
    for row in index:
        reservation = row["reservation_id"]
        if reservation not in whole:
            raise ValueError(
                f"turn {reservation} is indexed but has no measured call: the evidence does "
                "not describe the turns it names"
            )
        if row["dial"] not in turns:
            raise ValueError(
                f"turn {reservation} is indexed at level {row['dial']!r}, which the measurement "
                f"does not say it measured ({levels})"
            )
        turns[row["dial"]].append(whole[reservation])
        post_turn[row["dial"]].append(after[reservation])
    measured_on = (
        max(datetime.fromisoformat(call["occurred_at"]) for call in calls).astimezone(UTC)
        if calls
        else None
    )
    try:
        where = directory.resolve().relative_to(REPOSITORY_ROOT).as_posix()
    except ValueError:
        where = directory.resolve().as_posix()
    return {
        "schema": CALIBRATION_SCHEMA,
        "provider": key.provider,
        "model": key.model,
        "service_tier": key.service_tier,
        "measured_on": None if measured_on is None else measured_on.date().isoformat(),
        "evidence": f"{where}/calls.jsonl, {where}/turns.jsonl",
        "inputs": inputs,
        "turns": turns,
        "post_turn": post_turn,
    }


def serialise(record: dict[str, Any]) -> str:
    """The record as it is committed — one form, so a re-derivation is a byte comparison."""
    return json.dumps(record, indent=1) + "\n"


def _measurement(directory: Path) -> dict[str, Any] | None:
    """The measurement's own record of what it ran on, or `None` where there is none."""
    measured = directory / "measure.json"
    if not measured.exists():
        return None
    document: dict[str, Any] = json.loads(measured.read_text(encoding="utf-8"))
    return document


def _measured_key(document: dict[str, Any]) -> ModelKey | None:
    """The served model the evidence was measured on, from the measurement's own record.

    Never the deriving process's configuration, for any of the three parts: a calibration
    re-derived after a model, provider or tier change would otherwise claim the new one's
    name for the old one's turns, and what `derive --check` answers would depend on the
    machine that asked. A measurement that does not state all three is attributable to no
    served model, so it names none.
    """
    provider, model, tier = (
        document.get("provider"),
        document.get("model"),
        document.get("service_tier"),
    )
    if not all(isinstance(part, str) and part for part in (provider, model, tier)):
        return None
    return ModelKey(provider=str(provider), model=str(model), service_tier=str(tier))


def hold_report(record: dict[str, Any], at: datetime) -> dict[str, Any]:
    """What the record's holds are at the catalog prices in force at `at`.

    Per dial: the hold (the 97th-percentile turn, whole credits), the typical turn a
    student is told about (the median), and the costliest turn measured — which the hold
    does not cover and settlement debits (§18.6).
    """
    settings = load_settings(Environment.LOCAL)
    calibration = parse_calibration(record)
    price = meter_for(settings, default_catalog()).model_price(calibration.key.model, at)
    policy = HoldPolicy(settings)
    dials: dict[str, Any] = {}
    for dial, shapes in calibration.turns.items():
        costs = [shape.cost_usd(price) for shape in shapes]
        hold = hold_credits(policy.turn_usd(price, dial, calibration))
        over = sum(1 for cost in costs if charge_credits(cost) > hold)
        dials[dial] = {
            "turns": len(costs),
            "hold_credits": str(hold),
            "typical_credits": str(charge_credits(quantile(costs, Decimal("0.5")))),
            "mean_credits": str(charge_credits(sum(costs, Decimal(0)) / len(costs))),
            "max_credits": str(charge_credits(max(costs))),
            "turns_over_hold": over,
            "unconditioned_hold_credits": str(hold_credits(policy.turn_usd(price, dial, None))),
            "retention_credits": str(hold_credits(policy.retention_usd(price, dial, calibration))),
        }
    post = [shape.cost_usd(price) for shapes in calibration.post_turn.values() for shape in shapes]
    return {
        "priced_at": at.isoformat(),
        "price_version": price.version,
        "hold_quantile": str(HOLD_QUANTILE),
        "dials": dials,
        "post_turn_max_credits": str(charge_credits(max(post))),
    }


def _recorded_inputs(document: Mapping[str, Any]) -> Mapping[str, Any] | str:
    """What the measurement says it ran under, or why that cannot be told from it."""
    inputs = document.get("inputs")
    if not isinstance(inputs, Mapping) or not isinstance(inputs.get("configuration"), Mapping):
        return (
            "the measurement does not record what it ran under (`inputs`), so a record from "
            "it could not be compared with the product it describes"
        )
    if not isinstance(inputs.get("modules"), list) or not inputs["modules"]:
        # The product never reads these — it compares settings against the record — but a
        # record without them cannot be checked against the tree it came from, which is the
        # other half of what makes it attributable.
        return (
            "the measurement records no module digests (`inputs.modules`), so a record from "
            "it could not be told apart from one measured on different code"
        )
    return inputs


def _derived(directory: Path) -> tuple[ModelKey, dict[str, Any]] | str:
    """The served model and the record `directory`'s evidence yields, or why it yields none."""
    where = directory / "measure.json"
    document = _measurement(directory)
    key = None if document is None else _measured_key(document)
    if document is None or key is None:
        return f"{where} names no provider, model and service tier"
    if document.get("failures"):
        # A run that lost units lost the turns that failed, which are not a random sample of
        # them: a hold derived from what survived would sit below what the traffic costs.
        return f"{where} records failed units, and an incomplete measurement is not calibrated from"
    if document.get("calls_refused"):
        # The same argument one level down: a refused cost row is a call missing from a turn
        # that otherwise looks measured.
        return (
            f"{where} records {document['calls_refused']} refused cost row(s), and an "
            "incomplete measurement is not calibrated from"
        )
    inputs = _recorded_inputs(document)
    if isinstance(inputs, str):
        return f"{where}: {inputs}"
    try:
        record = calibration_record(directory, key, inputs)
    except ValueError as failure:
        return f"{where}: {failure}"
    missing = [dial for dial, values in record["turns"].items() if not values]
    if missing:
        return f"no measured turns at dial(s): {missing}"
    return key, record


def derive(directory: Path) -> tuple[int, dict[str, Any], str | None]:
    """The calibration record and its report, or why there is none."""
    derived = _derived(directory)
    if isinstance(derived, str):
        return EXIT_UNRUNNABLE, {"error": derived}, None
    key, record = derived
    # The record is a function of its evidence alone; only this report prices it. A record of
    # a model the catalog no longer prices — one measured on a provider no longer served, kept
    # as history — still derives byte for byte, and the report says it cannot be priced
    # rather than inventing a price for it.
    try:
        holds: dict[str, Any] = hold_report(record, datetime.now(UTC))
    except UnpricedModelError as unpriced:
        holds = {"priced": False, "reason": str(unpriced)}
    report = {
        "record": str(calibration_path(key).relative_to(REPOSITORY_ROOT).as_posix()),
        "measured_on": record["measured_on"],
        "turns_measured": sum(len(values) for values in record["turns"].values()),
        **holds,
    }
    return EXIT_OK, report, serialise(record)


EVIDENCE_FILES: Final = ("calls.jsonl", "turns.jsonl", "measure.json")
"""What a measurement directory holds, and all `derive` reads from it."""


def _evidence_directory(named: str) -> Path | None:
    """The directory a record's `evidence` field names — the one `calibration_record`
    derived it from — or `None` where the field names no single directory."""
    items = [PurePosixPath(item.strip()) for item in named.split(",")]
    if len(items) != 2 or {item.name for item in items} != set(EVIDENCE_FILES[:2]):
        return None
    if items[0].parent != items[1].parent or items[0].is_absolute():
        return None
    return REPOSITORY_ROOT / items[0].parent


def _check_record(path: Path) -> dict[str, str]:
    """One committed record against the evidence it names.

    `current` where re-deriving from that evidence reproduces the file byte for byte and
    names the served model the file is filed under; `stale` where it derives something else;
    `unverifiable` where there is nothing to derive it from — a record nobody can reproduce
    is not one anybody has checked.
    """
    shipped = path.read_text(encoding="utf-8")
    try:
        named = parse_calibration(json.loads(shipped))
    except ValueError as error:
        return {"status": "unverifiable", "reason": f"the record does not parse: {error}"}
    directory = _evidence_directory(named.evidence)
    if directory is None:
        return {
            "status": "unverifiable",
            "reason": f"its evidence field names no single directory of this repository: "
            f"{named.evidence!r}",
        }
    absent = [name for name in EVIDENCE_FILES if not (directory / name).exists()]
    if absent:
        return {"status": "unverifiable", "reason": f"its evidence lacks {absent}"}
    derived = _derived(directory)
    if isinstance(derived, str):
        return {"status": "unverifiable", "reason": derived}
    key, record = derived
    if calibration_path(key) != path:
        return {
            "status": "stale",
            "reason": f"its evidence measured {key.provider}/{key.service_tier}/{key.model}, "
            "which is filed elsewhere",
        }
    if serialise(record) != shipped:
        return {"status": "stale", "reason": "it differs from what its evidence yields"}
    return {"status": "current"}


def check_records() -> tuple[int, dict[str, Any]]:
    """Every committed record against its own evidence (§25.2): exit 0 where all are
    current, 1 where any is stale, 2 where none is stale but one cannot be checked."""
    records = {
        path.relative_to(REPOSITORY_ROOT).as_posix(): _check_record(path)
        for path in committed_records()
    }
    statuses = {result["status"] for result in records.values()}
    if "stale" in statuses:
        return EXIT_INCOMPLETE, {"records": records}
    if "unverifiable" in statuses:
        return EXIT_UNRUNNABLE, {"records": records}
    return EXIT_OK, {"records": records}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="economics_calibration",
        description="Measure what a turn costs, and derive the hold calibration from it.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("measure", help="Run the corpus and collect every model call.")
    run.add_argument("--split", default="all", choices=("all", "primary", "holdout"))
    run.add_argument(
        "--dial",
        action="append",
        help="Run only this reasoning level (one the served model offers). Repeatable.",
    )
    run.add_argument("--language", action="append", choices=("en", "ar"), help="Repeatable.")
    run.add_argument("--scenario", action="append", help="Repeatable.")
    run.add_argument("--seed", type=int, default=DEFAULT_SEED)
    run.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    run.add_argument("--unit", action="append", help="SCENARIO|LANGUAGE|LEVEL. Repeatable.")
    run.add_argument("--limit", type=int, default=None)
    run.add_argument(
        "--resume",
        type=Path,
        default=None,
        help="A previous measurement's directory: keep every unit it completed and measure only "
        "the rest. Refused where it ran under different inputs or lost cost rows.",
    )
    run.add_argument("--out", type=Path, default=None)
    run.add_argument(
        "--run",
        default=None,
        help="The CI run this measurement belongs to, recorded as its provenance. The workflow "
        "passes $GITHUB_RUN_ID; a local run leaves it unset.",
    )

    derived = sub.add_parser(
        "derive", help="Write the calibration record the holds read, and report the holds."
    )
    derived.add_argument(
        "--directory",
        type=Path,
        default=None,
        help="The measurement to derive from. Defaults to eval/economics/holds/, "
        "except with --check.",
    )
    derived.add_argument(
        "--check",
        action="store_true",
        help="Write nothing. Alone, fail if any committed record differs from what its own "
        "evidence yields or cannot be re-derived; with --directory, fail if the shipped record "
        "for the model that measurement names differs from what it yields.",
    )
    run.add_argument(
        "--directory",
        type=Path,
        default=DIRECTORY,
        help="Where to write calls.jsonl, turns.jsonl and measure.json. Defaults to "
        "eval/economics/holds/. "
        "Point it outside the repository when the working tree is on a syncing filesystem: "
        "an untracked file there can be rewritten under a long run, and unlike a tracked "
        "one nothing would detect it.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.command == "measure":
        levels = reasoning_levels(load_settings(Environment.LOCAL))
        dials = (
            tuple(levels.require(d) for d in arguments.dial)
            if arguments.dial
            else measured_levels()
        )
        languages = tuple(arguments.language) if arguments.language else ("en", "ar")
        code, payload = asyncio.run(
            measure(
                dials=dials,
                languages=languages,
                scenario_filter=tuple(arguments.scenario or ()),
                split=arguments.split,
                seed=arguments.seed,
                concurrency=arguments.concurrency,
                limit=arguments.limit,
                run=arguments.run,
                directory=arguments.directory,
                unit_filter=tuple(arguments.unit or ()),
                resume=arguments.resume,
            )
        )
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        # Beside the evidence it describes, whatever `--out` adds: `derive` names the served
        # model from this file alone, so a measurement without it cannot be calibrated from.
        destinations = set() if code == EXIT_UNRUNNABLE else {arguments.directory / "measure.json"}
        if arguments.out is not None:
            destinations.add(arguments.out)
        for destination in destinations:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(text + "\n", encoding="utf-8")
        print(text)  # noqa: T201
        return code
    # The subparsers are required, so argparse admits only `measure` and `derive`.
    if arguments.check and arguments.directory is None:
        code, payload = check_records()
        print(json.dumps(payload, indent=2, ensure_ascii=False))  # noqa: T201
        return code
    code, payload, record = derive(arguments.directory or DIRECTORY)
    if code == EXIT_OK and record is not None:
        target = REPOSITORY_ROOT / payload["record"]
        if arguments.check:
            current = target.read_text(encoding="utf-8") if target.exists() else None
            payload["matches_shipped_record"] = current == record
            if current != record:
                code = EXIT_INCOMPLETE
        else:
            # Written only when the derivation ran: an unrunnable invocation must not
            # overwrite the shipped record with nothing.
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(record, encoding="utf-8", newline="\n")
    print(json.dumps(payload, indent=2, ensure_ascii=False))  # noqa: T201
    return code


if __name__ == "__main__":
    sys.exit(main())
