"""The block manifests, their registry and the startup check (`EULEN_MODULAR_MONOLITH.md` §5).

Two halves. The first holds the mechanism to its rules with manifests built here: enablement is
configuration and availability is proven, a fixed manifest cannot be disabled, mount and seed
order is registry order, and the worker's static registry must agree with the manifests. The
second holds `eulen/registry.py` to the source tree, which is what makes a manifest a statement
about the code rather than a list beside it: every router, seeder and job in the tree is declared
exactly once by the block that defines it, every metered action has exactly one owner, the
manifests' prompts are exactly the modules that declare their model-visible text, and every
claimed setting is read by its block and by no other.
"""

from __future__ import annotations

import ast
import importlib
import logging
import pkgutil
import tomllib
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi import APIRouter

import eulen
from config import Environment, load_settings
from config.base import AppSettings
from config.production import ProductionSettings
from eulen.accounts.metering import Action
from eulen.accounts.pricing.vendors import Vendor
from eulen.blocks import (
    BlockKind,
    BlockManifest,
    BlockState,
    DisabledDependencyError,
    Extension,
    FixedEnablementError,
    JobQueue,
    JobRegistryMismatchError,
    QueuedJob,
    RequiredExtensionError,
    Unavailable,
    UnavailableBlocksError,
    UndeclaredExtensionError,
    assess,
    assess_extensions,
    mounted_routes,
    queue_functions,
    require_available,
    require_registered,
    seeders,
    withheld_jobs,
)
from eulen.data.engine import Database
from eulen.main import create_app
from eulen.registry import KERNEL, MANIFESTS
from eulen.worker import QUEUE_FUNCTIONS
from tests.conftest import REPOSITORY_ROOT
from tests.eulen.test_package_layout import FUNCTIONAL_AREAS
from tools import model_experience

KERNEL_PACKAGES = ("accounts", "inference", "security", "data", "observability")
"""The packages the kernel manifest's declarations may come from (§3.1)."""

PROCESS_ROLES = ("main", "worker", "scheduler")
"""The top-level modules that build every block's runtime, and so read its settings for it."""


def _never(_settings: AppSettings) -> bool:
    return False


async def _job(_ctx: dict[str, Any]) -> None:
    return None


async def _other_job(_ctx: dict[str, Any]) -> None:
    return None


async def _third_job(_ctx: dict[str, Any]) -> None:
    return None


async def _seed(_database: Database, _now: datetime) -> None:
    return None


async def _other_seed(_database: Database, _now: datetime) -> None:
    return None


# The mechanism.


@pytest.mark.parametrize("kind", [BlockKind.KERNEL, BlockKind.PLATFORM])
def test_a_fixed_manifest_cannot_be_disabled(kind: BlockKind) -> None:
    """Both fixed kinds, and the refusal names which one it was: the kernel every block stands on,
    and the tier blocks reach through ports a deployment without it would leave unfilled."""
    with pytest.raises(FixedEnablementError, match=f"The {kind} manifest .* cannot be disabled"):
        BlockManifest(name="fixed", kind=kind, enabled=_never)


def test_an_enabled_block_whose_modules_are_installed_is_available(
    settings: AppSettings,
) -> None:
    found = assess(BlockManifest(name="present", requires=("json", "email.message")), settings)

    assert found.state is BlockState.AVAILABLE
    assert found.missing == ()


def test_configuration_enabling_a_block_does_not_make_it_available(
    settings: AppSettings,
) -> None:
    """Enabled, and missing a module — including one whose parent package is itself absent."""
    found = assess(
        BlockManifest(name="absent", requires=("json", "eulen_no_such_module", "no_parent.child")),
        settings,
    )

    assert found.state is BlockState.UNAVAILABLE
    assert found.missing == ("eulen_no_such_module", "no_parent.child")


def test_a_disabled_block_is_neither_assessed_for_modules_nor_served(
    settings: AppSettings,
) -> None:
    router = APIRouter()
    disabled = BlockManifest(
        name="off",
        enabled=_never,
        routes=(router,),
        schedules=(_seed,),
        requires=("eulen_no_such_module",),
    )

    assert assess(disabled, settings).state is BlockState.DISABLED
    served = require_available((disabled,), settings)
    assert served == ()
    assert mounted_routes(served) == ()
    assert seeders(served) == ()


