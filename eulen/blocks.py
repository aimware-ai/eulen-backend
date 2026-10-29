"""The block manifest: what one block of the modular monolith declares
(`EULEN_MODULAR_MONOLITH.md` §5).

A **block** is one feature package — `chat`, `knowledge`, `agent` and the rest — and its manifest
is the one place that says what the block puts into the running system: the routes the API mounts,
the jobs the worker runs, the recurring work the scheduler seeds, the settings it owns, the tools
and text the model sees, what it costs, and what it needs installed. The **kernel** — context
assembly and the metered provider path, metering, identity and entitlement, and the platform
beneath them — has one manifest too, so every process role reads a single inventory. But the
kernel is fixed code and never pluggable: it cannot be disabled (`FixedEnablementError`), and
nothing extends it except at the extension points §3.3 names. The **platform-services tier**
(§3.4) has a manifest as well, and is fixed in the same way: its services are reached by several
blocks, so the startup check has to cover them before any block that reaches one serves, and a
deployment that switched the tier off would leave those blocks' ports unfilled.

**Registered by explicit import, never discovered.** `eulen/registry.py` imports every manifest by
name. A manifest is therefore an ordinary reference that `mypy`, `lint-imports` and the dead-code
gate (`tools/unused_code.py`) all follow — an entry-point group, a package scan or a decorator that
registers at import time would hide a block from at least one of them, and would hide what a
process serves from whoever reads it.

**Enablement is configuration; availability is proven.** `enabled` is a predicate over the
settings, and an enabled block is not thereby available. `requires` names the modules a block
reaches lazily, which is where a missing install hides until the first request or job reaches for
one (a module a block imports at module level needs no entry: the import itself is the probe).
`require_available` is the startup check every process role runs before it serves anything, and
it refuses to start when an enabled block cannot run, naming each block and what it lacks — the
same "a missing dependency is a boot failure" posture `config/production.py` takes for secrets,
applied to what is installed. Every block is always enabled today, and none requires a lazily
imported module; the check is what a block made optional, or lifted out of an extension point,
inherits (§5.3, §8).

**A disabled block is not there.** Its routes are not mounted and its recurring work is not
seeded. Its jobs cannot be withheld yet, because the worker's queue registry
(`eulen.worker.QUEUE_FUNCTIONS`) is static — a queue class is a process-topology decision the
worker owns (§24.2) — so `require_registered` refuses a worker that would register a disabled
block's job, rather than run half a block. It also holds the registry and the manifests to one
set of jobs, so a job declared by no block or registered on no queue stops the worker at boot,
by name.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from importlib.util import find_spec
from typing import Any, assert_never

from fastapi import APIRouter

from config.base import AppSettings
from eulen.accounts.metering import Action
from eulen.accounts.pricing.vendors import Vendor
from eulen.data.engine import Database
from eulen.data.redis import KeyRole, namespaced_key
from eulen.inference.tools import ToolDefinition

logger = logging.getLogger(__name__)

type Job = Callable[..., Awaitable[Any]]
"""An ARQ job — `async def job(ctx, ...)` — which the worker registers under its `__qualname__`."""

type ScheduleSeeder = Callable[[Database, datetime], Awaitable[None]]
"""What seeds a block's recurring work when the scheduler boots. Idempotent by contract, so two
replicas racing at boot insert one row between them (§24.4)."""


class JobQueue(StrEnum):
    """§24.1's classes of work, one queue each — §24.1's four, and the turns themselves.

    Separated so a batch of ingestion jobs cannot starve post-turn memory writes
    (§24.2). The classes are not arbitrary groupings — they have different latency
    requirements, and mixing them puts a memory write that must complete in seconds
    behind a Deep Research run that legitimately takes minutes.

    Values are namespaced keys, so every one sits under §4.4's job-queue prefix. ARQ keeps
    its own bookkeeping — job payloads, results, retries — under its own `arq:` prefix,
    which it does not let a caller relocate; the queue names are the part that is Eulen's
    to place.

    **Beneath the blocks, because a manifest is what will name one.** The class lives here
    rather than in `eulen/worker.py` so a block's `manifest.py` can name the queue its jobs
    run on without importing the process role above it (`EULEN_MODULAR_MONOLITH.md` WP-J).
    Which queue a job runs on is still the worker's registry to read: `QUEUE_FUNCTIONS`
    lives in `eulen/worker.py`, and `require_registered` holds the two together.
    """

    INTERACTIVE = namespaced_key(KeyRole.JOB_QUEUE, "interactive")
    """Chat turns (§7.9). A student is watching every one: picked up within
    `interactive_worker_poll_delay_seconds`, run many at a time, and never behind anything
    else. Its own class because nothing else in the system has that latency floor — a
    turn queued behind a memory write would be a turn that starts late for a reason no
    student chose."""

    POST_TURN = namespaced_key(KeyRole.JOB_QUEUE, "post_turn")
    """Memory lifecycle, streak and recap counters, analytics, ledger writes. Seconds,
    and must not block the response."""

    LONG_RUNNING = namespaced_key(KeyRole.JOB_QUEUE, "long_running")
    """Attachment and Library ingestion, exports, reference-manager import, account export.
    Minutes, and bounded by memory rather than by the provider: an ingestion holds its whole
    file (up to `library_upload_document_max_bytes`) and an export a browser, so this pool
    keeps ARQ's ten jobs (`queue_discipline`)."""

    LONG_RUNNING_AGENT = namespaced_key(KeyRole.JOB_QUEUE, "long_running_agent")
    """Deep Research and Council: §24.1's long-running class, in a pool of its own served by
    the same `worker-long-running` process (`SERVED_WITH`).

    A run is many minutes spent almost entirely waiting on the provider through §20.2's
    admission, so its concurrency is sized to the provider, not to memory. Sharing ARQ's ten
    slots with ingestion, a few Councils held every slot for twenty minutes: the Councils
    behind them backed up without bound and an upload a student was waiting on queued behind
    all of them (`eval/launch/capacity_sim/REPORT.md` §11)."""

    SCHEDULED = namespaced_key(KeyRole.JOB_QUEUE, "scheduled")
    """Work the due-work dispatcher hands over (§24.4)."""


