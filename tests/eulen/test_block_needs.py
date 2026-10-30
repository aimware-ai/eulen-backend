"""What each block needs, measured, and what a disabled block leaves behind
(`EULEN_MODULAR_MONOLITH.md` §5.3).

A manifest's `needs` is the startup check's evidence for refusing a deployment that leaves out a
block an enabled one cannot run without, so it is measured here rather than trusted. A block
reaches another in exactly three ways, and each is read off the code that does it:

- **It imports it.** The import graph, without imports made only for type checking: a module a
  block imports at run time is code it runs.
- **It dispatches its job by name.** A string naming another block's job is work handed to a worker
  that block's manifest registers; no import shows it.
- **The composition roots hand it the other block's object.** Both roles are built for real —
  the API's lifespan and a worker's startup, every queue served — and every object they hold is
  walked: an object whose type one block defines, holding an object another block defines, is the
  first block needing the second. The ports the roots fill are found the same way, as the module
  state startup wrote.

Every manifest's `needs` must equal what was measured, so a reach added in code without the entry
fails here, and so does an entry nothing reaches any more. Building the roles opens no socket — the
database and the broker connect lazily — so the addresses given are ones nothing listens on, and a
build that started connecting would fail rather than pass.

The second half disables, in turn, every block a deployment could disable, and proves no role
builds anything of it; and every other block, and proves the startup check refuses.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import logging
import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from functools import cache, partial
from types import FunctionType, MethodType, ModuleType
from typing import Any

import grimp
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import BaseRoute

import eulen.main
import eulen.scheduler
import eulen.worker
from config import Environment, get_settings, load_settings
from config.base import AppSettings
from eulen.blocks import (
    BlockKind,
    BlockManifest,
    DisabledDependencyError,
    JobQueue,
    queue_functions,
    require_available,
    withheld_jobs,
)
from eulen.main import create_app
from eulen.observability.health import registry as health
from eulen.registry import MANIFESTS
from eulen.worker import on_shutdown, on_startup
from tests.conftest import REPOSITORY_ROOT

FEATURES = frozenset(manifest.name for manifest in MANIFESTS if manifest.kind is BlockKind.FEATURE)

COMPOSITION_ROOTS = frozenset({"eulen.main", "eulen.worker", "eulen.scheduler", "eulen.registry"})
"""The modules that build every block and belong to none: a function one of them defines, handed to
a block, is wiring rather than a block's own object, so the walk looks through it."""

UNREACHABLE_DATABASE = "postgresql+asyncpg://eulen:eulen@127.0.0.1:9/eulen"
UNREACHABLE_BROKER = "redis://127.0.0.1:9/0"
"""Port 9 is the discard service's, which nothing here runs."""


def _never(_settings: AppSettings) -> bool:
    return False


def _owner(module: str) -> str | None:
    """The manifest a module's code belongs to: a feature block, the tier (`services`), the kernel,
    or none — a composition root, or code outside `eulen`."""
    parts = module.split(".")
    if parts[0] != "eulen" or len(parts) < 2 or module in COMPOSITION_ROOTS:
        return None
    if parts[1] in FEATURES or parts[1] == "services":
        return parts[1]
    return "kernel"


# The three kinds of reach.


def _imports() -> dict[str, set[str]]:
    """Which feature blocks each feature block's modules import at run time."""
    graph = grimp.build_graph("eulen", exclude_type_checking_imports=True)
    return {
        block: {
            other
            for other in FEATURES - {block}
            if graph.direct_import_exists(
                importer=f"eulen.{block}", imported=f"eulen.{other}", as_packages=True
            )
        }
        for block in FEATURES
    }


def _dispatches() -> dict[str, set[str]]:
    """Which blocks' jobs each manifest's code names as a string — the name a job is enqueued by."""
    jobs = {
        entry.job.__qualname__: manifest.name for manifest in MANIFESTS for entry in manifest.jobs
    }
    found: dict[str, set[str]] = defaultdict(set)
    for path in sorted((REPOSITORY_ROOT / "eulen").rglob("*.py")):
        relative = path.relative_to(REPOSITORY_ROOT).with_suffix("")
        holder = _owner(".".join(relative.parts).removesuffix(".__init__"))
        if holder is None or "migrations" in relative.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                named = jobs.get(node.value)
                if named is not None and named != holder:
                    found[holder].add(named)
    return found