def test_the_startup_check_refuses_to_start_naming_every_unavailable_block(
    settings: AppSettings,
) -> None:
    blocks = (
        BlockManifest(name="first", requires=("eulen_missing_one",)),
        BlockManifest(name="fine"),
        BlockManifest(name="second", requires=("eulen_missing_two",)),
    )

    with pytest.raises(UnavailableBlocksError) as raised:
        require_available(blocks, settings)

    assert [found.block for found in raised.value.unavailable] == ["first", "second"]
    assert "first (missing eulen_missing_one)" in str(raised.value)
    assert "second (missing eulen_missing_two)" in str(raised.value)


def test_the_startup_check_returns_the_enabled_blocks_in_registry_order(
    settings: AppSettings,
) -> None:
    blocks = (
        BlockManifest(name="a"),
        BlockManifest(name="b", enabled=_never),
        BlockManifest(name="c"),
    )

    assert [block.name for block in require_available(blocks, settings)] == ["a", "c"]


def test_an_enabled_block_that_needs_a_disabled_one_stops_the_process_naming_both(
    settings: AppSettings,
) -> None:
    """The founder's ruling of 2026-10-30: a block that needs a disabled block's port refuses to
    start and names both. No block starts by itself in one process, so the process does not
    start — the dependent is not quietly switched off with its provider."""
    blocks = (
        BlockManifest(name="provider", enabled=_never),
        BlockManifest(name="consumer", needs=frozenset({"provider"})),
        BlockManifest(name="bystander"),
    )

    with pytest.raises(DisabledDependencyError) as raised:
        require_available(blocks, settings)

    assert raised.value.unmet == (("consumer", "provider"),)
    assert "consumer needs provider" in str(raised.value)


def test_the_refusal_names_every_unmet_need_of_every_enabled_manifest(
    settings: AppSettings,
) -> None:
    """The kernel's needs are asked too, and every pair is named at once, in registry order."""
    blocks = (
        BlockManifest(name="kernel", kind=BlockKind.KERNEL, needs=frozenset({"b", "a"})),
        BlockManifest(name="a", enabled=_never),
        BlockManifest(name="b", enabled=_never),
        BlockManifest(name="c", needs=frozenset({"a"})),
    )

    with pytest.raises(DisabledDependencyError) as raised:
        require_available(blocks, settings)

    assert raised.value.unmet == (("kernel", "a"), ("kernel", "b"), ("c", "a"))


def test_a_disabled_blocks_own_needs_ask_nothing(settings: AppSettings) -> None:
    """Switching off a block and everything that needs it is a deployment that starts."""
    blocks = (
        BlockManifest(name="provider", enabled=_never),
        BlockManifest(name="consumer", enabled=_never, needs=frozenset({"provider"})),
        BlockManifest(name="other", needs=frozenset({"kept"})),
        BlockManifest(name="kept"),
    )

    assert [block.name for block in require_available(blocks, settings)] == ["other", "kept"]


def test_a_need_no_registry_lists_stops_the_process(settings: AppSettings) -> None:
    """A block registered nowhere exists in no process, so a port only it fills is never filled."""
    with pytest.raises(DisabledDependencyError, match="lonely needs nowhere"):
        require_available((BlockManifest(name="lonely", needs=frozenset({"nowhere"})),), settings)


def test_an_unavailable_block_is_refused_before_a_need_is_asked(settings: AppSettings) -> None:
    """A missing install is the deploy's defect and names what to install; it is reported first."""
    blocks = (
        BlockManifest(name="broken", requires=("eulen_no_such_module",)),
        BlockManifest(name="off", enabled=_never),
        BlockManifest(name="consumer", needs=frozenset({"off"})),
    )

    with pytest.raises(UnavailableBlocksError):
        require_available(blocks, settings)


