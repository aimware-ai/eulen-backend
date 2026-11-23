"""§16.4.1's diagram routes: what a client needs to recognise a diagram, and the preview that
judges a specification and answers with its pictures (`eulen/workspace/diagrams_router.py`).

The pictures themselves are drawn in the diagram browser and tested there
(`tests/eulen/services/test_diagrams.py`); here the renderer is a recording double, so what is
checked is the route: what it validates, what it hands the renderer, what a client receives, and
that only a drawing counts against the account's limit.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import cast

import httpx2
from fastapi import FastAPI, status

from eulen.accounts.dependencies import STATE_ATTRIBUTE as ACCOUNTS_STATE_ATTRIBUTE
from eulen.accounts.dependencies import AccountsRuntime
from eulen.services import diagrams
from eulen.services.diagrams import ChartSpec, DiagramPictures, MermaidSpec, PictureRenderer
from eulen.workspace.runtime import STATE_ATTRIBUTE
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.workspace.conftest import workspace_of

TOKEN = "diagram-student"

LIGHT = b"\x89PNG light"
DARK = b"\x89PNG dark"


class _Drawing(PictureRenderer):
    """A renderer that draws without a browser: each call is recorded, `admit` is awaited as the
    real one awaits it before a drawing, and the answer is `outcome`."""

    __slots__ = ("asked", "outcome", "wait")

    def __init__(
        self,
        outcome: DiagramPictures | diagrams.DiagramInvalidReason | None,
        wait: float | None = None,
    ) -> None:
        super().__init__(browser_url=None, timeout_seconds=1.0)
        self.asked: list[MermaidSpec | ChartSpec] = []
        self.outcome = outcome
        self.wait = wait

    def retry_after(self) -> float | None:
        return self.wait

    async def pictures(
        self,
        spec: MermaidSpec | ChartSpec,
        *,
        admit: Callable[[], Awaitable[None]] | None = None,
    ) -> DiagramPictures | None:
        self.asked.append(spec)
        if self.outcome is None:
            return None
        if admit is not None:
            await admit()
        if isinstance(self.outcome, diagrams.DiagramInvalidReason):
            raise diagrams.DiagramValidationError(self.outcome, "refused when drawn")
        return self.outcome


def _install(app: FastAPI, renderer: _Drawing) -> _Drawing:
    setattr(app.state, STATE_ATTRIBUTE, replace(workspace_of(app), pictures=renderer))
    return renderer


def _drawn() -> DiagramPictures:
    return DiagramPictures(light=LIGHT, dark=DARK, width=320.0, height=180.5)


async def _signed_in(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> None:
    identity.issue(TOKEN)
    assert (await api.get("/v1/me", headers=bearer(TOKEN))).status_code == status.HTTP_200_OK


async def _preview(api: httpx2.AsyncClient, diagram_format: str, spec: str) -> httpx2.Response:
    return await api.post(
        "/v1/diagrams/preview",
        json={"format": diagram_format, "spec": spec},
        headers=bearer(TOKEN),
    )


async def test_the_capabilities_name_what_is_recognised_and_nothing_to_draw_with(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """No Mermaid release, configuration or appearance is published: a client draws nothing."""
    await _signed_in(api, identity)

    response = await api.get("/v1/capabilities/diagrams", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "fence_languages": {"mermaid": "mermaid", "chart": "chart"},
        "max_characters": 20_000,
        "chart_kinds": ["bar", "line", "pie"],
        "mermaid_kinds": list(diagrams.MERMAID_DIRECTIVES),
    }


async def test_a_valid_chart_is_answered_with_its_two_pictures(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    await _signed_in(api, identity)
    renderer = _install(api_app, _Drawing(_drawn()))
    chart: dict[str, object] = {
        "kind": "pie",
        "categories": ["a", "b"],
        "series": [{"name": "n", "values": [1, 3]}],
    }

    response = await _preview(api, "chart", json.dumps(chart))

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "status": "valid",
        "reason": None,
        "pictures": {
            "width": 320.0,
            "height": 180.5,
            "light": "data:image/png;base64," + base64.b64encode(LIGHT).decode(),
            "dark": "data:image/png;base64," + base64.b64encode(DARK).decode(),
        },
        "retry_after_seconds": None,
    }
    assert renderer.asked == [diagrams.validate_chart(chart)]


async def test_a_valid_mermaid_diagram_is_drawn_by_the_server_too(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    await _signed_in(api, identity)
    renderer = _install(api_app, _Drawing(_drawn()))

    response = await _preview(api, "mermaid", "sequenceDiagram\n  A->>B: hi")

    assert response.json()["status"] == "valid"
    assert response.json()["pictures"]["light"].startswith("data:image/png;base64,")
    assert renderer.asked == [MermaidSpec(text="sequenceDiagram\n  A->>B: hi")]


async def test_a_specification_carrying_its_own_colors_is_valid_and_drawn(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Founder decision, 2026-11-23: a directive or a style statement is never a reason to
    refuse a specification. The renderer is handed it exactly as written; the colors are left
    out only in what Mermaid draws (`drawable`)."""
    await _signed_in(api, identity)
    renderer = _install(api_app, _Drawing(_drawn()))
    spec = (
        '%%{init: {"theme": "dark"}}%%\nflowchart TD\n  A:::hot --> B\n'
        "  classDef hot fill:#f96\n  style B fill:#f00"
    )

    response = await _preview(api, "mermaid", spec)

    assert response.json()["status"] == "valid"
    assert renderer.asked == [MermaidSpec(text=spec)]


