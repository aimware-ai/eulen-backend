"""The Kit's part of the API description (§26.1), beside `accounts.openapi`'s part on `/v1`.

The Kit's routes read and answer in two protocols that are described elsewhere by their own
makers, and their clients ship those types. So what is written here is what only Eulen can say: what
each route reads and answers with, and **how it refuses, in the protocol it was asked in**
(`envelopes`), which is never the application's `ErrorResponse`.
"""

from __future__ import annotations

import copy
from typing import Any, Final

from eulen.kit.envelopes import PREFIX

_SCHEMAS: Final = "#/components/schemas/"
_TEXT: Final = {"type": "string"}
_MAYBE: Final = {"type": ["string", "null"]}

FAILURES: Final[dict[str, Any]] = {
    "KitFailure": {
        "title": "KitFailure",
        "description": "How the Kit refuses a request in the Chat Completions or Responses style.",
        "type": "object",
        "required": ["error"],
        "properties": {
            "error": {
                "type": "object",
                "required": ["message", "type", "param", "code"],
                "properties": {"message": _TEXT, "type": _TEXT, "param": _MAYBE, "code": _TEXT},
            }
        },
    },
    "KitMessagesFailure": {
        "title": "KitMessagesFailure",
        "description": "How the Kit refuses a request in the Messages style.",
        "type": "object",
        "required": ["type", "error", "request_id"],
        "properties": {
            "type": {"type": "string", "const": "error"},
            "error": {
                "type": "object",
                "required": ["type", "message", "code"],
                "properties": {"type": _TEXT, "message": _TEXT, "code": _TEXT},
            },
            "request_id": _MAYBE,
        },
    },
}

_ONE: Final = {"$ref": f"{_SCHEMAS}KitFailure"}
_OTHER: Final = {"$ref": f"{_SCHEMAS}KitMessagesFailure"}

_ASKING: Final = frozenset(
    {f"{PREFIX}/v1/chat/completions", f"{PREFIX}/v1/messages", f"{PREFIX}/v1/responses"}
)
"""The routes that answer whole, or as an event stream where the request says `stream: true`."""

_MET_BY_BOTH: Final = (f"{PREFIX}/v1/models", f"{PREFIX}/v1/files", f"{PREFIX}/v1/skills")

_NEVER_ANSWERED: Final = frozenset(
    {
        ("delete", f"{PREFIX}/v1/responses/{{response_id}}"),
        ("get", f"{PREFIX}/v1/responses/{{response_id}}/input_items"),
    }
)
"""What the protocols have and the Kit refuses, saying why."""

_JSON_BODY: Final = {
    "required": True,
    "content": {"application/json": {"schema": {"type": "object", "additionalProperties": True}}},
}
_UPLOAD: Final = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["file"],
                "properties": {"file": {"type": "string", "format": "binary"}, "purpose": _TEXT},
            }
        }
    },
}


def described(document: dict[str, Any]) -> dict[str, Any]:
    """`document` with the Kit's routes described as they are. It is changed and returned."""
    document["components"]["schemas"].update(copy.deepcopy(FAILURES))
    for path, operations in document["paths"].items():
        if not path.startswith(f"{PREFIX}/"):
            continue
        for method, operation in operations.items():
            responses = operation["responses"]
            # The Kit answers a request it could not read with `400`, like any other refusal.
            responses.pop("422", None)
            if (method, path) in _NEVER_ANSWERED:
                responses.pop("200")
            responses["default"] = {
                "description": "A refusal. `code` is stable; `message` says what to change.",
                "content": {"application/json": {"schema": copy.deepcopy(_failure(path))}},
            }
            if path in _ASKING:
                responses["200"]["description"] = "The answer, as events where `stream` is true."
                responses["200"]["content"]["text/event-stream"] = {"schema": dict(_TEXT)}
            if method == "post" and path == f"{PREFIX}/v1/files":
                operation["requestBody"] = copy.deepcopy(_UPLOAD)
            elif method == "post" and "{" not in path:
                operation["requestBody"] = copy.deepcopy(_JSON_BODY)
    return document


def _failure(path: str) -> dict[str, Any]:
    if path.startswith(f"{PREFIX}/v1/messages"):
        return _OTHER
    return {"oneOf": [_ONE, _OTHER]} if path.startswith(_MET_BY_BOTH) else _ONE


__all__ = ["described"]
