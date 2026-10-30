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

**A disabled block is not there** (founder, 2026-10-30). Its routes are not mounted, its
recurring work is not seeded, the work it already scheduled is not dispatched
(`withheld_jobs`), its jobs are not registered, and no role builds its runtime: each manifest
names the queue class every one of its jobs runs on (`QueuedJob`), and a worker registers
`queue_functions` of the enabled manifests alone. `require_registered` stays as the boot check
of what a worker registers: exactly the enabled blocks' jobs, so a job declared by no block, an
enabled block's job registered on no queue, or a disabled block's job stops the worker at boot,
by name.

**A block that needs a disabled block stops the process.** `needs` names the blocks a manifest
cannot run without — the ones its modules import, the ones whose jobs it dispatches by name,
and the ones whose objects the composition roots hand it — and `require_available` refuses to
start, naming both, when an enabled manifest needs a block this process does not run. A monolith
has no block that starts on its own, so the refusal is the process's: switching the dependent off
as well would remove a block configuration enabled without anyone choosing that.
`tests/eulen/test_block_needs.py` measures the three kinds of reach and holds every manifest's
`needs` to exactly what it measured.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from importlib.util import find_spec
from typing import Any, NamedTuple, Protocol, assert_never, runtime_checkable

from fastapi import APIRouter

from config.base import AppSettings, Environment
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

    **Beneath the blocks, because a manifest names one.** The class lives here rather than in
    `eulen/worker.py` so a block's `manifest.py` can name the queue each of its jobs runs on
    (`QueuedJob`) without importing the process role above it (`EULEN_MODULAR_MONOLITH.md`
    WP-J). The worker derives its registry from those declarations (`queue_functions`); which
    queues one process serves together (`SERVED_WITH`) and how each pool is sized stay the
    worker's.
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


class QueuedJob(NamedTuple):
    """One job a block runs, and the queue class that runs it (§24.1, §24.2).

    The block declares the pair because it knows what the work is — a turn, a post-turn write,
    an ingestion, a sweep — and that is what decides its class; the worker reads the classes
    back out (`queue_functions`) rather than keeping a second list of every job.
    """

    job: Job
    queue: JobQueue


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


