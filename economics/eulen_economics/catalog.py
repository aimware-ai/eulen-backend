"""The product's price catalog, read by path (`eulen/accounts/pricing/catalog.toml`).

The simulator prices a token and a vendor call with the same numbers the product charges a
student with, so its cost figures and the ledger's cannot disagree about a rate. It reads the
TOML directly rather than importing `eulen`, because this package runs on its own
(`pyproject.toml`), and it applies the catalog's one rule the same way: the entry in force is
the latest whose `effective_from` has passed.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

CATALOG_PATH = (
    Path(__file__).resolve().parents[2] / "eulen" / "accounts" / "pricing" / "catalog.toml"
)


@dataclass(frozen=True)
class ModelRates:
    """One model's catalogued rates, USD per million tokens."""

    input_per_million: float
    cached_input_per_million: float | None
    output_per_million: float | None
    effective_from: str
    source: str


def _instant(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _entries(path: Path, table: str) -> list[dict[str, object]]:
    """One array-of-tables from the catalog, refused if it is not one."""
    with path.open("rb") as handle:
        document = tomllib.load(handle)
    entries = document.get(table, [])
    if not isinstance(entries, list):
        raise ValueError(f"{path}: `{table}` is not an array of tables.")
    return entries


def _in_force(entries: list[dict[str, object]], at: datetime) -> dict[str, object]:
    live = [entry for entry in entries if _instant(str(entry["effective_from"])) <= at]
    if not live:
        raise LookupError("No catalogued price is in force at that instant.")
    return max(live, key=lambda entry: _instant(str(entry["effective_from"])))


def model_rates(
    provider: str,
    model: str,
    service_tier: str,
    *,
    at: datetime | None = None,
    path: Path = CATALOG_PATH,
) -> ModelRates:
    """The rates in force for one model at `at` (default: now)."""
    moment = at or datetime.now(timezone.utc)
    entries = [
        entry
        for entry in _entries(path, "model")
        if entry["provider"] == provider
        and entry["model"] == model
        and entry["service_tier"] == service_tier
    ]
    entry = _in_force(entries, moment)
    cached = entry.get("cached_input_per_million")
    output = entry.get("output_per_million")
    return ModelRates(
        input_per_million=float(str(entry["input_per_million"])),
        cached_input_per_million=None if cached is None else float(str(cached)),
        output_per_million=None if output is None else float(str(output)),
        effective_from=str(entry["effective_from"]),
        source=str(entry["source"]),
    )


def vendor_unit_usd(
    vendor: str, *, at: datetime | None = None, path: Path = CATALOG_PATH
) -> float:
    """What one billing unit of `vendor` costs at `at` (default: now)."""
    moment = at or datetime.now(timezone.utc)
    entries = [entry for entry in _entries(path, "vendor") if entry["vendor"] == vendor]
    entry = _in_force(entries, moment)
    return float(str(entry["usd_per_1000"])) / 1000.0
