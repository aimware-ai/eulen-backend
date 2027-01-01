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

import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from sqlalchemy import update
from starlette.routing import BaseRoute

from config import Environment, load_settings
from eulen.accounts.dependencies import (
    PUBLIC_PATHS,
    STATE_ATTRIBUTE,
    _reconcile,
    require_credit_consumption,
    require_departing_principal,
    require_principal,
    require_principal_before_consent,
    require_settling_principal,
)
from eulen.accounts.errors import ErrorCode
from eulen.accounts.kit_keys import PREFIX as KIT_KEY_PREFIX
from eulen.accounts.kit_keys import hashed, require_kit_principal
from eulen.accounts.models import KitKey, User
from eulen.accounts.standing_admin import require_signed_request as require_signed_standing_act
from eulen.agent.admin import require_signed_request as require_signed_picture_act
from eulen.analytics.router import require_operator, require_track_a
from eulen.billing.admin import require_signed_request
from eulen.data.engine import Database
from eulen.main import create_app
from eulen.retention.admin import require_signed_request as require_signed_announcement
from eulen.security.headers import ALLOWED_METHODS
from tests.conftest import StubIdentityProvider, bearer, unreachable_limiter

PLACEHOLDER_PATH_VALUE = "00000000-0000-0000-0000-000000000000"
"""What a `{parameter}` in a route template is filled with to call it.

Any value works: an unauthenticated request must be refused *before* the handler runs,
so a path parameter that would not resolve to a real row is exactly as good as one that
would — and better, because a test that needed real rows to prove a route is closed
would be a test that stops proving it when the fixtures change.
"""

KIT_PREFIX = "/kit/"
"""The Eulen Kit's own surface (§16.7)."""

INTERNAL_PREFIX = "/internal/"
"""The machine-facing surface: operator tooling and Track A, never a student (§5.3, §23.4)."""

SESSION_PRINCIPALS: frozenset[Callable[..., Any]] = frozenset(
    {
        require_principal,
        require_principal_before_consent,
        require_settling_principal,
        require_credit_consumption,
        require_departing_principal,
    }
)
"""The ways a route of the product resolves who is signed in."""

INTERNAL_AUTHENTICATORS: frozenset[Callable[..., Any]] = frozenset(
    {
        require_signed_request,
        require_signed_announcement,
        require_signed_picture_act,
        require_signed_standing_act,
        require_track_a,
        require_operator,
    }
)
"""Every authenticator the internal surface uses, each over its own secret.

**The second axis of deny-by-default, and it exists because the first cannot see this
surface.** An internal route resolves no principal — its caller is a machine or an operator,
and §15.4's review surface is explicit that there is no `users` row behind the decision to
attribute it to — so the principal rule above can only exempt it, through `PUBLIC_PATHS`. That
exemption was the whole of the check: a route added under `/internal/` and listed there was
verified to be mounted and to have been listed, and *nothing asserted it authenticated at
all*. Each of these refuses a request that is not signed with its own secret before the
handler runs, which is what makes "exempt from the bearer dependency" a different mechanism
rather than a weaker one (`accounts/dependencies.py`).

**A new internal authenticator is a deliberate addition here**, exactly as a new public path
is an addition to `PUBLIC_PATHS` — and both land in the diff of whoever opens the surface.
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

    @property
    def is_kit(self) -> bool:
        """The surface a person's own programs use, with a key and never a session (§5.9)."""
        return self.path.startswith(KIT_PREFIX)

    @property
    def is_product(self) -> bool:
        """What a signed-in person uses: everything that is neither public nor the Kit's."""
        return not self.is_public and not self.is_kit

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
    assert {"/v1/kit/keys", "/kit/v1/chat/completions", "/kit/v1/messages"} <= paths
    # And the machine surface, so the internal rules below cannot pass vacuously either.
    assert {"/internal/v1/admin/institutions", "/internal/v1/events"} <= paths


def test_a_browser_may_send_every_method_a_product_route_accepts() -> None:
    """CORS's method list against the routes themselves (§21.7). A method a `/v1` route accepts
    but the list omits is a route a browser cannot reach: the preflight is refused and the
    request never leaves the page. `PUT` was such a method, for sharing a thread with a study
    group and for dismissing an announcement, until this was asserted."""
    accepted = {
        method for route in MOUNTED if route.path.startswith("/v1/") for method in route.methods
    }

    assert accepted <= set(ALLOWED_METHODS)