class BlockKind(StrEnum):
    """What a manifest describes: the fixed kernel, the platform-services tier, or a feature block
    (§3.1, §3.4).

    Three kinds, and the difference that decides behaviour is whether the manifest may be switched
    off: `KERNEL` and `PLATFORM` are fixed, `FEATURE` is not.
    """

    KERNEL = "kernel"
    PLATFORM = "platform"
    FEATURE = "feature"

    @property
    def fixed(self) -> bool:
        """Whether manifests of this kind take no `enabled` predicate.

        The kernel is what every block stands on, and the tier is what blocks reach through ports
        the composition root fills; disabling either would leave the blocks above it unfilled.

        A `match` with `assert_never` behind it, like `accounts.pricing.vendors.unit_for`: a
        fourth kind that has not said whether it is fixed is a `mypy --strict` error rather than
        a silent fallthrough into "disableable".
        """
        match self:
            case BlockKind.KERNEL | BlockKind.PLATFORM:
                return True
            case BlockKind.FEATURE:
                return False
        assert_never(self)


def always_enabled(_settings: AppSettings) -> bool:
    """The default enablement, and the only one a fixed manifest may have: on in every
    deployment."""
    return True


class FixedEnablementError(ValueError):
    """A fixed manifest — the kernel's or the platform tier's — was given an enablement predicate.

    The kernel is what every block stands on — the one metered provider path, the credit engine,
    the authorization boundary — so a deployment without it is not a smaller product but an
    unmetered or unauthenticated one. The tier is what the blocks reach through ports the
    composition root fills, so a deployment without it starts with those ports empty. Refused
    when the manifest is built, which is at import.
    """

    def __init__(self, name: str, kind: BlockKind) -> None:
        self.name = name
        self.kind = kind
        super().__init__(f"The {kind} manifest {name!r} cannot be disabled; drop its `enabled`.")


@dataclass(frozen=True, slots=True, kw_only=True)
class BlockManifest:
    """Everything one block contributes to the running system (§5.1)."""

    name: str
    """The manifest's name: its package under `eulen/`, or `kernel`."""

    kind: BlockKind = BlockKind.FEATURE
    """What this manifest describes: a feature block, unless it is the kernel's or the platform
    tier's. A fixed kind (`BlockKind.fixed`) refuses an `enabled` predicate."""

    routes: tuple[APIRouter, ...] = ()
    """The routers the API mounts and publishes, in mount order."""

    internal_routes: tuple[APIRouter, ...] = ()
    """Machine-only routers, outside `/v1` and the published schema and authenticated by signed
    request rather than bearer token (§19.6). Mounted after every block's published routes."""

    jobs: tuple[Job, ...] = ()
    """The ARQ jobs the block's work runs as. Which queue class runs each is the worker's to
    decide (`eulen.worker.QUEUE_FUNCTIONS`, §24.2); `require_registered` holds the two together."""

    schedules: tuple[ScheduleSeeder, ...] = ()
    """What seeds the block's recurring work at scheduler boot (§24.4)."""

    settings: frozenset[str] = frozenset()
    """The `AppSettings` fields the block owns: read by no other block and by no kernel package
    except the process roles that build it and the log redactor. A field no block claims is the
    kernel's. `tests/eulen/test_blocks.py` holds the claim to the source."""

    tools: tuple[ToolDefinition, ...] = ()
    """The tool declarations the block puts in front of the model (§9.3)."""

    prompts: tuple[str, ...] = ()
    """The block's modules that declare the text they put in front of the model — each carries a
    `## Model Experience` block (§9.8) — as repository paths. Together they cover
    `[tool.eulen.model_experience].paths`, which names the subset the lint requires and the hold
    record fingerprints (`EULEN_MODULAR_MONOLITH.md` §7, D9)."""

    actions: frozenset[Action] = frozenset()
    """The metered actions a student is charged for this block's work (§18.3). Each is held at its
    bound before the work runs and settled at what it cost, by the kernel's credit engine; every
    action belongs to exactly one block."""

    vendors: frozenset[Vendor] = frozenset()
    """The vendor billing units the block's work incurs, each priced in
    `accounts/pricing/catalog.toml`."""

    requires: tuple[str, ...] = ()
    """Modules the block imports lazily and cannot run without, probed with `find_spec` by every
    process role at startup — the probe §32.44 makes availability rest on. A dotted name locates its
    parent package by importing it."""

    enabled: Callable[[AppSettings], bool] = always_enabled
    """Whether this deployment's configuration switches the block on. Configuration never makes a
    block available: `require_available` decides that."""

    def __post_init__(self) -> None:
        if self.kind.fixed and self.enabled is not always_enabled:
            raise FixedEnablementError(self.name, self.kind)