class Unavailable(StrEnum):
    """What a role does with an extension it built that cannot run (D5, §5.3)."""

    DEGRADES = "degrades"
    """Start without it and log its state, as §32.44 degrades today: D5's default, (b)."""

    REFUSES = "refuses"
    """Refuse to start in production: D5's (a), for an extension production cannot honestly run
    without. Outside production the role starts and warns, so a checkout runs (§30.3)."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Extension:
    """One implementation behind an extension point a block owns (§3.3), as its manifest declares
    it.

    Declared rather than probed here: whether it can run is the implementation's own answer, read
    off the collaborator a role built (`ReportsExtensions`) — configuration, a price in force, an
    installed SDK, whatever that implementation needs. Asking it anywhere else would restate its
    rule, and asking in a process that does not build it would answer for a different image
    (§32.44's probe belongs to the process that answers).
    """

    name: str
    """The name a built collaborator reports it under."""

    point: str
    """The extension point it sits behind, as §3.3 names it."""

    unavailable: Unavailable = Unavailable.DEGRADES
    """D5's answer for it when it is built and cannot run."""


@runtime_checkable
class ReportsExtensions(Protocol):
    """A collaborator a role builds that holds extensions, answering for each whether it can run.

    Each answer is the implementation's own — `available()`, `is_configured`, or the rule its
    builder applied — read at the moment the role reports, so the startup line says what this
    process will actually use.
    """

    def extension_states(self) -> Mapping[str, bool]: ...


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

    jobs: tuple[QueuedJob, ...] = ()
    """The ARQ jobs the block's work runs as, each with the queue class that runs it (§24.2).
    The worker's registry is derived from these (`queue_functions`); `require_registered`
    checks what a worker registers against them."""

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

    needs: frozenset[str] = frozenset()
    """The feature blocks this one cannot run without, by name: those whose modules it imports,
    those whose jobs it dispatches by name, and those whose objects the composition roots hand it
    (§5.3). The kernel and the tier declare theirs too. Directly needed only — a block a needed
    block needs is that block's entry — and measured rather than remembered
    (`tests/eulen/test_block_needs.py`)."""

    extensions: tuple[Extension, ...] = ()
    """The implementations behind the extension points the block owns, which configuration
    switches on and off (§3.3). Each role reports the ones it built (`assess_extensions`), and
    `tests/eulen/test_extensions.py` holds the list to what the roles report."""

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


class DisabledDependencyError(RuntimeError):
    """Configuration left out a block an enabled one needs (§5.3).

    Raised at startup for the reason `UnavailableBlocksError` is: the process exits naming each
    enabled block and the block it needs, instead of serving one that fails on the first request
    or job reaching a port nobody filled. A monolith has no block that starts by itself, so the
    refusal is the process's.
    """

    def __init__(self, unmet: Sequence[tuple[str, str]]) -> None:
        self.unmet = tuple(unmet)
        named = "; ".join(f"{block} needs {need}" for block, need in self.unmet)
        super().__init__(
            f"Enabled blocks need blocks this process does not run: {named}. Enable what they "
            "need, or disable the feature blocks that need it."
        )


def require_available(
    manifests: Sequence[BlockManifest], settings: AppSettings
) -> tuple[BlockManifest, ...]:
    """The startup check (§5.3): the enabled blocks, in registry order, once each is proven able to
    run here. Raises `UnavailableBlocksError` naming every enabled block that cannot, then
    `DisabledDependencyError` naming every enabled block that needs one this process leaves out —
    disabled, or registered nowhere."""
    assessed = [(manifest, assess(manifest, settings)) for manifest in manifests]
    unavailable = [found for _, found in assessed if found.state is BlockState.UNAVAILABLE]
    if unavailable:
        raise UnavailableBlocksError(unavailable)
    enabled = tuple(manifest for manifest, found in assessed if found.state is BlockState.AVAILABLE)
    running = {manifest.name for manifest in enabled}
    unmet = [
        (manifest.name, need) for manifest in enabled for need in sorted(manifest.needs - running)
    ]
    if unmet:
        raise DisabledDependencyError(unmet)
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


class UndeclaredExtensionError(RuntimeError):
    """A built collaborator reported an extension no enabled manifest declares (§3.3).

    A wiring defect, refused at startup: an extension nobody declared is one nothing records the
    D5 answer for, so whether a deployment may run without it would be decided by omission.
    """

    def __init__(self, names: Sequence[str]) -> None:
        self.names = tuple(names)
        super().__init__(
            f"Extensions reported by no enabled block's manifest: {', '.join(self.names)}. "
            "Declare each in the manifest of the block that owns its extension point."
        )


class RequiredExtensionError(RuntimeError):
    """Production built an extension it cannot honestly run without, and it cannot run (D5 (a)).

    Raised at startup, so the process exits naming the extension instead of accepting work it
    would refuse once a student was waiting on it.
    """

    def __init__(self, names: Sequence[str]) -> None:
        self.names = tuple(names)
        super().__init__(
            f"Production cannot run without these extensions, and they cannot run here: "
            f"{', '.join(self.names)}."
        )


def assess_extensions(
    manifests: Iterable[BlockManifest], built: Iterable[object], settings: AppSettings
) -> dict[str, bool]:
    """D5 for the extensions this role built (§5.3): each one's own answer, logged as one line.

    `manifests` are the enabled blocks and `built` the collaborators the role assembled; a
    collaborator holding extensions reports them (`ReportsExtensions`). An extension a role does
    not build is not this role's to report. One that cannot run is started without and logged
    (`Unavailable.DEGRADES`), except that production refuses to start without one it cannot
    honestly run without (`Unavailable.REFUSES`), raising `RequiredExtensionError`. A reported
    name no manifest declares raises `UndeclaredExtensionError`.
    """
    declared = {
        extension.name: extension for manifest in manifests for extension in manifest.extensions
    }
    states: dict[str, bool] = {}
    for collaborator in built:
        if isinstance(collaborator, ReportsExtensions):
            states.update(collaborator.extension_states())
    undeclared = sorted(set(states) - set(declared))
    if undeclared:
        raise UndeclaredExtensionError(undeclared)
    logger.info(
        "Extensions assessed",
        extra={
            "extensions_available": sorted(name for name, runs in states.items() if runs),
            "extensions_unavailable": sorted(name for name, runs in states.items() if not runs),
        },
    )
    required = sorted(
        name
        for name, runs in states.items()
        if not runs and declared[name].unavailable is Unavailable.REFUSES
    )
    if required:
        if settings.environment is Environment.PRODUCTION:
            raise RequiredExtensionError(required)
        logger.warning(
            "Extensions production cannot run without are unavailable here",
            extra={"extensions_required": required},
        )
    return states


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


def withheld_jobs(
    manifests: Iterable[BlockManifest], enabled: Iterable[BlockManifest]
) -> frozenset[str]:
    """The names of the jobs disabled blocks declare: the scheduled work the due-work dispatcher
    leaves where it is (§5.3, §24.4).

    A row a block scheduled while it ran — a recurring sweep, or a student's scheduled task —
    stays in `due_work` untouched while the block is off, rather than being claimed, handed to a
    worker that registers no such job, failed and deleted. Switching the block back on resumes it.
    Named by `__qualname__`, the name a job is registered and scheduled under.
    """
    served = {entry.job for block in enabled for entry in block.jobs}
    return frozenset(
        entry.job.__qualname__
        for block in manifests
        for entry in block.jobs
        if entry.job not in served
    )


def queue_functions(manifests: Iterable[BlockManifest]) -> dict[JobQueue, tuple[Job, ...]]:
    """Which jobs each queue class runs, as the blocks declare them, in registry order (§24.2).

    Every class is a key, so one no block puts work on maps to `()` — the honest statement a
    worker for it refuses to start on. The worker reads this twice: over every manifest, for
    the queue a dispatch is named to, and over the enabled ones, for what a process registers.
    """
    blocks = tuple(manifests)
    return {
        queue: tuple(entry.job for block in blocks for entry in block.jobs if entry.queue is queue)
        for queue in JobQueue
    }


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
    """Refuse a worker whose registry is not exactly the enabled blocks' jobs: one no block
    declares, an enabled block's that no queue registers, or a disabled block's, which would run
    half a block. `registered` is every job on every queue the worker built
    (`queue_functions` of the enabled manifests)."""
    declared = {entry.job for block in manifests for entry in block.jobs}
    served = {entry.job for block in enabled for entry in block.jobs}
    present = set(registered)
    problems = [
        *(
            f"{job.__qualname__} is registered but no block declares it"
            for job in present - declared
        ),
        *(f"{job.__qualname__} is declared but registered on no queue" for job in served - present),
        *(
            f"{job.__qualname__} belongs to a disabled block"
            for job in present & (declared - served)
        ),
    ]
    if problems:
        raise JobRegistryMismatchError(sorted(problems))
