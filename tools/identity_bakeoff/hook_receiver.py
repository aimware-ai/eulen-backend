"""The send-email hook's other end, for the deployed candidate's gate run (§32.115, D20).

The deployment hands every account email to the backend's hook rather than sending it
(`vendors/supabase_auth/config/auth.env.example`), and the entrypoint refuses to start with the
hook switched off. So the battery that runs against the built image needs something at the hook's
address, and what it asks of the mail — a verification link that works — is now a token hash the
identity provider handed the hook. This server is that something: it checks each request's
Standard Webhooks signature as the backend does, keeps the `email_data` of the ones that verify,
and answers `204`.

It is a harness, not the backend: it renders nothing and sends nothing. The backend's own route,
end to end with the real image, is `tools/account_email_e2e.py`'s run in CI. Standard library only,
because the battery runs with nothing installed but `httpx2` and `pyjwt` (`identity-deployed.yml`).
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import socket
import threading
import time
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final

PATH: Final = "/webhooks/account-email"


def free_port() -> int:
    """A port nothing is listening on, chosen by the kernel."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


class HookReceiver:
    """Receives the identity provider's send-email hook and keeps what it was asked to send."""

    def __init__(self, key: bytes) -> None:
        self._key = key
        self.port = free_port()
        self._server: ThreadingHTTPServer | None = None
        self._lock = threading.Lock()
        self._received: list[dict[str, Any]] = []

    @property
    def secret(self) -> str:
        """The key as the identity provider is given it: `v1,whsec_<base64>`."""
        return "v1,whsec_" + base64.b64encode(self._key).decode()

    def start(self) -> None:
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # the name `http.server` dispatches a POST to
                length = int(self.headers.get("content-length", "0"))
                body = self.rfile.read(length)
                if self.path != PATH or not receiver.verifies(self.headers, body):
                    self.send_response(401)
                    self.end_headers()
                    return
                with receiver._lock:
                    receiver._received.append(json.loads(body))
                self.send_response(204)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — stdlib's name
                """Silent: the request carries one-time values, and the log is evidence."""

        # Every interface: the request arrives from a container through the bridge's gateway.
        self._server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def verifies(self, headers: Any, body: bytes) -> bool:
        """Standard Webhooks, as the backend's hook checks it: every `v1` signature against the key,
        in constant time, within five minutes of now."""
        webhook_id = headers.get("webhook-id") or ""
        timestamp = headers.get("webhook-timestamp") or ""
        signature = headers.get("webhook-signature") or ""
        if not webhook_id or not timestamp.isdigit() or abs(time.time() - int(timestamp)) > 300:
            return False
        expected = base64.b64encode(
            hmac.new(self._key, f"{webhook_id}.{timestamp}.".encode() + body, sha256).digest()
        )
        return any(
            hmac.compare_digest(expected, candidate.rstrip(",").removeprefix("v1,").encode())
            for candidate in signature.split()
            if candidate.startswith("v1,")
        )

    async def wait_for(self, email: str, action: str, *, timeout: float = 30.0) -> dict[str, Any]:
        """The `email_data` of the newest `action` message the provider asked for `email`."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                matching = [
                    received["email_data"]
                    for received in self._received
                    if received["user"].get("email") == email
                    and received["email_data"].get("email_action_type") == action
                ]
            if matching:
                found: dict[str, Any] = matching[-1]
                return found
            await asyncio.sleep(0.3)
        raise TimeoutError(f"no {action} message for {email} within {timeout:.0f}s")


__all__ = ["PATH", "HookReceiver", "free_port"]