def test_a_disabled_blocks_scheduled_work_is_withheld_and_no_other() -> None:
    """The dispatcher leaves a disabled block's rows where they are (§5.3), by the name each job is
    scheduled under, and withholds nothing while every block is enabled."""
    on = BlockManifest(name="on", jobs=(QueuedJob(_job, JobQueue.SCHEDULED),))
    off = BlockManifest(
        name="off",
        enabled=_never,
        jobs=(
            QueuedJob(_other_job, JobQueue.SCHEDULED),
            QueuedJob(_third_job, JobQueue.LONG_RUNNING),
        ),
    )

    assert withheld_jobs((on, off), (on,)) == {"_other_job", "_third_job"}
    assert withheld_jobs((on, off), (on, off)) == frozenset()
    assert withheld_jobs(MANIFESTS, MANIFESTS) == frozenset()


@dataclass(frozen=True)
class _Reporting:
    """A collaborator that holds extensions, as a role's built runtimes do."""

    states: Mapping[str, bool]

    def extension_states(self) -> Mapping[str, bool]:
        return self.states


_REQUIRED = Extension(name="ocr", point="OcrEngine", unavailable=Unavailable.REFUSES)


def test_a_role_reports_each_extension_it_built_as_the_implementation_answers(
    settings: AppSettings, caplog: pytest.LogCaptureFixture
) -> None:
    """D5's default (b): an extension that cannot run is started without, and said so, in the one
    line a role logs. A collaborator holding none is skipped, and one a role never built is not
    this role's to report."""
    block = BlockManifest(
        name="a",
        extensions=(
            Extension(name="runs", point="P"),
            Extension(name="cannot", point="P"),
            Extension(name="elsewhere", point="P"),
        ),
    )

    with caplog.at_level(logging.INFO, logger="eulen.blocks"):
        found = assess_extensions(
            (block,), (_Reporting({"runs": True, "cannot": False}), object()), settings
        )

    assert found == {"runs": True, "cannot": False}
    [line] = [record for record in caplog.records if record.message == "Extensions assessed"]
    assert line.__dict__["extensions_available"] == ["runs"]
    assert line.__dict__["extensions_unavailable"] == ["cannot"]


def test_an_extension_no_manifest_declares_stops_the_process(settings: AppSettings) -> None:
    """Undeclared, nothing records D5's answer for it, so the role refuses rather than decide by
    omission."""
    with pytest.raises(UndeclaredExtensionError, match="stray"):
        assess_extensions((BlockManifest(name="a"),), (_Reporting({"stray": True}),), settings)


def test_production_refuses_to_start_without_an_extension_it_cannot_honestly_run_without() -> None:
    """D5's (a): hosted OCR keeps failing closed."""
    production = ProductionSettings.model_construct()
    block = BlockManifest(name="a", extensions=(_REQUIRED,))

    with pytest.raises(RequiredExtensionError, match="ocr"):
        assess_extensions((block,), (_Reporting({"ocr": False}),), production)
    assert assess_extensions((block,), (_Reporting({"ocr": True}),), production) == {"ocr": True}


def test_outside_production_a_required_extension_that_cannot_run_only_warns(
    settings: AppSettings, caplog: pytest.LogCaptureFixture
) -> None:
    """A checkout runs without the hosted engine (§30.3), and the line says what production would
    refuse."""
    block = BlockManifest(name="a", extensions=(_REQUIRED,))

    with caplog.at_level(logging.WARNING, logger="eulen.blocks"):
        assert assess_extensions((block,), (_Reporting({"ocr": False}),), settings) == {
            "ocr": False
        }

    [warning] = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert warning.__dict__["extensions_required"] == ["ocr"]


def test_published_routers_mount_before_any_internal_one() -> None:
    a_public, a_internal, b_public, b_internal = (APIRouter() for _ in range(4))
    blocks = (
        BlockManifest(name="a", routes=(a_public,), internal_routes=(a_internal,)),
        BlockManifest(name="b", routes=(b_public,), internal_routes=(b_internal,)),
    )

    assert mounted_routes(blocks) == (a_public, b_public, a_internal, b_internal)


def test_seeders_run_in_registry_order() -> None:
    blocks = (BlockManifest(name="a", schedules=(_seed,)), BlockManifest(name="b"))
    later = BlockManifest(name="c", schedules=(_other_seed,))

    assert seeders((*blocks, later)) == (_seed, _other_seed)