def test_every_idempotency_key_is_bounded() -> None:
    """It is stored under a unique index and handed to Stripe, and neither takes any length."""
    keys = {
        path: parameter
        for path, operations in _application().openapi()["paths"].items()
        for operation in operations.values()
        for parameter in operation.get("parameters", ())
        if parameter["name"].casefold() == "idempotency-key"
    }

    assert keys
    for path, parameter in keys.items():
        assert parameter["schema"]["anyOf"][0]["maxLength"] == 255, path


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
    [route for route in MOUNTED if route.is_product],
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

    assert calls & SESSION_PRINCIPALS, (
        f"{mounted.path} does not resolve a principal, and is not in PUBLIC_PATHS"
    )


def test_only_the_account_deletion_admits_a_deleted_account() -> None:
    """`require_departing_principal` skips the one refusal every other route makes — a deleted
    account — so a retried `DELETE /v1/me` is answered as the first was. A second route taking
    it would let a deleted account back in, so the set of routes that do is asserted, exactly.
    """
    admitting = {
        (method, route.path)
        for route in MOUNTED
        if require_departing_principal in _dependency_calls(route.route)
        for method in route.methods
    }

    assert admitting == {("DELETE", "/v1/me")}


def test_only_the_ways_to_stop_paying_and_to_leave_admit_an_account_shut_out() -> None:
    """§5.8. An operator's suspension or closure stops everything else."""
    admitting = {
        (method, route.path)
        for route in MOUNTED
        if _dependency_calls(route.route)
        & {require_settling_principal, require_departing_principal}
        for method in route.methods
    }

    assert admitting == {
        ("DELETE", "/v1/me"),
        ("POST", "/v1/billing/portal"),
        ("DELETE", "/v1/billing/seat-fallback"),
    }


def test_only_the_ways_to_agree_or_to_leave_admit_an_account_before_consent() -> None:
    """§5.7. Everything else that changes something waits for the texts to be accepted, so the
    set of routes that do not is asserted, exactly."""
    admitting = {
        (method, route.path)
        for route in MOUNTED
        if _dependency_calls(route.route)
        & {require_principal_before_consent, require_settling_principal}
        for method in route.methods
    }

    assert admitting == {
        ("POST", "/v1/me/consent"),
        ("PATCH", "/v1/me/preferences"),
        ("POST", "/v1/exports"),
        ("POST", "/v1/exports/{export_id}/regenerate"),
        ("POST", "/v1/billing/portal"),
        ("DELETE", "/v1/billing/seat-fallback"),
        # Stopping a task. The route asks for consent itself where it is to resume one.
        ("PATCH", "/v1/tasks/{task_id}"),
        ("DELETE", "/v1/tasks/{task_id}"),
        # Stopping work already asked for.
        ("DELETE", "/v1/turn-requests/{request_id}"),
        ("POST", "/v1/generations/{generation_id}/cancel"),
        ("POST", "/v1/deep-research/{run_id}/cancel"),
        ("POST", "/v1/council/sessions/{session_id}/cancel"),
        # These two change nothing: they show work the account already has.
        ("POST", "/v1/diagrams/preview"),
        ("POST", "/v1/references/citations"),
        # Ending a key somebody else may hold (§5.9).
        ("DELETE", "/v1/kit/keys/{key_id}"),
    }


@pytest.mark.parametrize(
    "mounted",
    [route for route in MOUNTED if route.is_product and route.methods != {"GET"}],
    ids=lambda route: f"{sorted(route.methods)[0]} {route.path}",
)
async def test_every_change_waits_for_consent(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, mounted: MountedRoute
) -> None:
    """The dynamic half: each route that changes something refuses an account that has agreed to
    nothing, before it reads the request, unless it declares one of the three that do not."""
    admitted = _dependency_calls(mounted.route) & {
        require_principal_before_consent,
        require_settling_principal,
        require_departing_principal,
    }
    identity.issue("new", agreed=False)

    for method in sorted(mounted.methods - {"HEAD", "OPTIONS"}):
        response = await api.request(method, mounted.call_path(), headers=bearer("new"))
        refused = (
            response.status_code == 403
            and response.json()["error"]["code"] == ErrorCode.CONSENT_REQUIRED.value
        )

        assert refused is not bool(admitted), f"{method} {mounted.path}: {response.status_code}"


