"""The seam between the staff console and the Eulen API: the two halves, tested as one.

The console's own suite answers for the API with a stand-in that accepts any path (`world.Api`),
and the API's suite signs its own requests (`tests.conftest.admin_signature`). Each therefore
passes whatever the other does. This module is what fails when they drift:

- **The table names routes that exist.** Every row of `forwarding.OPERATIONS` is a method and a
  path the API mounts under `/internal/v1/admin`, taking the query parameters the row passes.
- **The API verifies what the console signed.** The console is run in this process against the
  API application itself, with one `ADMIN_API_SECRET` between them and a staff member signed in
  through `world.Google`. The address looked up holds a `+` and capitals, so the query string
  the console builds, signs and sends is one the API has to read back byte for byte.

**The console is driven over ASGI in the test's own event loop**, not through the `TestClient`
its own suite uses: that client runs the application on a loop of its own, and the API's
database connections belong to this one.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from sqlalchemy import select

from eulen.accounts.institutions import provision
from eulen.accounts.models import User
from eulen.accounts.subscriptions import PlanGrant, Tier
from eulen.console.forwarding import OPERATIONS, UPSTREAM_PREFIX, Operation
from eulen.console.main import create_app
from eulen.console.session import CSRF_HEADER
from eulen.data.engine import Database
from tests.conftest import ADMIN_API_SECRET
from tests.eulen.accounts.institution_terms import contract
from tests.eulen.accounts.test_authorization import MOUNTED
from tests.eulen.console.world import API_URL, PUBLIC_URL, STAFF, Google, console_settings

WHY = "Ticket T-91: a term's access for a competition winner"
SOMEONE_ELSE = "someone.else@example.com"
"""An address a request body claims to act as. It is not the session's, and must not be recorded."""


# ------------------------------------------------------------------------- the table ---


def _shape(path: str) -> str:
    """A path template without its parameters' names: the console writes `{id}` where the API
    writes `{user_id}` or `{institution_id}`."""
    return re.sub(r"\{[^}]+\}", "{}", path)


ROUTES: dict[tuple[str, str], APIRoute] = {
    (method, _shape(mounted.path)): mounted.route
    for mounted in MOUNTED
    if mounted.path.startswith(f"{UPSTREAM_PREFIX}/")
    for method in mounted.methods
}
"""Every route the API mounts on the operator surface the console calls, by method and shape."""


@pytest.mark.parametrize("operation", OPERATIONS, ids=lambda operation: operation.name)
def test_every_operation_the_console_forwards_is_a_route_the_api_mounts(
    operation: Operation,
) -> None:
    """A row with no route would be an operation staff are offered and the API answers `404`
    to; a query parameter the route does not take would be a filter silently ignored."""
    route = ROUTES.get((operation.method, _shape(UPSTREAM_PREFIX + operation.path)))

    assert route is not None, f"the API mounts no route for {operation.name}"
    taken = {parameter.alias for parameter in route.dependant.query_params}
    assert set(operation.query) <= taken


# ------------------------------------------------------------------ the two, together ---


@dataclass(frozen=True)
class Answered:
    """One request the console sent to the API, and what the API said."""

    method: str
    target: str
    status: int
    body: bytes


class Seam(httpx2.AsyncBaseTransport):
    """The console's whole outside, with the real API in it: Google is `world.Google`, and
    anything for the API's address is handed to the API application."""

    def __init__(self, google: Google, api: FastAPI) -> None:
        self._google = google
        self._api = httpx2.ASGITransport(app=api)
        self.answered: list[Answered] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.host != urlsplit(API_URL).hostname:
            return self._google.respond(request)
        answer = await self._api.handle_async_request(request)
        body = await answer.aread()
        self.answered.append(
            Answered(
                method=request.method,
                target=request.url.raw_path.decode("ascii"),
                status=answer.status_code,
                body=body,
            )
        )
        return httpx2.Response(answer.status_code, headers=answer.headers, content=body)


