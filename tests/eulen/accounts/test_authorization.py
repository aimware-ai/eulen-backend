"""Deny-by-default, asserted against the application's real route table (§5.3, §32.21).

The Phase 3 verification item reads: *every route rejects unauthenticated access; a
per-endpoint authorization test suite, since §32.21 makes application code the security
boundary.* This module is that suite, and it is written as a **sweep** rather than as one
test per endpoint on purpose.

A hand-written list of endpoints is a list someone forgets to extend, and the day they
forget is the day a route ships open. Walking `create_app()`'s own route table means a
route added in Phase 6 or Phase 11 is covered by these assertions the moment it is
mounted — and a route deliberately left public has to be added to `PUBLIC_PATHS`, which
is a constant in the authorization module and therefore appears in the diff of whoever
opens the hole.

Both halves are checked, because they fail differently: **statically**, that the route
declares the dependency (a route could reject an unauthenticated request for some
unrelated reason and still be missing it), and **dynamically**, that it actually answers
`401` with the typed body.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.routing import BaseRoute

from config import Environment, load_settings
from eulen.accounts.dependencies import (
    PUBLIC_PATHS,
    require_credit_consumption,
    require_principal,
)
from eulen.accounts.errors import ErrorCode
from eulen.main import create_app
from tests.conftest import StubIdentityProvider, bearer

PLACEHOLDER_PATH_VALUE = "00000000-0000-0000-0000-000000000000"
"""What a `{parameter}` in a route template is filled with to call it.

Any value works: an unauthenticated request must be refused *before* the handler runs,
so a path parameter that would not resolve to a real row is exactly as good as one that
would — and better, because a test that needed real rows to prove a route is closed
would be a test that stops proving it when the fixtures change.
"""


@dataclass(frozen=True, slots=True)
class MountedRoute:
    """One route as it is actually reachable, with its dependency graph."""

    path: str
    methods: frozenset[str]
    route: APIRoute

    @property
    def is_public(self) -> bool:
        return self.path in PUBLIC_PATHS

    def call_path(self) -> str:
        """The path with any parameters filled in."""
        filled = self.path
        for parameter in self.route.param_convertors:
            filled = filled.replace(f"{{{parameter}}}", PLACEHOLDER_PATH_VALUE)
        return filled


def _walk(routes: list[BaseRoute], prefix: str = "") -> Iterator[MountedRoute]:
    """Flatten the route tree, including routers mounted through `include_router`.

    FastAPI keeps an included router as one entry in `app.routes` rather than splicing
    its routes in, so a naive `for route in app.routes` sees two opaque objects and
    concludes the application has no `/v1` surface at all — which is exactly the shape
    of false pass this module must not produce.
    """
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            context = getattr(route, "include_context", None)
            yield from _walk(included.routes, prefix + getattr(context, "prefix", ""))
        elif isinstance(route, APIRoute):
            yield MountedRoute(
                path=prefix + route.path,
                methods=frozenset(route.methods or set()),
                route=route,
            )


def _dependency_calls(route: APIRoute) -> set[object]:
    """Every dependency callable a request to `route` passes through.

    Walks the whole graph rather than the top level, so a route that takes the principal
    indirectly — through `require_credit_consumption`, as every cost-incurring route
    from Phase 5 onward will — is recognised as protected.
    """
    calls: set[object] = set()
    pending = list(route.dependant.dependencies)
    while pending:
        dependant = pending.pop()
        if dependant.call is not None:
            calls.add(dependant.call)
        pending.extend(dependant.dependencies)
    return calls


def _application() -> FastAPI:
    return create_app(load_settings(Environment.TEST))


MOUNTED = list(_walk(_application().routes))
"""Every route this application mounts, resolved once at import.