def test_the_worker_refuses_a_job_no_block_declares() -> None:
    with pytest.raises(JobRegistryMismatchError, match="registered but no block declares it"):
        require_registered((), (), (_job,))


def test_queue_functions_keys_every_class_and_keeps_registry_order() -> None:
    """The worker's registry is read out of the manifests: every queue class is a key — one no
    block puts work on maps to `()`, which is what a worker for it refuses to start on — and
    each class's jobs are in registry order, then each block's own."""
    first = BlockManifest(
        name="a",
        jobs=(QueuedJob(_job, JobQueue.POST_TURN), QueuedJob(_third_job, JobQueue.SCHEDULED)),
    )
    second = BlockManifest(name="b", jobs=(QueuedJob(_other_job, JobQueue.POST_TURN),))

    registry = queue_functions((first, second))

    assert set(registry) == set(JobQueue)
    assert registry[JobQueue.POST_TURN] == (_job, _other_job)
    assert registry[JobQueue.SCHEDULED] == (_third_job,)
    assert registry[JobQueue.INTERACTIVE] == ()


def test_a_disabled_blocks_jobs_are_absent_from_the_registry_a_worker_builds() -> None:
    """A disabled block is not there (founder, 2026-10-30): the registry derived from the
    enabled manifests holds none of its jobs, and the boot check passes on it."""
    on = BlockManifest(name="on", jobs=(QueuedJob(_job, JobQueue.POST_TURN),))
    off = BlockManifest(
        name="off", jobs=(QueuedJob(_other_job, JobQueue.POST_TURN),), enabled=_never
    )

    registry = queue_functions((on,))

    assert registry[JobQueue.POST_TURN] == (_job,)
    require_registered((on, off), (on,), (job for jobs in registry.values() for job in jobs))


def test_the_worker_refuses_a_declared_job_no_queue_registers() -> None:
    block = BlockManifest(name="a", jobs=(QueuedJob(_job, JobQueue.POST_TURN),))

    with pytest.raises(JobRegistryMismatchError, match="declared but registered on no queue"):
        require_registered((block,), (block,), ())


def test_the_worker_refuses_to_register_a_disabled_blocks_job() -> None:
    """A registry carrying a disabled block's job would run half a block: refused, by name."""
    on = BlockManifest(name="on", jobs=(QueuedJob(_job, JobQueue.POST_TURN),))
    off = BlockManifest(
        name="off", jobs=(QueuedJob(_other_job, JobQueue.POST_TURN),), enabled=_never
    )

    with pytest.raises(JobRegistryMismatchError, match="belongs to a disabled block") as raised:
        require_registered((on, off), (on,), (_job, _other_job))
    assert len(raised.value.problems) == 1


# The registry, held to the source tree.


def _modules() -> Iterator[ModuleType]:
    for found in pkgutil.walk_packages(eulen.__path__, f"{eulen.__name__}."):
        if ".migrations" not in found.name:
            yield importlib.import_module(found.name)


MODULES = tuple(_modules())


def _owner(module: str) -> str:
    """The block a module belongs to: its package under `eulen/`, or `kernel`."""
    package = module.split(".")[1]
    return "kernel" if package in KERNEL_PACKAGES else package


def _routers() -> dict[int, tuple[APIRouter, set[str]]]:
    """Every router any module holds, with the modules that hold it — less the registry, the API
    entry point and the manifests, which hold them only to mount them."""
    holders: dict[int, tuple[APIRouter, set[str]]] = {}
    for module in MODULES:
        if module.__name__ in ("eulen.registry", "eulen.main") or module.__name__.endswith(
            ".manifest"
        ):
            continue
        for value in vars(module).values():
            if isinstance(value, APIRouter):
                holders.setdefault(id(value), (value, set()))[1].add(module.__name__)
    return holders


def test_the_manifest_kinds_are_three_and_every_one_is_registered() -> None:
    """The kind set is frozen at three (F4): a fourth is a schema change the owner decides, and a
    kind no manifest uses is vocabulary nothing means."""
    assert set(BlockKind) == {BlockKind.KERNEL, BlockKind.PLATFORM, BlockKind.FEATURE}
    assert {manifest.kind for manifest in MANIFESTS} == set(BlockKind)


