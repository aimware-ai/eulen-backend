"""The API's route table and OpenAPI document, dumped on one tree and compared with another.

**What it is for.** F7 (`EULEN_MODULAR_MONOLITH.md` §8.1): a work package that touches routing
proves the route table and the OpenAPI document unchanged, the way §5.5 proved them when
mounting moved to the registry. Each tree is dumped from its own checkout, and the two dumps are
compared:

    uv run --frozen python -m tools.route_surface dump BASE.json     # in the base checkout
    uv run --frozen python -m tools.route_surface dump HEAD.json     # in the head checkout
    uv run --frozen python -m tools.route_surface compare BASE.json HEAD.json

`compare` exits 0 when the two are identical. Otherwise it prints a JSON pointer to each
difference (at most `REPORTED_DIFFERENCES` of them, then the total) and exits 1.

**The application is built the way the tests build it**, `create_app(load_settings(TEST))` with
no lifespan, so nothing connects to a database, Redis or a provider (`tests/eulen/test_main.py`).

**The route tree is flattened.** FastAPI keeps an included router as one `app.routes` entry
(`original_router`) rather than splicing its routes in, so a walk over `app.routes` alone sees a
handful of opaque entries and none of the `/v1` surface. The walk here descends into them as
`tests/eulen/accounts/test_authorization.py`'s `_walk` does. Each route is recorded in mount order
with its router, kind, prefixed path, sorted methods, name, endpoint (`module:qualname`) and
`include_in_schema`.

**"Identical" means byte-identical as served.** The dump keeps the OpenAPI document with its key
order, and the SHA-256 of the bytes `JSONResponse` renders for it, which is the response FastAPI
serves at `/openapi.json`. The comparison checks key order as well as values, so a reordering
the served bytes would show is a difference here too.

**The document alone, for a client team:**

    uv run --frozen python -m tools.route_surface document OUT.json

writes what `/openapi.json` would serve, indented, with the live API as its server. The application
itself names none, so that a local `/docs` calls the backend that served it. A deployment serves
no such page (§26.3), so this is how someone outside the repository gets it. Nothing is fixed by
hand afterwards: `eulen/accounts/openapi.py` says what makes it readable by Apple's Swift OpenAPI
Generator.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, Final

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.routing import BaseRoute

from config import Environment, load_settings
from eulen.main import create_app

REPORTED_DIFFERENCES: Final = 50
"""How many differences `compare` prints before it gives only the total."""

_SHOWN_VALUE_CHARACTERS: Final = 200
"""How much of each differing value a reported line quotes."""


LIVE_SERVERS: Final = ({"url": "https://api.eulen.ai"},)
"""The `servers` of the document written for a client team."""


def served_bytes(document: dict[str, Any]) -> bytes:
    """The OpenAPI document exactly as FastAPI serves it at `/openapi.json`."""
    return bytes(JSONResponse(document).body)


def _walk(
    routes: Sequence[BaseRoute], prefix: str = "", router: str = "app"
) -> Iterator[tuple[str, str, BaseRoute]]:
    """Each mounted route with its full prefix and the router it was mounted through."""
    for position, route in enumerate(routes):
        included = getattr(route, "original_router", None)
        if included is not None:
            context = getattr(route, "include_context", None)
            nested = prefix + getattr(context, "prefix", "")
            yield from _walk(included.routes, nested, f"{router}>{nested or '/'}#{position}")
        else:
            yield prefix, router, route


def _row(prefix: str, router: str, route: BaseRoute) -> dict[str, Any]:
    endpoint = getattr(route, "endpoint", None)
    return {
        "router": router,
        "kind": type(route).__name__,
        "path": prefix + getattr(route, "path", ""),
        "methods": sorted(getattr(route, "methods", None) or ()),
        "name": getattr(route, "name", ""),
        "endpoint": "" if endpoint is None else f"{endpoint.__module__}:{endpoint.__qualname__}",
        "include_in_schema": getattr(route, "include_in_schema", None),
    }


def _application() -> FastAPI:
    return create_app(load_settings(Environment.TEST))


def surface() -> dict[str, Any]:
    """The route table and the OpenAPI document of the application this checkout builds."""
    app = _application()
    document = app.openapi()
    return {
        "routes": [_row(prefix, router, route) for prefix, router, route in _walk(app.routes)],
        "openapi_sha256": hashlib.sha256(served_bytes(document)).hexdigest(),
        "openapi": document,
    }


def _shown(value: object) -> str:
    text = repr(value)
    if len(text) <= _SHOWN_VALUE_CHARACTERS:
        return text
    return text[:_SHOWN_VALUE_CHARACTERS] + "…"


def differences(base: object, head: object, pointer: str = "") -> list[str]:
    """A line per JSON pointer at which `head` differs from `base`, key order included."""
    where = pointer or "/"
    if isinstance(base, dict) and isinstance(head, dict):
        found: list[str] = []
        if list(base) != list(head):
            found.append(f"{where}: keys {_shown(list(base))} -> {_shown(list(head))}")
        for key in base:
            if key in head:
                found += differences(base[key], head[key], f"{pointer}/{key}")
        return found
    if isinstance(base, list) and isinstance(head, list):
        found = []
        if len(base) != len(head):
            found.append(f"{where}: length {len(base)} -> {len(head)}")
        for index, (left, right) in enumerate(zip(base, head, strict=False)):
            found += differences(left, right, f"{pointer}/{index}")
        return found
    if type(base) is type(head) and base == head:
        return []
    return [f"{where}: {_shown(base)} -> {_shown(head)}"]


def _summary(captured: dict[str, Any]) -> str:
    routers = {row["router"] for row in captured["routes"] if row["router"] != "app"}
    return (
        f"{len(captured['routes'])} routes, {len(routers)} routers, "
        f"{len(captured['openapi'].get('paths', {}))} OpenAPI paths, "
        f"openapi sha256 {captured['openapi_sha256']}\n"
    )


def dump(out: Path) -> int:
    """Write this checkout's route table and OpenAPI document to `out`. Returns an exit code."""
    captured = surface()
    out.write_text(json.dumps(captured, ensure_ascii=False, indent=1), encoding="utf-8")
    sys.stdout.write(_summary(captured))
    return 0


