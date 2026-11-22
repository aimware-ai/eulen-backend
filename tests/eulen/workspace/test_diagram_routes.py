"""§16.4.1's diagram routes: the rendering contract every client follows, and the preview
that judges a specification and draws a chart (`eulen/workspace/diagrams_router.py`).

The contract is asserted against the constants the server itself renders with, so what a
client is told to run and what an export runs cannot differ.
"""

from __future__ import annotations

import json

import httpx2
from fastapi import status

from eulen.services import diagrams
from tests.conftest import StubIdentityProvider, bearer

TOKEN = "diagram-student"


async def _signed_in(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> None:
    identity.issue(TOKEN)
    assert (await api.get("/v1/me", headers=bearer(TOKEN))).status_code == status.HTTP_200_OK


async def test_the_contract_is_what_the_server_renders_with(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    await _signed_in(api, identity)

    response = await api.get("/v1/capabilities/diagrams", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "fence_languages": {"mermaid": "mermaid", "chart": "chart"},
        "max_characters": 20_000,
        "chart_kinds": ["bar", "line", "pie"],
        "mermaid": {
            "package": "mermaid",
            "version": diagrams.MERMAID_VERSION,
            "npm_integrity": diagrams.MERMAID_NPM_INTEGRITY,
            "initialize": diagrams.MERMAID_CONFIG,
            "appearances": dict(diagrams.MERMAID_APPEARANCES),
            "directives": list(diagrams.MERMAID_DIRECTIVES),
        },
    }
    # What an export draws with is the light appearance's configuration, so a client that
    # follows the appearance and one that passes `initialize` draw a light diagram alike.
    mermaid = response.json()["mermaid"]
    assert mermaid["initialize"] == mermaid["appearances"]["light"]
    assert list(mermaid["appearances"]) == [
        "light",
        "dark",
        "light_more_contrast",
        "dark_more_contrast",
    ]


async def test_a_valid_chart_is_previewed_as_the_drawing_exports_embed(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    await _signed_in(api, identity)
    chart: dict[str, object] = {
        "kind": "pie",
        "categories": ["a", "b"],
        "series": [{"name": "n", "values": [1, 3]}],
    }

    response = await api.post(
        "/v1/diagrams/preview",
        json={"format": "chart", "spec": json.dumps(chart)},
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "status": "valid",
        "reason": None,
        "svg": diagrams.render_chart_svg(diagrams.validate_chart(chart)).decode(),
    }


async def test_a_valid_mermaid_diagram_is_left_to_the_client_to_draw(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    await _signed_in(api, identity)

    response = await api.post(
        "/v1/diagrams/preview",
        json={"format": "mermaid", "spec": "sequenceDiagram\n  A->>B: hi"},
        headers=bearer(TOKEN),
    )

    assert response.json() == {"status": "valid", "reason": None, "svg": None}


async def test_an_invalid_specification_is_an_answer_with_its_reason(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """`200`: a specification that fails is what the preview reports, not a failed request."""
    await _signed_in(api, identity)

    response = await api.post(
        "/v1/diagrams/preview",
        json={"format": "mermaid", "spec": "flowchart TD\n  A --> B\n  click A cb"},
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"status": "invalid", "reason": "disallowed_construct", "svg": None}


async def test_an_unknown_format_is_refused_as_a_malformed_request(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    await _signed_in(api, identity)

    response = await api.post(
        "/v1/diagrams/preview", json={"format": "plantuml", "spec": "x"}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