class BlockState(StrEnum):
    """What the startup check found for one block in this process."""

    AVAILABLE = "available"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"
    """Enabled by configuration, and missing a module it requires."""


@dataclass(frozen=True, slots=True)
class Availability:
    """One block's state, and the required modules this process could not locate."""

    block: str
    state: BlockState
    missing: tuple[str, ...] = ()


def assess(manifest: BlockManifest, settings: AppSettings) -> Availability:
    """Whether `manifest`'s block can run in this process under `settings`."""
    if not manifest.enabled(settings):
        return Availability(manifest.name, BlockState.DISABLED)
    missing = tuple(module for module in manifest.requires if not _locatable(module))
    if missing:
        return Availability(manifest.name, BlockState.UNAVAILABLE, missing)
    return Availability(manifest.name, BlockState.AVAILABLE)


def _locatable(module: str) -> bool:
    try:
        return find_spec(module) is not None
    except ModuleNotFoundError:
        # A dotted name whose parent package is itself absent.
        return False


class UnavailableBlocksError(RuntimeError):
    """Configuration enabled a block this process cannot run.

    Raised at startup, before a route is mounted or a job is registered, so the process exits
    naming the blocks and modules instead of serving a block that fails on first use.
    """

    def __init__(self, unavailable: Sequence[Availability]) -> None:
        self.unavailable = tuple(unavailable)
        named = "; ".join(
            f"{availability.block} (missing {', '.join(availability.missing)})"
            for availability in self.unavailable
        )
        super().__init__(
            f"Enabled blocks cannot run in this process: {named}. Install what they require, "
            "or disable them."
        )


def require_available(
    manifests: Sequence[BlockManifest], settings: AppSettings
) -> tuple[BlockManifest, ...]:
    """The startup check (§5.3): the enabled blocks, in registry order, once each is proven able to
    run here. Raises `UnavailableBlocksError` naming every enabled block that cannot."""
    assessed = [(manifest, assess(manifest, settings)) for manifest in manifests]
    unavailable = [found for _, found in assessed if found.state is BlockState.UNAVAILABLE]
    if unavailable:
        raise UnavailableBlocksError(unavailable)
    enabled = tuple(manifest for manifest, found in assessed if found.state is BlockState.AVAILABLE)
    logger.info(
        "Blocks assessed",
        extra={
            "blocks_enabled": [manifest.name for manifest in enabled],
            "blocks_disabled": [
                found.block for _, found in assessed if found.state is BlockState.DISABLED
            ],
        },
    )
    return enabled


def mounted_routes(manifests: Iterable[BlockManifest]) -> tuple[APIRouter, ...]:
    """Every router the API mounts, in mount order: each block's published routers in registry
    order, then each block's internal ones.

    Order is load-bearing only where two routers match one path, where the first mounted wins.
    """
    blocks = tuple(manifests)
    return (
        *(router for block in blocks for router in block.routes),
        *(router for block in blocks for router in block.internal_routes),
    )


def seeders(manifests: Iterable[BlockManifest]) -> tuple[ScheduleSeeder, ...]:
    """Every seeder the scheduler runs at boot, in registry order. Each inserts only its own block's
    rows, so the order decides nothing but which runs first."""
    return tuple(seeder for block in manifests for seeder in block.schedules)


class JobRegistryMismatchError(RuntimeError):
    """The worker's queue registry and the manifests disagree about which jobs exist (§5.4)."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        super().__init__(
            "The worker's job registry disagrees with the blocks: " + "; ".join(problems)
        )


def require_registered(
    manifests: Sequence[BlockManifest],
    enabled: Sequence[BlockManifest],
    registered: Iterable[Job],
) -> None:
    """Refuse a worker whose registry is not exactly the manifests' jobs, or that would run a
    disabled block's job. `registered` is every job on every queue (`QUEUE_FUNCTIONS`)."""
    declared = {job for block in manifests for job in block.jobs}
    served = {job for block in enabled for job in block.jobs}
    present = set(registered)
    problems = [
        *(
            f"{job.__qualname__} is registered but no block declares it"
            for job in present - declared
        ),
        *(
            f"{job.__qualname__} is declared but registered on no queue"
            for job in declared - present
        ),
        *(
            f"{job.__qualname__} belongs to a disabled block, and the registry is static"
            for job in present & (declared - served)
        ),
    ]
    if problems:
        raise JobRegistryMismatchError(sorted(problems))
