"""What the API's own description says of every route at once (§26.1).

FastAPI writes the document from the routes, and each route declares what only it knows: its
answer, its media type, a second status. Three things belong to all of them, and are added here to
the document FastAPI generated. Nothing here runs when a request is served.

**Every `/v1` route can refuse**, and a typed refusal is always an `ErrorResponse`, so each
declares it as the `default` answer. Three answers are written outside the application's own
refusals and are not in that shape, which the description says: the transport's plain `413`
(`security.body_limit`), FastAPI's `400` for a JSON body it cannot decode, and the plain `500` of a
failure nothing handled. The envelope is added here rather than as a router-level response because
FastAPI would put that one under the route's own media type, which on a stream is
`text/event-stream`, and would then stop documenting `422`.

**A `422` is one of two things**: FastAPI's refusal of a request it could not read, as
`eulen.main.handle_validation_error` writes it, or a typed refusal like any other.

**A value that may be null is written in the forms client generators read.** Pydantic writes
`anyOf: [X, {"type": "null"}]`, and Apple's Swift OpenAPI Generator skips the second alternative,
leaving the value required. A typed value becomes `type: [X, "null"]`. A reference, or a closed
list of values, becomes one that need not be there: clients read an absent value and a null alike.
"""

from __future__ import annotations

import copy
from typing import Any, Final

from eulen.accounts.errors import ErrorResponse

_SCHEMAS: Final = "#/components/schemas/"

NULL: Final = {"type": "null"}

REFUSED: Final[dict[str, Any]] = {
    "description": (
        "A typed refusal. Three answers have another shape, so go by the status when the body "
        "cannot be read as this one: a `413` in plain text for a body over the size limit, a `400` "
        'with `{"detail": "…"}` for a JSON body that cannot be decoded, and a `500` in plain text '
        "for an unexpected failure."
    ),
    "content": {"application/json": {"schema": {"$ref": f"{_SCHEMAS}ErrorResponse"}}},
}

UNPROCESSABLE: Final[dict[str, Any]] = {
    "description": "A typed refusal, or what is wrong with a request that could not be read.",
    "content": {
        "application/json": {
            "schema": {
                "oneOf": [
                    {"$ref": f"{_SCHEMAS}ErrorResponse"},
                    {"$ref": f"{_SCHEMAS}HTTPValidationError"},
                ]
            }
        }
    },
}


def described(generated: dict[str, Any]) -> dict[str, Any]:
    """`generated`, FastAPI's document, with what this module's docstring adds to it."""
    document = copy.deepcopy(generated)
    _declare_refusals(document)
    _write_typed_nulls(document)
    _write_optional_nulls(document)
    return document


def _declare_refusals(document: dict[str, Any]) -> None:
    schemas = document.setdefault("components", {}).setdefault("schemas", {})
    envelope = ErrorResponse.model_json_schema(
        mode="serialization", ref_template=f"{_SCHEMAS}{{model}}"
    )
    schemas.update(envelope.pop("$defs"), ErrorResponse=envelope)
    if "HTTPValidationError" in schemas:
        invalid = schemas["HTTPValidationError"]
        # `accounts.router._require_level` answers a sentence here rather than a list.
        problems = invalid["properties"]["detail"]
        invalid["properties"]["detail"] = {
            "title": problems.pop("title"),
            "anyOf": [problems, {"type": "string"}],
        }
        # Always sent, and what tells this shape from the envelope.
        invalid["required"] = ["detail"]
        # `handle_validation_error` never sends the refused value back.
        del schemas["ValidationError"]["properties"]["input"]
    for path, operations in document["paths"].items():
        if not path.startswith("/v1/"):
            continue
        for operation in operations.values():
            responses = operation["responses"]
            if "422" in responses:
                responses["422"] = copy.deepcopy(UNPROCESSABLE)
            responses["default"] = copy.deepcopy(REFUSED)


def _alternatives(schema: Any) -> list[dict[str, Any]] | None:
    """What `schema` may be besides null, or `None` where null is not one of its alternatives."""
    alternatives = schema.get("anyOf") if isinstance(schema, dict) else None
    if not isinstance(alternatives, list) or NULL not in alternatives:
        return None
    return [alternative for alternative in alternatives if alternative != NULL]


def _write_typed_nulls(node: Any) -> None:
    """`type: [X, "null"]`, wherever one typed value or null is meant."""
    for child in node.values() if isinstance(node, dict) else node:
        if isinstance(child, dict | list):
            _write_typed_nulls(child)
    rest = _alternatives(node)
    if rest is None or len(rest) != 1:
        return
    (value,) = rest
    # `null` would have to be one of the values too, which generators do not read.
    if isinstance(value.get("type"), str) and not {"enum", "const"} & value.keys():
        del node["anyOf"]
        node.update(value, type=[value["type"], "null"])
        if node.get("default") is None:
            # Pydantic's own writing of it, which FastAPI leaves out of the schemas it writes.
            node.pop("default", None)


def _write_optional_nulls(document: dict[str, Any]) -> None:
    """The nulls left, each where its value may be left out. One anywhere else (an item of a list,
    a whole answer) has no such form and stays, for `tests/eulen/test_api_description.py` to
    refuse."""
    _leave_out_nullable_properties(document["components"])
    for operations in document["paths"].values():
        for operation in operations.values():
            _leave_out_nullable_properties(operation)
            body = operation.get("requestBody", {})
            for sent in (*operation.get("parameters", ()), *body.get("content", {}).values()):
                if not (sent.get("required") or body.get("required")):
                    _drop_null(sent.get("schema"))


def _leave_out_nullable_properties(node: Any) -> None:
    for child in node.values() if isinstance(node, dict) else node:
        if isinstance(child, dict | list):
            _leave_out_nullable_properties(child)
    properties = node.get("properties") if isinstance(node, dict) else None
    if not isinstance(properties, dict):
        return
    optional = {name for name, schema in properties.items() if _drop_null(schema)}
    required = [name for name in node.pop("required", ()) if name not in optional]
    if required:
        node["required"] = required


def _drop_null(schema: Any) -> bool:
    """Whether `schema` allowed null beside something else, which it then no longer says."""
    rest = _alternatives(schema)
    if rest is None:
        return False
    if len(rest) > 1:
        schema["anyOf"] = rest
        return True
    del schema["anyOf"]
    if "$ref" in rest[0]:
        # The title FastAPI gives a parameter, which beside a reference would rename the schema.
        schema.pop("title", None)
    schema.update(rest[0])
    return True


__all__ = ["NULL", "described"]