def test_the_registry_is_the_kernel_then_the_tier_then_the_features() -> None:
    """§5.2's order, and the kind semantics behind it: the fixed kernel first and once, the tier
    every block may reach next and once, then §1's blocks in mount order. A `PLATFORM` manifest
    anywhere else, or a package claiming `FEATURE` that is not one of §1's eleven, is the tier
    being used as an escape hatch."""
    names = [manifest.name for manifest in MANIFESTS]
    kinds = [manifest.kind for manifest in MANIFESTS]

    assert len(names) == len(set(names))
    assert MANIFESTS[0] is KERNEL
    assert kinds[0] is BlockKind.KERNEL
    assert kinds[1] is BlockKind.PLATFORM
    assert MANIFESTS[1].name == "services"
    assert all(kind is BlockKind.FEATURE for kind in kinds[2:])
    assert {
        name for name, kind in zip(names, kinds, strict=True) if kind is BlockKind.FEATURE
    } <= set(FUNCTIONAL_AREAS)
    for manifest in MANIFESTS[1:]:
        assert (REPOSITORY_ROOT / "eulen" / manifest.name / "manifest.py").exists()


def test_the_api_mounts_exactly_the_registry_in_order() -> None:
    app = create_app(load_settings(Environment.TEST))
    mounted = [route.original_router for route in app.routes if hasattr(route, "original_router")]

    assert mounted == list(mounted_routes(MANIFESTS))


def test_every_router_in_the_tree_is_mounted_once_by_the_block_that_defines_it() -> None:
    declared = mounted_routes(MANIFESTS)
    assert len({id(router) for router in declared}) == len(declared)

    owners = {
        id(router): manifest.name
        for manifest in MANIFESTS
        for router in (*manifest.routes, *manifest.internal_routes)
    }
    holders = _routers()
    assert set(holders) == set(owners), "a router no manifest mounts is a route nothing serves"
    for key, (_router, modules) in holders.items():
        assert {_owner(module) for module in modules} == {owners[key]}, sorted(modules)


def test_every_seeder_in_the_tree_is_run_once_by_the_block_that_defines_it() -> None:
    """A seeder no manifest lists is recurring work that never gets its first row."""
    defined = {
        value
        for module in MODULES
        for name, value in vars(module).items()
        if name.startswith("ensure_")
        and name.endswith("_schedules")
        and getattr(value, "__module__", None) == module.__name__
    }
    declared = seeders(MANIFESTS)

    assert len(set(declared)) == len(declared)
    assert set(declared) == defined
    for manifest in MANIFESTS:
        for seeder in manifest.schedules:
            assert _owner(seeder.__module__) == manifest.name, seeder.__qualname__


def test_the_scheduler_seeds_through_the_registry() -> None:
    """A declared seeder only runs if the dispatcher runs it, and it has to get it from
    `seeders(...)`: an entry point that named schedules itself would drift from the registry
    silently, which is what it did until this replaced a source-text assertion per schedule.

    Read from the source because `serve` opens a database and a Redis pool; the seeder test
    above holds what the call receives.
    """
    source = (REPOSITORY_ROOT / "eulen" / "scheduler.py").read_text(encoding="utf-8")
    [serve] = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "serve"
    ]

    assert "seeders" in {
        node.func.id
        for node in ast.walk(serve)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }


def test_the_worker_registers_exactly_the_declared_jobs_once_each() -> None:
    declared = [entry.job for manifest in MANIFESTS for entry in manifest.jobs]
    registered = [job for jobs in QUEUE_FUNCTIONS.values() for job in jobs]

    assert len(set(declared)) == len(declared)
    assert len(set(registered)) == len(registered)
    require_registered(MANIFESTS, MANIFESTS, registered)
    for manifest in MANIFESTS:
        for entry in manifest.jobs:
            assert _owner(entry.job.__module__) == manifest.name, entry.job.__qualname__


def test_the_startup_check_passes_for_every_block_under_every_profile() -> None:
    for environment in (Environment.LOCAL, Environment.TEST):
        assert require_available(MANIFESTS, load_settings(environment)) == MANIFESTS