async def test_an_invalid_specification_is_an_answer_with_its_reason_and_never_drawn(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """`200`: a specification that fails is what the preview reports, not a failed request."""
    await _signed_in(api, identity)
    renderer = _install(api_app, _Drawing(_drawn()))

    response = await _preview(api, "mermaid", "flowchart TD\n  A --> B\n  click A cb")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "status": "invalid",
        "reason": "disallowed_construct",
        "pictures": None,
        "retry_after_seconds": None,
    }
    assert renderer.asked == []


async def test_a_verdict_reached_while_drawing_is_an_invalid_answer(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Mermaid's own parser, or a layout larger than any picture, decides only when drawn."""
    await _signed_in(api, identity)
    _install(api_app, _Drawing(diagrams.DiagramInvalidReason.MALFORMED))

    response = await _preview(api, "mermaid", "flowchart TD\n  A -->")

    assert response.json() == {
        "status": "invalid",
        "reason": "malformed",
        "pictures": None,
        "retry_after_seconds": None,
    }


async def test_a_diagram_that_cannot_be_drawn_now_is_valid_and_says_when_to_ask_again(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """A client shows the source meanwhile; the wait is whole seconds, rounded up, never 0."""
    await _signed_in(api, identity)
    _install(api_app, _Drawing(None, wait=4.2))

    response = await _preview(api, "mermaid", "flowchart TD\n  A --> B")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "status": "valid",
        "reason": None,
        "pictures": None,
        "retry_after_seconds": 5,
    }


async def test_the_configured_renderer_draws_nothing_without_a_browser(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """The lifespan's own renderer, with no browser configured (a development machine): the
    answer is valid, with no pictures and no wait — asking again will not draw one — and nothing
    fails."""
    await _signed_in(api, identity)

    response = await _preview(api, "mermaid", "flowchart TD\n  A --> B")

    assert response.json() == {
        "status": "valid",
        "reason": None,
        "pictures": None,
        "retry_after_seconds": None,
    }


async def test_drawing_counts_against_the_accounts_hourly_limit(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """§6.4 over the wire, against the real limiter: the drawing past the bound is a bare `429`
    that says when to come back."""
    accounts = cast(AccountsRuntime, getattr(api_app.state, ACCOUNTS_STATE_ATTRIBUTE))
    setattr(
        api_app.state,
        ACCOUNTS_STATE_ATTRIBUTE,
        replace(
            accounts,
            settings=accounts.settings.model_copy(update={"diagram_render_rate_limit_per_hour": 1}),
        ),
    )
    await _signed_in(api, identity)
    _install(api_app, _Drawing(_drawn()))

    first = await _preview(api, "mermaid", "flowchart TD\n  A --> B")
    second = await _preview(api, "mermaid", "flowchart TD\n  A --> C")

    assert first.status_code == status.HTTP_200_OK
    assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert second.json()["error"]["code"] == "rate_limited"
    assert int(second.headers["Retry-After"]) >= 1


async def test_an_unknown_format_is_refused_as_a_malformed_request(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    await _signed_in(api, identity)

    response = await api.post(
        "/v1/diagrams/preview", json={"format": "plantuml", "spec": "x"}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
