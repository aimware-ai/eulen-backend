"""Durable receipts and aggregate spending caps for scoped stopping evaluations."""

from __future__ import annotations

import json
import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from config.base import AppSettings

EVALUATION_ROUTES: Final = {
    "inference": ("deepseek", "api.deepseek.com", ""),
    "gateway": ("openrouter", "openrouter.ai", "/api/v1"),
}
"""The two accounts a paid evaluation may spend on — (provider, host, path) — and nothing else:
the chat model on DeepSeek's own route, every other model on the gateway."""


def _route_is(url: str | None, host: str, path: str) -> bool:
    route = urlsplit(url or "")
    return not (
        route.scheme != "https"
        or route.hostname != host
        or route.port not in (None, 443)
        or route.username
        or route.password
        or route.path.rstrip("/") != path
        or route.query
        or route.fragment
    )


def require_evaluation_route(settings: AppSettings) -> None:
    """The approved published rates apply only to the registered providers and tier."""
    chat_provider, chat_host, chat_path = EVALUATION_ROUTES["inference"]
    gateway_provider, gateway_host, gateway_path = EVALUATION_ROUTES["gateway"]
    if (
        settings.inference_provider != chat_provider
        or settings.model_gateway_provider != gateway_provider
        or settings.inference_service_tier != "standard"
        or not _route_is(settings.inference_base_url, chat_host, chat_path)
        or not _route_is(settings.model_gateway_base_url, gateway_host, gateway_path)
    ):
        raise ValueError(
            "Paid stopping evaluation requires its registered DeepSeek and gateway routes."
        )


COMMIT: Final = re.compile(r"[0-9a-f]{40}")


def require_commit(sha: str) -> str:
    """The commit a scoped CI run's evidence belongs to, or a refusal.

    The workflow passes `$GITHUB_SHA`; an evaluation started without the commit it measures
    has no provenance and is refused. Taken as an argument rather than read from the
    environment, so `config/` stays the only reader of it (§30.3).
    """
    if not COMMIT.fullmatch(sha):
        raise ValueError(
            "This evaluation runs only in scoped GitHub Actions, which passes the commit SHA."
        )
    return sha


def journal(path: Path, event: dict[str, Any]) -> None:
    """Append and sync before further provider work, preserving receipts through crashes."""
    with path.open("a", encoding="utf-8") as output:
        output.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        output.flush()
        os.fsync(output.fileno())


def prior_spend(paths: list[Path]) -> Decimal:
    """Charge previous attempts against the same cap; unknown usage retains its hold."""
    total = Decimal(0)
    for path in paths:
        holds: dict[str, Decimal] = {}
        priced: dict[str, Decimal] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            kind = event["event"]
            if kind not in ("intent", "priced"):
                continue
            identifier = event["id"]
            value = Decimal(event["bound_usd"] if kind == "intent" else event["catalogued_usd"])
            if not value.is_finite() or value < 0:
                raise ValueError("Historical cost evidence must be finite and nonnegative.")
            destination = holds if kind == "intent" else priced
            if identifier in destination:
                raise ValueError("Duplicate historical call IDs require reconciliation.")
            destination[identifier] = value
        if priced.keys() - holds.keys():
            raise ValueError("A priced historical call must have its original intent.")
        if any(value > holds[identifier] for identifier, value in priced.items()):
            raise ValueError("A historical receipt exceeded its held bound.")
        total += sum(
            (priced.get(identifier, bound) for identifier, bound in holds.items()), Decimal(0)
        )
    return total