Collected at module scope so each route becomes its own parametrised case with its path
in the test id — a failure names the endpoint that is open, rather than reporting that
"the sweep failed".
"""


def test_the_sweep_found_the_product_routes() -> None:
    """A guard on every parametrised test below.

    Each of them passes vacuously against an empty list, and the route tree's shape is a
    FastAPI implementation detail that has already changed once. If `_walk` stops seeing
    included routers, this is the test that says so instead of a suite that goes green
    while asserting nothing.
    """
    paths = {route.path for route in MOUNTED}

    assert {"/v1/me", "/v1/me/profile", "/v1/me/preferences"} <= paths
    assert {"/health", "/health/ready"} <= paths


def test_every_public_path_that_is_declared_is_mounted() -> None:
    """`PUBLIC_PATHS` may name a route ahead of the phase that mounts it — the Stripe
    webhook was listed from Phase 3 and arrived in Phase 4 — but a name that stays
    unmounted is a stale exemption nobody noticed.

    Every entry is now a real route, so the set difference is empty. A future phase that
    pre-declares an exemption again narrows this assertion to that one path rather than
    deleting it.
    """
    mounted = {route.path for route in MOUNTED} | {"/docs", "/openapi.json"}

    assert PUBLIC_PATHS - mounted == set()


@pytest.mark.parametrize(
    "mounted",
    [route for route in MOUNTED if not route.is_public],
    ids=lambda route: f"{sorted(route.methods)[0]} {route.path}",
)
def test_every_non_public_route_declares_the_principal_dependency(
    mounted: MountedRoute,
) -> None:
    """The static half. §5.3: one dependency, required by every route.

    Checked separately from the `401` below because a route can answer `401` for an
    unrelated reason — a missing header, a validation error — and still not be resolving
    a principal at all.
    """
    calls = _dependency_calls(mounted.route)

    assert require_principal in calls or require_credit_consumption in calls, (
        f"{mounted.path} does not resolve a principal, and is not in PUBLIC_PATHS"
    )


@pytest.mark.parametrize(
    "mounted",
    [route for route in MOUNTED if not route.is_public],
    ids=lambda route: f"{sorted(route.methods)[0]} {route.path}",
)
async def test_every_non_public_route_rejects_an_unauthenticated_request(
    api: httpx2.AsyncClient, mounted: MountedRoute
) -> None:
    """The dynamic half, against the real application.

    Asserted for every method the route accepts, and with no body: a route that
    validated its body before resolving the principal would leak the shape of its schema
    to an unauthenticated caller through a `422`.
    """
    for method in sorted(mounted.methods - {"HEAD", "OPTIONS"}):
        response = await api.request(method, mounted.call_path())

        assert response.status_code == 401, (
            f"{method} {mounted.path} answered {response.status_code}"
        )
        assert response.json()["error"]["code"] == ErrorCode.UNAUTHENTICATED.value


@pytest.mark.parametrize(
    "mounted",
    [route for route in MOUNTED if route.is_public and route.path.startswith("/health")],
    ids=lambda route: route.path,
)
async def test_the_health_routes_stay_reachable_without_a_principal(
    api: httpx2.AsyncClient, mounted: MountedRoute
) -> None:
    """The other side of §5.3's exemption.

    A platform probe that required a bearer token would take a healthy instance out of
    rotation, so this is as load-bearing as the refusals above.
    """
    response = await api.get(mounted.path)

    assert response.status_code in {200, 503}


# --------------------------------------------------------------- the 401 itself ---


async def test_a_malformed_authorization_header_is_the_same_refusal(
    api: httpx2.AsyncClient,
) -> None:
    """A missing token and an unparseable one produce one well-formed body.

    FastAPI's own automatic rejection would carry neither this API's typed code nor its
    bilingual copy, which is why the bearer scheme runs with `auto_error=False`.
    """
    response = await api.get("/v1/me", headers={"Authorization": "Basic bm90LWEtdG9rZW4="})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == ErrorCode.UNAUTHENTICATED.value


async def test_an_unverifiable_token_is_indistinguishable_from_a_missing_one(
    api: httpx2.AsyncClient,
) -> None:
    """§21.2: a caller must not learn *why* their token was refused.

    Expired, wrong audience, unknown key and absent all answer identically, because the
    difference is only useful to someone probing the boundary.
    """
    missing = await api.get("/v1/me")
    rejected = await api.get("/v1/me", headers=bearer("never-issued"))

    assert missing.status_code == rejected.status_code == 401
    assert missing.json() == rejected.json()


async def test_the_refusal_carries_a_bearer_challenge(api: httpx2.AsyncClient) -> None:
    """RFC 6750: a `401` without `WWW-Authenticate` is not a challenge, and a client's
    generic HTTP layer will retry rather than re-authenticate."""
    response = await api.get("/v1/me")

    assert response.headers["WWW-Authenticate"] == "Bearer"


async def test_an_authenticated_request_is_admitted(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """The control for every refusal above: with a valid token the same route answers.

    Without this, a bug that refused *everything* would make this whole module pass.
    """
    identity.issue("valid-token")

    response = await api.get("/v1/me", headers=bearer("valid-token"))

    assert response.status_code == 200


async def test_what_the_provider_later_asserts_about_the_address_is_carried_forward(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """Verification is set and never cleared; the address itself is kept current."""
    identity.issue("reconcile", email="first@example.edu.jo", email_verified=False)
    first = (await api.get("/v1/me", headers=bearer("reconcile"))).json()
    assert (first["email"], first["email_verified"]) == ("first@example.edu.jo", False)

    identity.issue("reconcile", email="moved@example.edu.jo", email_verified=True)
    moved = (await api.get("/v1/me", headers=bearer("reconcile"))).json()
    assert (moved["email"], moved["email_verified"]) == ("moved@example.edu.jo", True)
    assert moved["id"] == first["id"]

    # A token that later omits the claim does not close a gate already passed.
    identity.issue("reconcile", email="moved@example.edu.jo", email_verified=False)
    kept = (await api.get("/v1/me", headers=bearer("reconcile"))).json()
    assert kept["email_verified"] is True