class _Look:
    """Marks an object the walk looks through, attributing what it holds to whoever holds it."""


THROUGH = _Look()


def _kind(value: object) -> str | _Look | None:
    """Who an object belongs to: a manifest's name, `THROUGH` for wiring the walk looks through, or
    `None` for what it stops at — code outside `eulen`, classes and modules."""
    if isinstance(value, type | ModuleType):
        return None
    if isinstance(value, dict | list | tuple | set | frozenset | MethodType | partial):
        return THROUGH
    if isinstance(value, FunctionType):
        if value.__module__ in COMPOSITION_ROOTS:
            return THROUGH
        return _owner(value.__module__)
    return _owner(type(value).__module__)


def _held(value: object) -> Iterator[object]:
    """The objects `value` holds directly."""
    if isinstance(value, dict):
        yield from value.values()
    elif isinstance(value, list | tuple | set | frozenset):
        yield from value
    elif isinstance(value, MethodType):
        yield value.__self__
    elif isinstance(value, partial):
        yield value.func
        yield from value.args
        yield from value.keywords.values()
    elif isinstance(value, FunctionType):
        for cell in value.__closure__ or ():
            try:
                yield cell.cell_contents
            except ValueError:  # a cell nothing has been bound to yet
                continue
        yield from value.__defaults__ or ()
        yield from (value.__kwdefaults__ or {}).values()
    else:
        fields = getattr(value, "__dict__", None)
        if isinstance(fields, dict):
            yield from fields.values()
        for klass in type(value).__mro__:
            slots = vars(klass).get("__slots__", ())
            for slot in (slots,) if isinstance(slots, str) else slots:
                if slot not in ("__dict__", "__weakref__") and hasattr(value, slot):
                    yield getattr(value, slot)


def _holdings(roots: Iterable[tuple[str, object]]) -> dict[str, set[str]]:
    """For every manifest, the feature blocks whose objects its objects hold, from `roots` — pairs
    of the manifest that holds a root and the root.

    A kernel or tier object a block's object holds is walked as part of that block: a credential
    reference built inside retrieval's runtime is retrieval's, and the tier's notifier a block was
    handed delivers through whatever stream it was built with, which that block then needs. Only a
    root — a role's own collaborator, or a port the kernel declares — is the kernel's or the
    tier's to need from."""
    needs: dict[str, set[str]] = defaultdict(set)
    stack = list(roots)
    owned: set[int] = set()
    looked: set[tuple[str, int]] = set()
    while stack:
        holder, value = stack.pop()
        for child in _held(value):
            kind = _kind(child)
            if kind is None:
                continue
            if isinstance(kind, _Look) or kind not in FEATURES:
                if (holder, id(child)) not in looked:
                    looked.add((holder, id(child)))
                    stack.append((holder, child))
                continue
            if kind != holder:
                needs[holder].add(kind)
            if id(child) not in owned:
                owned.add(id(child))
                stack.append((kind, child))
    return needs


def _module_state() -> dict[tuple[str, str], int]:
    return {
        (name, attribute): id(value)
        for name, module in tuple(sys.modules.items())
        if name.startswith("eulen.")
        for attribute, value in tuple(vars(module).items())
    }


def _written(before: Mapping[tuple[str, str], int]) -> Iterator[tuple[str, object]]:
    """What the build wrote into modules that existed before it — the ports the roots fill — as
    pairs of the manifest owning the module and a holder of the value."""
    present = {name for name, _ in before}
    for name, module in tuple(sys.modules.items()):
        holder = _owner(name)
        if name not in present or holder is None:
            continue
        for attribute, value in tuple(vars(module).items()):
            if before.get((name, attribute)) != id(value):
                yield holder, (value,)


