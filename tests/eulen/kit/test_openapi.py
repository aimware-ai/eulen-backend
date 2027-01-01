"""The Kit's routes in the API description (`eulen/kit/openapi.py`), held to what they really do."""

from __future__ import annotations

from typing import Any, Final

import pytest

from eulen.kit.envelopes import Fault, Protocol, body
from tests.eulen.kit.conftest import Kit
from tests.eulen.kit.test_answers import QUESTIONS

SCHEMAS: Final = "#/components/schemas/"
ASKING: Final[dict[str, dict[str, Any]]] = {
    "/kit/v1/chat/completions": {
        "model": "eulen",
        "messages": [{"role": "user", "content": QUESTIONS["en"]}],
    },
    "/kit/v1/messages": {
        "model": "eulen",
        "max_tokens": 100,
        "messages": [{"role": "user", "content": QUESTIONS["en"]}],
    },
    "/kit/v1/responses": {"model": "eulen", "input": QUESTIONS["en"]},
}


@pytest.fixture
def document(api_app: Any) -> dict[str, Any]:
    found = api_app.openapi()
    assert isinstance(found, dict)
    return found


def _kit(document: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [
        (path, operation)
        for path, operations in document["paths"].items()
        if path.startswith("/kit/")
        for operation in operations.values()
    ]


def test_every_route_refuses_in_its_own_protocol(document: dict[str, Any]) -> None:
    openai = {"$ref": f"{SCHEMAS}KitFailure"}
    messages = {"$ref": f"{SCHEMAS}KitMessagesFailure"}
    found = _kit(document)

    assert found
    for path, operation in found:
        refusal = operation["responses"]["default"]["content"]["application/json"]["schema"]
        assert "422" not in operation["responses"], path
        if path.startswith("/kit/v1/messages"):
            assert refusal == messages, path
        elif path.startswith(("/kit/v1/chat", "/kit/v1/responses")):
            assert refusal == openai, path
        else:
            assert refusal == {"oneOf": [openai, messages]}, path


@pytest.mark.parametrize(
    ("protocol", "name"),
    [(Protocol.OPENAI, "KitFailure"), (Protocol.ANTHROPIC, "KitMessagesFailure")],
)
def test_a_refusal_has_the_fields_described(
    document: dict[str, Any], protocol: Protocol, name: str
) -> None:
    sent = body(protocol, Fault(400, "invalid_request", "No."), "reference")
    schema = document["components"]["schemas"][name]

    assert set(sent) == set(schema["properties"]) == set(schema["required"])
    assert set(sent["error"]) == set(schema["properties"]["error"]["properties"])


@pytest.mark.parametrize("path", ASKING)
async def test_an_answer_is_of_the_two_types_described(
    kit: Kit, document: dict[str, Any], path: str
) -> None:
    described = document["paths"][path]["post"]["responses"]["200"]["content"]
    sent = ASKING[path]
    whole = await kit.http.post(path, json=sent, headers=kit.headers)
    streamed = await kit.http.post(path, json=sent | {"stream": True}, headers=kit.headers)

    assert set(described) == {"application/json", "text/event-stream"}
    assert whole.headers["content-type"].startswith("application/json")
    assert streamed.headers["content-type"].startswith("text/event-stream")