@dataclass
class Desk:
    """A staff member signed in to a console that forwards to the API under test."""

    client: httpx2.AsyncClient
    seam: Seam
    changing: dict[str, str] = field(default_factory=dict)
    """The two headers the dashboard sends with every changing request."""

    async def read(self, path: str, **params: str) -> Any:
        response = await self.client.get(f"/api{path}", params=params)
        return self._passed_through(response)

    async def act(self, path: str, body: dict[str, Any]) -> Any:
        response = await self.client.post(f"/api{path}", json=body, headers=self.changing)
        return self._passed_through(response)

    def _passed_through(self, response: httpx2.Response) -> Any:
        """The API's answer, having checked the console handed it on as it came: the API
        accepted the signature, and its status and body reached the dashboard unchanged."""
        answered = self.seam.answered[-1]
        assert answered.status == httpx2.codes.OK, answered.body
        assert response.status_code == answered.status, response.text
        assert response.content == answered.body
        return response.json()


@pytest.fixture
async def desk(api_app: FastAPI, google: Google) -> AsyncIterator[Desk]:
    seam = Seam(google, api_app)
    console = create_app(console_settings(api_secret=ADMIN_API_SECRET), transport=seam)
    async with (
        console.router.lifespan_context(console),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=console),
            base_url=PUBLIC_URL,
            follow_redirects=False,
        ) as client,
    ):
        # A whole sign-in, as `world.sign_in` makes one for the console's own suite.
        location = (await client.get("/api/auth/login")).headers["location"]
        state = parse_qs(urlsplit(location).query)["state"][0]
        returned = await client.get(
            "/api/auth/callback", params={"code": google.authorize(location), "state": state}
        )
        assert returned.headers["location"] == f"{PUBLIC_URL}/"
        session = (await client.get("/api/session")).json()
        assert session["email"] == STAFF
        yield Desk(client, seam, {"Origin": PUBLIC_URL, CSRF_HEADER: session["csrf_token"]})


async def test_staff_find_an_account_give_it_a_plan_and_take_it_back_through_the_console(
    desk: Desk, database: Database
) -> None:
    address = "Lina.Student+Exams@Example.edu.jo"
    async with database.session() as session:
        user = User(email=address)
        session.add(user)
        await session.flush()
        user_id = user.id
        provisioned = await provision(
            session, **contract(), name="Yarmouk University", tier=Tier.PLUS, seats=2
        )
        institution_id = provisioned.institution.id

    # The lookup: the one operation whose signature covers a query string. `+` and `@` are
    # written as the console encodes them, and the API matched the address they stand for.
    found = await desk.read("/accounts", email=address.upper())
    assert desk.seam.answered[-1].target == (
        "/internal/v1/admin/accounts?email=LINA.STUDENT%2BEXAMS%40EXAMPLE.EDU.JO"
    )
    assert [(row["user_id"], row["email"]) for row in found] == [(str(user_id), address)]

    overview = await desk.read(f"/accounts/{user_id}")
    assert overview["account"]["email"] == address
    assert (overview["plan"]["tier"], overview["plan"]["payer"]) == ("idle", "none")
    assert overview["grant"] is None

    granted = await desk.act(
        f"/accounts/{user_id}/plan/grant",
        {"tier": "pro", "expires_at": None, "evidence": WHY, "operator": SOMEONE_ELSE},
    )
    assert granted["changed"] is True
    assert (granted["account"]["plan"]["tier"], granted["account"]["plan"]["payer"]) == (
        "pro",
        "grant",
    )
    assert (granted["account"]["grant"]["granted_by"], granted["account"]["grant"]["reason"]) == (
        STAFF,
        WHY,
    )
    async with database.session() as session:
        [grant] = (await session.scalars(select(PlanGrant))).all()
    assert (grant.user_id, grant.granted_by) == (user_id, STAFF)

    # No `operator` in the body at all: the console supplies it, and the API requires it.
    revoked = await desk.act(f"/accounts/{user_id}/plan/grant/revoke", {"evidence": WHY})
    assert revoked["changed"] is True
    assert revoked["account"]["plan"]["tier"] == "idle"
    assert revoked["account"]["grant"] is None
    [ended] = revoked["account"]["grants"]
    assert (ended["end_cause"], ended["ended_by"]) == ("revoked", STAFF)

    institutions = await desk.read("/institutions")
    assert [(row["institution_id"], row["name"]) for row in institutions] == [
        (str(institution_id), "Yarmouk University")
    ]

    assert [(sent.method, sent.status) for sent in desk.seam.answered] == [
        ("GET", 200),
        ("GET", 200),
        ("POST", 200),
        ("POST", 200),
        ("GET", 200),
    ]
