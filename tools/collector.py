"""An in-process stand-in for Tinybird's Events API, for harnesses that measure a run's
cost stream without a Tinybird account (§25.2).

Pointed at by `ANALYTICS_API_URL` for the length of one run, it holds every row
`CostLedgerStream.record` sends, so a harness reads the same per-call stream production
writes — the only place a turn's post-turn work and its answer sit side by side.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final
from urllib.parse import urlsplit

from eulen.accounts.events.tinybird import EVENTS_PATH

COLLECTOR_TOKEN: Final = "local-collector"
"""The bearer token the collector expects. Not a secret: it authenticates a socket bound
to the loopback interface for the length of one run."""


def _parse(body: bytes) -> tuple[list[dict[str, Any]], int]:
    """The rows in a newline-delimited JSON body, and how many lines were not objects."""
    rows: list[dict[str, Any]] = []
    unreadable = 0
    for line in body.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            unreadable += 1
            continue
        if isinstance(parsed, dict):
            rows.append(parsed)
        else:
            unreadable += 1
    return rows, unreadable


class Collector:
    """Holds what it was sent through the one request the stream makes.

    Implements exactly a POST of newline-delimited JSON to `/v0/events` with a bearer token,
    and nothing else. Anything unrecognised is refused rather than accepted, so a change to
    the ingest contract fails a run loudly instead of letting it measure an empty stream.

    **What was refused is counted in rows, not requests.** A refusal is a number of cost rows
    the measurement did not see, so `refused_rows` is what a caller compares against what it
    expected; `refused` counts the requests, which says nothing about how much was lost. A
    body with an unparseable line is refused whole rather than half-stored, so the collector
    and the client agree about what arrived.
    """

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.refused = 0
        self.refused_rows = 0
        self._lock = threading.Lock()
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                # Read before deciding: answering with the body unread lets the socket close
                # under it, and the client sees a reset instead of the refusal.
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                parsed, unreadable = _parse(body)
                authorised = self.headers.get("Authorization") == f"Bearer {COLLECTOR_TOKEN}"
                if not authorised:
                    status = 401
                elif urlsplit(self.path).path != EVENTS_PATH:
                    status = 404
                elif unreadable:
                    status = 400
                else:
                    status = None
                if status is not None:
                    with collector._lock:
                        collector.refused += 1
                        collector.refused_rows += len(parsed) + unreadable
                    self.send_response(status)
                    self.end_headers()
                    return
                with collector._lock:
                    collector.rows.extend(parsed)
                self.send_response(202)
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host!s}:{port}"

    def __enter__(self) -> Collector:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()


__all__ = ["COLLECTOR_TOKEN", "Collector"]