def _roots(values: Iterable[object]) -> Iterator[tuple[str, object]]:
    for value in values:
        kind = _kind(value)
        if isinstance(kind, str):
            yield kind, value


@pytest.fixture
def unreachable_services(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("DATABASE_URL", UNREACHABLE_DATABASE)
    monkeypatch.setenv("REDIS_URL", UNREACHABLE_BROKER)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _built_api() -> tuple[list[APIRoute], list[tuple[str, object]]]:
    """The API's routes, and the roots of everything its lifespan built."""
    before = _module_state()
    # No broker for the API: its dispatch queue is optional and would otherwise retry for ten
    # seconds against the unreachable address before carrying on without one.
    app = create_app(load_settings(Environment.LOCAL).model_copy(update={"redis_url": None}))
    try:
        with TestClient(app):
            state: dict[str, Any] = vars(app.state)["_state"]
            roots = [*_roots(state.values()), *_written(before)]
    finally:
        logging.getLogger().handlers.clear()
        # The lifespan registers its clients with `/health/ready`, once per process.
        health.clear()
    return list(_api_routes(app.routes)), roots


def _api_routes(routes: Iterable[BaseRoute]) -> Iterator[APIRoute]:
    """Every endpoint route, through the routers FastAPI keeps included rather than copied."""
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from _api_routes(included.routes)
        elif isinstance(route, APIRoute):
            yield route


def _built_worker() -> list[tuple[str, object]]:
    """The roots of everything a worker serving every queue builds."""

    async def build() -> list[tuple[str, object]]:
        before = _module_state()
        ctx: dict[str, Any] = {}
        await on_startup(ctx, tuple(JobQueue))
        try:
            return [*_roots(ctx.values()), *_written(before)]
        finally:
            await on_shutdown(ctx)

    return asyncio.run(build())


@cache
def _measured() -> dict[str, set[str]]:
    """Everything each manifest reaches, by all three kinds of reach, in both roles."""
    measured: dict[str, set[str]] = defaultdict(set)
    _, api_roots = _built_api()
    for reach in (_imports(), _dispatches(), _holdings(api_roots), _holdings(_built_worker())):
        for holder, blocks in reach.items():
            measured[holder] |= blocks
    return measured


def _disableable(manifests: Iterable[BlockManifest]) -> frozenset[str]:
    """The feature blocks no fixed manifest needs, directly or through a block it needs: the ones a
    deployment can switch off and still start."""
    blocks = {manifest.name: manifest for manifest in manifests}
    needed: set[str] = set()
    pending = [name for name, manifest in blocks.items() if manifest.kind.fixed]
    while pending:
        for need in blocks[pending.pop()].needs - needed:
            needed.add(need)
            pending.append(need)
    return frozenset(name for name in FEATURES if name not in needed)


def _with_disabled(block: str) -> tuple[BlockManifest, ...]:
    return tuple(
        dataclasses.replace(manifest, enabled=_never) if manifest.name == block else manifest
        for manifest in MANIFESTS
    )


# Every manifest needs exactly what it reaches.


@pytest.mark.usefixtures("unreachable_services")
def test_every_manifest_needs_exactly_the_blocks_it_reaches() -> None:
    measured = _measured()

    wrong = {
        manifest.name: {
            "declared": sorted(manifest.needs),
            "measured": sorted(measured[manifest.name]),
        }
        for manifest in MANIFESTS
        if manifest.needs != measured[manifest.name]
    }

    assert wrong == {}, (
        "A manifest's `needs` disagrees with what its code reaches. Declare each block it "
        "imports, dispatches a job of by name, or is handed an object of, and nothing else."
    )


def test_every_need_is_a_registered_feature_block_other_than_its_own() -> None:
    """The kernel and the tier cannot be disabled, so needing one says nothing; a name no registry
    lists would stop every process (`DisabledDependencyError`)."""
    for manifest in MANIFESTS:
        assert manifest.needs <= FEATURES - {manifest.name}, manifest.name


def test_analytics_is_the_one_block_a_deployment_can_disable() -> None:
    """Every other feature block is needed by the kernel's own wiring, directly or through a block
    that is: billing's catalogue and agent's and workspace's departures, then everything those
    reach. The composition roots leave out the runtime of exactly the blocks named here, so a change
    to any block's `needs` that frees another one fails here until its runtime can be left out."""
    assert _disableable(MANIFESTS) == {"analytics"}


# A disabled block, and a block something needs.


@pytest.mark.parametrize("block", sorted(_disableable(MANIFESTS)))
def test_a_disabled_block_is_absent_from_the_api(
    block: str, monkeypatch: pytest.MonkeyPatch, unreachable_services: None
) -> None:
    """Not mounted, and nothing of it built: neither its runtime nor an object of its held by any
    other, nor a port filled with one. Measured against the same build with the block enabled,
    which must find it, so the check is one that can fail."""
    serves = any(m.routes or m.internal_routes for m in MANIFESTS if m.name == block)
    routes, roots = _built_api()
    assert bool(_mounted(routes, block)) is serves
    assert _reached(roots, block)

    monkeypatch.setattr(eulen.main, "MANIFESTS", _with_disabled(block))
    routes, roots = _built_api()

    assert _mounted(routes, block) == []
    assert not _reached(roots, block)


@pytest.mark.parametrize("block", sorted(_disableable(MANIFESTS)))
def test_a_disabled_block_is_absent_from_every_worker(
    block: str, monkeypatch: pytest.MonkeyPatch, unreachable_services: None
) -> None:
    """None of its jobs registered, its scheduled work withheld from the dispatcher, and none of its
    collaborators built — measured against the enabled build, which must find them."""
    assert _reached(_built_worker(), block)

    manifests = _with_disabled(block)
    monkeypatch.setattr(eulen.worker, "MANIFESTS", manifests)
    enabled = require_available(manifests, get_settings())
    declared = {
        entry.job for manifest in manifests if manifest.name == block for entry in manifest.jobs
    }

    assert not declared & {job for jobs in queue_functions(enabled).values() for job in jobs}
    assert withheld_jobs(manifests, enabled) == {job.__qualname__ for job in declared}
    assert not _reached(_built_worker(), block)


@pytest.mark.parametrize("block", sorted(FEATURES - _disableable(MANIFESTS)))
def test_disabling_a_block_something_needs_stops_every_role(
    block: str, settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The founder's ruling of 2026-10-30: a block that needs a disabled block's port refuses to
    start and names both — here every enabled manifest that needs it, the kernel's included — and
    the API, the scheduler and a worker each stop before they build or serve anything."""
    manifests = _with_disabled(block)

    with pytest.raises(DisabledDependencyError) as raised:
        require_available(manifests, settings)

    assert set(raised.value.unmet) == {
        (manifest.name, block) for manifest in manifests if block in manifest.needs
    }
    for role in (eulen.main, eulen.scheduler, eulen.worker):
        monkeypatch.setattr(role, "MANIFESTS", manifests)
    try:
        with pytest.raises(DisabledDependencyError):
            create_app(settings)
        with pytest.raises(DisabledDependencyError):
            asyncio.run(eulen.scheduler.serve(settings))
        with pytest.raises(DisabledDependencyError):
            eulen.worker.main([JobQueue.POST_TURN.name.lower()])
    finally:
        logging.getLogger().handlers.clear()


def _mounted(routes: Iterable[APIRoute], block: str) -> list[str]:
    return [
        route.path for route in routes if route.endpoint.__module__.startswith(f"eulen.{block}.")
    ]


def _reached(roots: Iterable[tuple[str, object]], block: str) -> bool:
    """Whether any object `block` defines is among the roots or held by one."""
    stack = [value for _, value in roots]
    seen: set[int] = set()
    while stack:
        value = stack.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        kind = _kind(value)
        if kind == block:
            return True
        if kind is not None:
            stack.extend(_held(value))
    return False