def test_every_metered_action_belongs_to_exactly_one_block() -> None:
    claimed = Counter(action for manifest in MANIFESTS for action in manifest.actions)

    assert claimed == Counter(set(Action))


def test_every_vendor_a_block_bills_is_a_catalogued_unit() -> None:
    units = {vendor.value for vendor in Vendor}

    for manifest in MANIFESTS:
        assert manifest.vendors <= units, manifest.name


def _declaring_modules() -> set[str]:
    """Every module under `eulen/` whose docstring carries a `## Model Experience` block."""
    return {
        path.relative_to(REPOSITORY_ROOT).as_posix()
        for path in (REPOSITORY_ROOT / "eulen").rglob("*.py")
        if any(
            line.strip() == model_experience.HEADING
            for line in (model_experience.module_docstring(path) or "").splitlines()
        )
    }


AWAITING_CALIBRATION = frozenset(
    {
        "eulen/agent/tasks.py",
        "eulen/workspace/card_generation.py",
        "eulen/workspace/drafting.py",
    }
)
"""D7's declarations (founder, 2026-10-29): written and listed in their manifests' `prompts`, and
not yet in `[tool.eulen.model_experience].paths`, because listing a module enters the hold
record's fingerprint and D9's one paid calibration run at the end of Phase 1 is what measures them
(`EULEN_MODULAR_MONOLITH.md` §7). That run moves them into `paths` and empties this set."""


def test_the_manifests_list_exactly_the_model_visible_modules() -> None:
    """Each block's `prompts` is the modules of its own that declare what they put in front of the
    model. Together they are `[tool.eulen.model_experience].paths` and exactly the declarations
    still awaiting D9's calibration run."""
    configured = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    paths = configured["tool"]["eulen"]["model_experience"]["paths"]
    declared = [prompt for manifest in MANIFESTS for prompt in manifest.prompts]

    assert len(declared) == len(set(declared))
    assert set(declared) == _declaring_modules()
    assert set(paths) <= set(declared)
    assert set(declared) - set(paths) == AWAITING_CALIBRATION
    for manifest in MANIFESTS:
        for prompt in manifest.prompts:
            module = ".".join(Path(prompt).with_suffix("").parts)
            assert _owner(module) == manifest.name, prompt


def test_tool_names_are_unique_across_blocks() -> None:
    names = [tool.name for manifest in MANIFESTS for tool in manifest.tools]

    assert len(names) == len(set(names))


def _references() -> dict[str, set[str]]:
    """Every attribute name and string constant each package's code uses — the two ways a setting
    is read (`settings.field`, or by name as `accounts/pricing/bounds.py` does). Comments and
    prose are invisible to the AST, so a docstring naming a field is not a read."""
    found: dict[str, set[str]] = {}
    for path in (REPOSITORY_ROOT / "eulen").rglob("*.py"):
        if "migrations" in path.parts:
            continue
        owner = path.relative_to(REPOSITORY_ROOT / "eulen").parts[0].removesuffix(".py")
        names = found.setdefault(owner, set())
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                names.add(node.value)
    return found


def test_every_claimed_setting_is_its_blocks_alone() -> None:
    """A field a block claims exists, is claimed once, is read by that block or by the process
    roles that build it, and is read by no other package — the log redactor excepted, which names
    the settings that carry credentials in a URL (`observability/logging.py`). A field no block
    claims is the kernel's."""
    fields = set(AppSettings.model_fields)
    claimed = Counter(field for manifest in MANIFESTS for field in manifest.settings)
    references = _references()

    assert set(claimed) <= fields, sorted(set(claimed) - fields)
    assert all(count == 1 for count in claimed.values()), claimed.most_common(3)
    for manifest in MANIFESTS[1:]:
        builders = {manifest.name, *PROCESS_ROLES}
        for field in manifest.settings:
            readers = {owner for owner, names in references.items() if field in names}
            assert readers & builders, f"{field} is claimed by {manifest.name} and read nowhere"
            assert readers <= builders | {"observability"}, (field, sorted(readers - builders))