def write_document(out: Path) -> int:
    """Write this checkout's OpenAPI document alone to `out`, naming the live API. Returns an exit
    code."""
    document = _application().openapi() | {"servers": list(LIVE_SERVERS)}
    text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    out.write_text(text, encoding="utf-8", newline="\n")
    sys.stdout.write(f"{len(document['paths'])} OpenAPI paths written to {out}\n")
    return 0


def compare(base_path: Path, head_path: Path) -> int:
    """Report every difference between two dumps. Returns 0 when there is none, else 1."""
    base = json.loads(base_path.read_text(encoding="utf-8"))
    head = json.loads(head_path.read_text(encoding="utf-8"))
    found = differences(base, head)
    for line in found[:REPORTED_DIFFERENCES]:
        sys.stdout.write(line + "\n")
    if not found:
        sys.stdout.write("identical: " + _summary(head))
        return 0
    sys.stdout.write(f"{len(found)} differences\n")
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point: `dump OUT.json`, `compare BASE.json HEAD.json` or `document OUT.json`."""
    parser = argparse.ArgumentParser(prog="python -m tools.route_surface", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    dumping = commands.add_parser("dump", help="write this checkout's route table and OpenAPI")
    dumping.add_argument("out", type=Path)
    comparing = commands.add_parser("compare", help="report differences between two dumps")
    comparing.add_argument("base", type=Path)
    comparing.add_argument("head", type=Path)
    writing = commands.add_parser("document", help="write the OpenAPI document alone")
    writing.add_argument("out", type=Path)
    arguments = parser.parse_args(argv)
    if arguments.command == "dump":
        return dump(arguments.out)
    if arguments.command == "document":
        return write_document(arguments.out)
    return compare(arguments.base, arguments.head)


if __name__ == "__main__":
    raise SystemExit(main())