@pytest.mark.parametrize(
    "mounted",
    [route for route in MOUNTED if route.is_product],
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


# ------------------------------------------------------------- the Eulen Kit (§5.9) ---


@pytest.mark.parametrize(
    "mounted",
    [route for route in MOUNTED if route.is_kit],
    ids=lambda route: f"{sorted(route.methods)[0]} {route.path}",
)
def test_every_kit_route_takes_a_key_and_nothing_else(mounted: MountedRoute) -> None:
    calls = _dependency_calls(mounted.route)

    assert require_kit_principal in calls
    assert not calls & SESSION_PRINCIPALS


def test_no_other_route_takes_a_key() -> None:
    assert not [
        route.path
        for route in MOUNTED
        if not route.is_kit and require_kit_principal in _dependency_calls(route.route)
    ]


@pytest.fixture
async def kit_key(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> str:
    """A key that works, of an account that has agreed to the texts."""
    identity.issue("key-owner", subject="key-owner")
    owner = (await api.get("/v1/me", headers=bearer("key-owner"))).json()
    secret = f"{KIT_KEY_PREFIX}{uuid.uuid4().hex}{uuid.uuid4().hex}"[: len(KIT_KEY_PREFIX) + 43]
    async with database.session() as session:
        session.add(
            KitKey(
                user_id=uuid.UUID(owner["id"]),
                name="Sweep",
                secret_hash=hashed(secret),
                last_four=secret[-4:],
            )
        )
    return secret


@pytest.mark.parametrize(
    "mounted",
    [route for route in MOUNTED if route.is_product],
    ids=lambda route: f"{sorted(route.methods)[0]} {route.path}",
)
async def test_a_kit_key_opens_nothing_of_the_app(
    api: httpx2.AsyncClient, kit_key: str, mounted: MountedRoute
) -> None:
    for method in sorted(mounted.methods - {"HEAD", "OPTIONS"}):
        for headers in (bearer(kit_key), {"x-api-key": kit_key}):
            response = await api.request(method, mounted.call_path(), headers=headers)

            assert response.status_code == 401, f"{method} {mounted.path}"


@pytest.mark.parametrize(
    "mounted",
    [route for route in MOUNTED if route.is_kit],
    ids=lambda route: f"{sorted(route.methods)[0]} {route.path}",
)
async def test_neither_nobody_nor_a_session_opens_the_kit(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, mounted: MountedRoute
) -> None:
    identity.issue("signed-in", subject="signed-in")

    for method in sorted(mounted.methods - {"HEAD", "OPTIONS"}):
        for headers in ({}, bearer("signed-in"), {"x-api-key": "signed-in"}):
            response = await api.request(method, mounted.call_path(), headers=headers)

            assert response.status_code == 401, f"{method} {mounted.path}"


# ------------------------------------------------- the machine surface (§15.4, §23.4) ---
#
# The two rules below are what `PUBLIC_PATHS`' exemption *means* for the paths that are not
# the product API. They were written after a defect: §15.4's read-one-publication route
# shipped in a `[skip ci]` commit and was never listed, because the only thing the sweep
# asserted about that surface was the listing itself — and the principal rule, which it could
# not satisfy, was the one that fired.


@pytest.mark.parametrize(
    "mounted",
    [route for route in MOUNTED if route.path.startswith(INTERNAL_PREFIX)],
    ids=lambda route: f"{sorted(route.methods)[0]} {route.path}",
)
def test_every_internal_route_declares_a_machine_authenticator(mounted: MountedRoute) -> None:
    """Not a principal, but an authenticator — one of the four, over its own secret."""
    calls = _dependency_calls(mounted.route)

    assert calls & INTERNAL_AUTHENTICATORS, (
        f"{mounted.path} is on the internal surface and declares no machine authenticator; "
        f"expected one of {sorted(call.__name__ for call in INTERNAL_AUTHENTICATORS)}"
    )


@pytest.mark.parametrize(
    "mounted",
    [route for route in MOUNTED if route.path.startswith(INTERNAL_PREFIX)],
    ids=lambda route: f"{sorted(route.methods)[0]} {route.path}",
)
async def test_every_internal_route_refuses_an_unsigned_call(
    api: httpx2.AsyncClient, mounted: MountedRoute
) -> None:
    """And it refuses, with the bare status §21.2 gives an operator's tooling.

    **Not the product envelope, by decision** (`billing/admin.py`): §26.3's typed body is
    authored, bilingual copy for a student, and this caller is tooling. The difference between
    "no signature", "a stale one" and "a wrong one" is useful only to someone attacking the
    surface, so there is one outcome and nothing in the body to learn from.

    What it asserts beyond the status is that the refusal happens *at the dependency*: an
    unsigned caller must be refused before FastAPI validates a body or a path parameter, so it
    cannot read this surface's schema out of a `422`.
    """
    for method in sorted(mounted.methods - {"HEAD", "OPTIONS"}):
        response = await api.request(method, mounted.call_path())

        assert response.status_code == 401, (
            f"{method} {mounted.path} answered {response.status_code} without a signature"
        )
        assert "error" not in response.json(), (
            f"{method} {mounted.path} answered with the product error envelope"
        )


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


async def test_an_older_token_does_not_put_a_changed_address_back(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    """A token names the address as it was when issued, and lives an hour. Another device's older
    one is still a valid sign-in, and its address is history. An account whose address was set
    before the time was kept takes any token's."""
    subject = f"changed-{uuid.uuid4().hex}"
    now = datetime.now(UTC)
    for token, address, minutes in (
        ("laptop", "first@example.edu.jo", 0),
        ("phone", "first@example.edu.jo", 10),
        ("laptop-later", "moved@example.edu.jo", 20),
        ("phone-later", "again@example.edu.jo", 30),
    ):
        issued_at = now + timedelta(minutes=minutes)
        identity.issue(token, subject=subject, email=address, issued_at=issued_at)

    async def address_after(token: str) -> str:
        answered = await api.get("/v1/me", headers=bearer(token))
        return str(answered.json()["email"])

    assert await address_after("laptop") == "first@example.edu.jo"
    assert await address_after("laptop-later") == "moved@example.edu.jo"
    assert await address_after("phone") == "moved@example.edu.jo"
    assert await address_after("phone-later") == "again@example.edu.jo"

    async with database.session() as session:
        await session.execute(update(User).values(email_asserted_at=None))
    assert await address_after("laptop") == "first@example.edu.jo"


async def test_carrying_an_address_forward_undoes_nothing_that_changed_meanwhile(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider, database: Database
) -> None:
    """The account is read before its new address is written. What another request committed in
    between — here a deletion and a settings change — stays as it committed it."""
    issued = identity.issue("meanwhile", subject=f"meanwhile-{uuid.uuid4().hex}")
    account = (await api.get("/v1/me", headers=bearer("meanwhile"))).json()
    async with database.session() as session:
        read = await session.get(User, uuid.UUID(account["id"]))
        assert read is not None
        session.expunge(read)
    async with database.session() as session:
        changed = await session.get(User, read.id)
        assert changed is not None
        changed.deleted_at = datetime.now(UTC)
        changed.sounds_enabled = False

    later = replace(
        issued, email="moved@example.edu.jo", issued_at=issued.issued_at + timedelta(minutes=1)
    )
    await _reconcile(getattr(api_app.state, STATE_ATTRIBUTE), read, later)

    async with database.session() as session:
        kept = await session.get(User, read.id)
    assert kept is not None
    assert kept.email == "moved@example.edu.jo"
    assert kept.deleted_at is not None
    assert kept.sounds_enabled is False


async def test_a_signed_in_request_is_served_while_the_limiter_is_unreachable(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Every authenticated route passes the per-principal count, so it must not take them all with
    it when Redis goes (§6.4)."""
    identity.issue("uncounted", subject=f"uncounted-{uuid.uuid4().hex}")
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    setattr(api_app.state, STATE_ATTRIBUTE, replace(runtime, limiter=unreachable_limiter()))

    response = await api.get("/v1/me", headers=bearer("uncounted"))

    assert response.status_code == 200
