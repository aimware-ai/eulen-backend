"""The API description, as a client team generates from it (§26.1, `eulen/accounts/openapi.py`).

Most of these hold for every route rather than for a list of them, so a route added later is held
to them too.
"""

from __future__ import annotations

from collections.abc import Iterator
from enum import Enum
from typing import Annotated, Any, Literal, get_type_hints

import pytest
from fastapi import FastAPI, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
from pydantic import BaseModel

from config import Environment, load_settings
from eulen.accounts.errors import ErrorCode, ErrorResponse
from eulen.accounts.openapi import NULL, described
from eulen.main import create_app, handle_validation_error
from eulen.security.body_limit import MAX_BODY_BYTES

ERROR = {"$ref": "#/components/schemas/ErrorResponse"}


@pytest.fixture(scope="module")
def app() -> FastAPI:
    return create_app(load_settings(Environment.TEST))


@pytest.fixture(scope="module")
def document(app: FastAPI) -> dict[str, Any]:
    return app.openapi()


def _operations(document: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    for path, operations in document["paths"].items():
        for method, operation in operations.items():
            yield f"{method.upper()} {path}", operation


def _bare_nulls(node: Any, pointer: str = "") -> Iterator[str]:
    if node == NULL:
        yield pointer
    children = (
        node.items()
        if isinstance(node, dict)
        else enumerate(node)
        if isinstance(node, list)
        else ()
    )
    for key, child in children:
        yield from _bare_nulls(child, f"{pointer}/{key}")


def _streaming(app: FastAPI) -> set[str]:
    """Every published operation whose handler returns a stream."""
    found = set()
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        if not isinstance(route, APIRoute) or not route.include_in_schema:
            continue
        returned = get_type_hints(route.endpoint).get("return")
        if isinstance(returned, type) and issubclass(returned, StreamingResponse):
            found |= {f"{method} {context.path}" for method in route.methods or ()}
    return found


def test_a_streaming_route_says_it_streams(app: FastAPI, document: dict[str, Any]) -> None:
    streaming = _streaming(app)
    declared = {
        name
        for name, operation in _operations(document)
        if operation["responses"].get("200", {}).get("content")
        == {"text/event-stream": {"schema": {"type": "string"}}}
    }

    assert len(streaming) >= 9
    assert declared == streaming


def test_no_answer_is_left_undescribed(document: dict[str, Any]) -> None:
    """`{}` is what FastAPI writes for a handler that returns a `Response` and declares nothing:
    JSON of any shape, whatever the route really sends."""
    undescribed = [
        f"{name} {status}"
        for name, operation in _operations(document)
        for status, response in operation["responses"].items()
        if response.get("content", {}).get("application/json", {}).get("schema") == {}
    ]

    assert undescribed == []


def test_every_product_route_declares_the_error_envelope(document: dict[str, Any]) -> None:
    product = [(name, op) for name, op in _operations(document) if " /v1/" in name]

    assert product
    for name, operation in product:
        refusal = operation["responses"].get("default", {})
        assert refusal.get("content") == {"application/json": {"schema": ERROR}}, name


def test_no_null_stands_alone(document: dict[str, Any]) -> None:
    assert list(_bare_nulls(document)) == []


def test_nothing_a_request_must_carry_is_described_as_optional(
    app: FastAPI, document: dict[str, Any]
) -> None:
    """A nullable reference becomes a property that may be left out. In an answer that costs a
    client nothing; in a request it would describe one the route refuses."""
    generated = FastAPI.openapi(app)["components"]["schemas"]
    schemas = document["components"]["schemas"]
    sent: set[str] = set()

    def collect(node: Any) -> None:
        if isinstance(node, dict):
            name = str(node.get("$ref", "")).rpartition("/")[2]
            if name and name not in sent:
                sent.add(name)
                collect(schemas[name])
        for child in node.values() if isinstance(node, dict) else node:
            if isinstance(child, dict | list):
                collect(child)

    for _, operation in _operations(document):
        collect(operation.get("requestBody", {}))

    assert sent
    for name in sent:
        assert schemas[name].get("required", []) == generated[name].get("required", []), name


def test_an_error_code_is_an_open_string_that_names_todays(document: dict[str, Any]) -> None:
    code = document["components"]["schemas"]["ErrorCode"]

    assert code["type"] == "string"
    assert "enum" not in code
    assert all(member.value in code["description"] for member in ErrorCode)


def test_the_application_names_no_server(document: dict[str, Any]) -> None:
    """So a local `/docs` calls the backend that served it, never the live one."""
    assert "servers" not in document


def test_an_unreadable_request_is_answered_as_described(document: dict[str, Any]) -> None:
    """The real `422`, held to its description: the same properties, no more and none missing."""
    probe = FastAPI()
    probe.add_exception_handler(RequestValidationError, handle_validation_error)

    @probe.get("/")
    async def read(size: Annotated[int, Query(le=5)]) -> None:
        del size

    answers = [TestClient(probe).get("/", params={"size": size}) for size in ("nine", "9")]
    schemas = document["components"]["schemas"]
    described_body, problem = schemas["HTTPValidationError"], schemas["ValidationError"]

    for answer in answers:
        assert answer.status_code == 422
        body = answer.json()
        assert set(body) == set(described_body["required"]) == set(described_body["properties"])
        for found in body["detail"]:
            assert set(problem["required"]) <= set(found) <= set(problem["properties"])


def test_the_answers_outside_the_envelope_are_as_described(document: dict[str, Any]) -> None:
    """The three the `default` answer's description names, from the application itself."""
    app = create_app(load_settings(Environment.TEST))

    @app.get("/fails")
    async def fail() -> None:
        raise RuntimeError

    client = TestClient(app, raise_server_exceptions=False)
    json_body = {"Content-Type": "application/json"}
    oversized = client.post(
        "/v1/threads", content=b"", headers=json_body | {"Content-Length": str(MAX_BODY_BYTES + 1)}
    )
    undecodable = client.post("/v1/threads", content=b'{"title": "\xff"}', headers=json_body)
    unexpected = client.get("/fails")

    assert oversized.status_code == 413
    assert undecodable.status_code == 400
    assert unexpected.status_code == 500
    for plain in (oversized, unexpected):
        assert plain.headers["Content-Type"].startswith("text/plain")
    assert set(undecodable.json()) == {"detail"}
    assert isinstance(undecodable.json()["detail"], str)

    description = document["paths"]["/v1/threads"]["post"]["responses"]["default"]["description"]
    assert "`413` in plain text" in description
    assert '`400` with `{"detail": "…"}`' in description
    assert "`500` in plain text" in description


def test_a_422_may_be_either_refusal(document: dict[str, Any]) -> None:
    """Neither shape is the other, so a client can tell which it was given."""
    declared = [
        operation["responses"]["422"]["content"]["application/json"]["schema"]
        for name, operation in _operations(document)
        if "422" in operation["responses"]
    ]

    assert declared
    either = {"oneOf": [ERROR, {"$ref": "#/components/schemas/HTTPValidationError"}]}
    assert all(schema == either for schema in declared)
    assert document["components"]["schemas"]["ErrorResponse"]["required"] == ["error"]
    assert set(ErrorResponse.model_fields) == {"error"}


@pytest.mark.parametrize("vendor", ["zotero", "mendeley"])
def test_a_reference_manager_callback_redirects_or_answers_the_handle(
    document: dict[str, Any], vendor: str
) -> None:
    responses = document["paths"][f"/v1/reference-managers/{vendor}/callback"]["get"]["responses"]

    assert responses["200"]["content"] == {
        "application/json": {"schema": {"$ref": "#/components/schemas/AuthorizedResponse"}}
    }
    assert "Location" in responses["303"]["headers"]
    assert "content" not in responses["303"]


@pytest.mark.parametrize("kind", ["library/items/{item_id}", "attachments/{attachment_id}"])
def test_a_reference_list_is_described_in_its_three_formats(
    document: dict[str, Any], kind: str
) -> None:
    answer = document["paths"][f"/v1/{kind}/references"]["get"]["responses"]["200"]

    assert answer["content"] == {
        "application/json": {"schema": {"$ref": "#/components/schemas/ReferenceList"}},
        "application/x-bibtex": {"schema": {"type": "string"}},
        "application/x-research-info-systems": {"schema": {"type": "string"}},
    }


@pytest.mark.parametrize("kind", ["bookmark", "pin", "passage", "reference"])
def test_saving_what_is_already_saved_is_described(document: dict[str, Any], kind: str) -> None:
    responses = document["paths"][f"/v1/library/items/{kind}"]["post"]["responses"]

    assert responses["200"]["content"] == responses["201"]["content"]


def test_the_picture_upload_describes_its_body(document: dict[str, Any]) -> None:
    body = document["paths"]["/v1/me/picture"]["put"]["requestBody"]

    assert body["required"] is True
    assert set(body["content"]) == {"image/jpeg", "image/png", "image/webp"}


class _Colour(Enum):
    RED = "red"


class _Inner(BaseModel):
    word: str


class _Sample(BaseModel):
    typed: str | None
    listed: list[int | None]
    reference: _Inner | None
    colour: _Colour | None
    fixed: Literal["cancel"] | None
    either: _Inner | _Colour | None
    kept: int


def test_each_kind_of_null_is_written_as_a_generator_reads_it() -> None:
    probe = FastAPI()

    @probe.get("/")
    async def read(colour: _Colour | None = None) -> _Sample:
        raise NotImplementedError(colour)

    generated = probe.openapi()
    result = described(generated)
    sample = result["components"]["schemas"]["_Sample"]
    properties = sample["properties"]

    assert properties["typed"] == {"title": "Typed", "type": ["string", "null"]}
    assert properties["listed"]["items"] == {"type": ["integer", "null"]}
    assert properties["reference"] == {"$ref": "#/components/schemas/_Inner"}
    assert properties["fixed"] == {"title": "Fixed", "type": "string", "const": "cancel"}
    assert properties["either"]["anyOf"] == [
        {"$ref": "#/components/schemas/_Inner"},
        {"$ref": "#/components/schemas/_Colour"},
    ]
    assert sample["required"] == ["typed", "listed", "kept"]
    (parameter,) = result["paths"]["/"]["get"]["parameters"]
    assert parameter["schema"] == {"$ref": "#/components/schemas/_Colour"}
    assert list(_bare_nulls(result)) == []
    assert list(_bare_nulls(generated)), "the document FastAPI generated is left as it was"


def test_a_null_with_no_such_form_is_left_to_be_refused() -> None:
    """An item of a list cannot be left out of it, so the null stays and
    `test_no_null_stands_alone` fails, rather than the description quietly denying it."""
    probe = FastAPI()

    @probe.get("/")
    async def read() -> list[_Inner | None]:
        raise NotImplementedError

    assert len(list(_bare_nulls(described(probe.openapi())))) == 1
