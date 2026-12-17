"""The price catalog: every rate Eulen charges a student against, from one file (§18.3,
§25.2).

**Why this exists.** Rates used to live in three places at once — three environment
settings for the chat model, six more for vendors, and a hand-copied table in the economics
simulator — with nothing tying a rate to the model it priced. A model change meant editing
all of them, and forgetting one meant charging a student at a price nobody was paying. The
catalog replaces every one of them: a rate is a fact about a *(provider, model, tier)* at an
*instant*, it is stated once, and everything that turns usage into money asks for it here.

**A missing price is a refusal, never a guess.** `model_price` and `vendor_price` raise
rather than fall back. The application refuses to start on an unpriced inference model
(`eulen.accounts.pricing.readiness`), and an unpriced vendor makes its capability report `absent`
rather than serve a student at a cost nobody can state.

**Effective-dated and append-only.** A call is priced by the entry in force at the instant
it started. An entry is never edited: its economic content is hashed into a `version` that
every ledger line records, and `catalog.lock` pins those versions in file order so a changed
or deleted entry fails the suite. Correcting a price is appending a new entry for the same
key with a later `effective_from` — which is also exactly what a provider's price change is —
and `--lock`, the sanctioned writer, refuses one dated at or before the entry it supersedes,
because that would reprice instants already charged.

**Exact by construction.** Rates are validated to at most four decimal places, so a token
cost `tokens × rate ÷ 1,000,000` is exact at the ledger's ten decimal places
(`metering.COST_SCALE`) and a vendor cost `units × rate ÷ 1,000` is exact at seven. No
rounding stands between a vendor's published number and what a student is charged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import Any, Final

from eulen.accounts.pricing.vendors import Vendor, VendorUnit, unit_for

CATALOG_PATH: Final = Path(__file__).with_name("catalog.toml")
LOCK_PATH: Final = Path(__file__).with_name("catalog.lock")

SCHEMA: Final = 1
"""The catalog file's format version. A reader refuses any other rather than guessing."""

MAX_RATE_PLACES: Final = 4
"""The most decimal places a rate may carry — the bound that keeps every cost exact."""

_VERSION: Final = re.compile(r"[0-9a-f]{12}")
"""The exact shape `_version` produces, and the only thing `catalog.lock` may pin."""

_MILLION: Final = Decimal(1_000_000)
_THOUSAND: Final = Decimal(1000)


class CatalogError(ValueError):
    """The catalog file is malformed. Raised at load, so a bad entry fails the process
    that reads it rather than the first student whose call it would have priced."""


class UnpricedError(LookupError):
    """No entry is in force for what was asked. Never answered with a default."""


class UnpricedModelError(UnpricedError):
    """No price is in force for this *(provider, model, tier)* at this instant."""

    def __init__(self, key: ModelKey, at: datetime) -> None:
        self.key = key
        self.at = at
        super().__init__(
            f"No price is catalogued for {key.provider}/{key.model} ({key.service_tier}) "
            f"at {at.isoformat()}. Add an entry to eulen/accounts/pricing/catalog.toml."
        )


class UnpricedVendorError(UnpricedError):
    """No price is in force for this vendor at this instant."""

    def __init__(self, vendor: Vendor, at: datetime) -> None:
        self.vendor = vendor
        self.at = at
        super().__init__(
            f"No price is catalogued for vendor {vendor.value} at {at.isoformat()}. "
            "Add an entry to eulen/accounts/pricing/catalog.toml."
        )


class ModelKind(StrEnum):
    """What a model is billed for.

    A chat model bills input, cached input and output tokens; embedding and reranking bill
    input tokens alone; a transcription model bills seconds of audio, the one unit here that
    is not a token (the gateway reports it as `usage.seconds`).
    """

    CHAT = "chat"
    EMBEDDING = "embedding"
    RERANKING = "reranking"
    TRANSCRIPTION = "transcription"


@dataclass(frozen=True, slots=True, order=True)
class ModelKey:
    """Who serves which model at which tier — the identity a rate belongs to.

    The service tier is part of the key because a provider that sells tiers prices each one
    differently, so a key without it would let a tier change reprice every call silently.
    """

    provider: str
    model: str
    service_tier: str


SERVED_AS: Final[Mapping[str, frozenset[str]]] = {
    "cohere/embed-5-fast": frozenset({"embed-v5.0-fast"}),
    "qwen/qwen3-embedding-4b": frozenset({"Qwen/Qwen3-Embedding-4B"}),
}
"""What the gateway answers a request for each catalogued model with, where that is not the
slug asked for: the upstream's own name for the same model
(`eval/stop/validation/evidence/visual-42772203815-1.jsonl`; run 49020994998 for the text
embedder). A model missing here is answered under the name it was asked for."""


def served_by(requested: str, answered: object) -> bool:
    """Whether the model named in an answer is the one asked for, under either of its names.

    Vectors from another model live in another space, and ranking against them would be noise
    that looks like a ranking, so an embedding answered by any other model is refused; and a
    call answered under the requested model's other name is that model, priced at its rate.
    """
    return answered == requested or answered in SERVED_AS.get(requested, frozenset())


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """One catalogued model rate, in force from `effective_from` until superseded."""

    key: ModelKey
    kind: ModelKind
    effective_from: datetime
    input_per_million: Decimal
    cached_input_per_million: Decimal | None
    """`None` means the provider bills cached input at the full input rate — the rate it
    actually charges, not a discount assumed absent."""

    output_per_million: Decimal | None
    """`None` for embedding, reranking and transcription, which bill no output tokens."""

    per_million_seconds: Decimal | None
    """USD per million seconds of audio, for a transcription model; `None` otherwise."""

    source: str
    evidence: str
    version: str

    def cost_usd(
        self, *, input_tokens: int, cached_input_tokens: int = 0, output_tokens: int = 0
    ) -> Decimal:
        """The exact dollar cost of one call's `usage` block.

        `input_tokens` is the uncached remainder: providers report cached input inside the
        prompt total, and `inference.client.usage_from` splits it out before it reaches
        here, so adding the two cannot bill a cached token twice.
        """
        if self.kind is ModelKind.TRANSCRIPTION:
            raise ValueError(f"{self.key.model} is billed per second of audio, not per token.")
        if min(input_tokens, cached_input_tokens, output_tokens) < 0:
            raise ValueError("Token counts are never negative.")
        if self.output_per_million is None and output_tokens:
            raise ValueError(f"{self.key.model} produces no output tokens to price.")
        cached_rate = (
            self.cached_input_per_million
            if self.cached_input_per_million is not None
            else self.input_per_million
        )
        output_rate = self.output_per_million or Decimal(0)
        return (
            Decimal(input_tokens) * self.input_per_million
            + Decimal(cached_input_tokens) * cached_rate
            + Decimal(output_tokens) * output_rate
        ) / _MILLION

    def cost_usd_for_audio(self, seconds: int) -> Decimal:
        """The exact dollar cost of `seconds` of transcribed audio.

        Whole seconds: a provider's reported duration is rounded up to the second before it
        reaches here (`knowledge.ingestion.transcribe`), which is in the company's favour and
        worth a third of a millionth of a dollar at most.
        """
        if self.per_million_seconds is None:
            raise ValueError(f"{self.key.model} is not billed per second of audio.")
        if seconds < 0:
            raise ValueError("A duration is never negative.")
        return Decimal(seconds) * self.per_million_seconds / _MILLION


@dataclass(frozen=True, slots=True)
class VendorPrice:
    """One catalogued vendor rate, per 1,000 of the vendor's own billing unit."""

    vendor: Vendor
    unit: VendorUnit
    effective_from: datetime
    usd_per_1000: Decimal
    source: str
    evidence: str
    version: str

    def cost_usd(self, units: int) -> Decimal:
        """The exact dollar cost of `units` billing units."""
        if units < 0:
            raise ValueError("Billing units are never negative.")
        return Decimal(units) * self.usd_per_1000 / _THOUSAND


CataloguedPrice = ModelPrice | VendorPrice


class PriceCatalog:
    """Every catalogued rate, with lookup by key and instant and by recorded version."""

    def __init__(self, models: Sequence[ModelPrice], vendors: Sequence[VendorPrice]) -> None:
        self._models = tuple(models)
        self._vendors = tuple(vendors)
        self._all: tuple[CataloguedPrice, ...] = (*self._models, *self._vendors)
        by_version: dict[str, CataloguedPrice] = {}
        for price in self._all:
            if price.version in by_version:
                raise CatalogError(f"Two catalog entries share the version {price.version}.")
            by_version[price.version] = price
        self._by_version = by_version

        seen_models: set[tuple[ModelKey, datetime]] = set()
        for model_price in self._models:
            identity = (model_price.key, model_price.effective_from)
            if identity in seen_models:
                raise CatalogError(
                    f"{model_price.key.model} has two entries effective at "
                    f"{model_price.effective_from.isoformat()}."
                )
            seen_models.add(identity)
        seen_vendors: set[tuple[Vendor, datetime]] = set()
        for vendor_price in self._vendors:
            vendor_identity = (vendor_price.vendor, vendor_price.effective_from)
            if vendor_identity in seen_vendors:
                raise CatalogError(
                    f"{vendor_price.vendor.value} has two entries effective at "
                    f"{vendor_price.effective_from.isoformat()}."
                )
            seen_vendors.add(vendor_identity)

    @property
    def entries(self) -> tuple[CataloguedPrice, ...]:
        """Every entry, in file order — models then vendors."""
        return self._all

    @property
    def versions(self) -> tuple[str, ...]:
        """Every entry's version — what `catalog.lock` pins."""
        return tuple(price.version for price in self._all)

    def model_price(self, key: ModelKey, at: datetime) -> ModelPrice:
        """The rate in force for `key` at `at`, or `UnpricedModelError`."""
        _require_aware(at)
        found: ModelPrice | None = None
        for candidate in self._models:
            if (
                candidate.key == key
                and candidate.effective_from <= at
                and (found is None or candidate.effective_from > found.effective_from)
            ):
                found = candidate
        if found is None:
            raise UnpricedModelError(key, at)
        return found

    def vendor_price(self, vendor: Vendor, at: datetime) -> VendorPrice:
        """The rate in force for `vendor` at `at`, or `UnpricedVendorError`."""
        _require_aware(at)
        found: VendorPrice | None = None
        for candidate in self._vendors:
            if (
                candidate.vendor is vendor
                and candidate.effective_from <= at
                and (found is None or candidate.effective_from > found.effective_from)
            ):
                found = candidate
        if found is None:
            raise UnpricedVendorError(vendor, at)
        return found

    def prices_vendor(self, vendor: Vendor, at: datetime) -> bool:
        try:
            self.vendor_price(vendor, at)
        except UnpricedVendorError:
            return False
        return True

    def by_version(self, version: str) -> CataloguedPrice:
        """The entry a ledger line recorded — how any historical charge is recomputed."""
        try:
            return self._by_version[version]
        except KeyError:
            raise UnpricedError(f"No catalog entry has the version {version!r}.") from None


def _require_aware(at: datetime) -> None:
    if at.tzinfo is None:
        raise ValueError("Prices are looked up at an aware instant, never a naive one.")


def _rate(entry: Mapping[str, Any], field: str, *, required: bool) -> Decimal | None:
    raw = entry.get(field)
    if raw is None:
        if required:
            raise CatalogError(f"Catalog entry is missing `{field}`: {dict(entry)!r}")
        return None
    if not isinstance(raw, str):
        # A TOML float would already have been rounded by the parser before this code
        # saw it — exactly the loss the string form exists to prevent.
        raise CatalogError(f"`{field}` must be a decimal string, not {type(raw).__name__}.")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise CatalogError(f"`{field}` is not a decimal: {raw!r}") from None
    if not value.is_finite() or value < 0:
        raise CatalogError(f"`{field}` must be a finite, non-negative rate: {raw!r}")
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and -exponent > MAX_RATE_PLACES:
        raise CatalogError(f"`{field}` carries more than {MAX_RATE_PLACES} decimal places: {raw!r}")
    return value


def _instant(entry: Mapping[str, Any]) -> datetime:
    raw = entry.get("effective_from")
    if not isinstance(raw, str):
        raise CatalogError(f"Catalog entry needs an `effective_from` string: {dict(entry)!r}")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise CatalogError(f"`effective_from` is not an ISO-8601 instant: {raw!r}") from None
    if parsed.tzinfo is None:
        raise CatalogError(f"`effective_from` must carry a UTC offset: {raw!r}")
    return parsed.astimezone(UTC)


def _text(entry: Mapping[str, Any], field: str) -> str:
    raw = entry.get(field)
    if not isinstance(raw, str) or not raw.strip():
        raise CatalogError(f"Catalog entry needs a non-empty `{field}`: {dict(entry)!r}")
    return raw


def _version(economic: Mapping[str, str]) -> str:
    """The content hash of an entry's economic fields.

    Only the fields that decide a price are hashed — the key, the instant and the rates —
    so correcting an entry's `source` wording does not orphan every ledger line priced
    against it, while any change to what it charges does.
    """
    canonical = json.dumps(dict(economic), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _model(entry: Mapping[str, Any]) -> ModelPrice:
    key = ModelKey(
        provider=_text(entry, "provider"),
        model=_text(entry, "model"),
        service_tier=_text(entry, "service_tier"),
    )
    try:
        kind = ModelKind(_text(entry, "kind"))
    except ValueError:
        raise CatalogError(f"Unknown model kind in {dict(entry)!r}") from None
    effective_from = _instant(entry)
    transcription = kind is ModelKind.TRANSCRIPTION
    input_rate = _rate(entry, "input_per_million", required=not transcription)
    cached_rate = _rate(entry, "cached_input_per_million", required=False)
    output_rate = _rate(entry, "output_per_million", required=kind is ModelKind.CHAT)
    seconds_rate = _rate(entry, "per_million_seconds", required=transcription)
    if kind in (ModelKind.EMBEDDING, ModelKind.RERANKING) and (
        output_rate is not None or cached_rate is not None
    ):
        raise CatalogError(f"An {kind.value} model is priced on input alone: {dict(entry)!r}")
    if transcription and not (input_rate is None and cached_rate is None and output_rate is None):
        raise CatalogError(f"A transcription model is priced per second alone: {dict(entry)!r}")
    if not transcription and seconds_rate is not None:
        raise CatalogError(f"Only a transcription model is priced per second: {dict(entry)!r}")
    economic = {
        "table": "model",
        "provider": key.provider,
        "model": key.model,
        "service_tier": key.service_tier,
        "kind": kind.value,
        "effective_from": effective_from.isoformat(),
        "input_per_million": "" if input_rate is None else str(input_rate),
        "cached_input_per_million": "" if cached_rate is None else str(cached_rate),
        "output_per_million": "" if output_rate is None else str(output_rate),
    }
    if seconds_rate is not None:
        # Added only where present, so an entry without the field hashes as it always has.
        economic["per_million_seconds"] = str(seconds_rate)
    return ModelPrice(
        key=key,
        kind=kind,
        effective_from=effective_from,
        input_per_million=input_rate if input_rate is not None else Decimal(0),
        cached_input_per_million=cached_rate,
        output_per_million=output_rate,
        per_million_seconds=seconds_rate,
        source=_text(entry, "source"),
        evidence=_text(entry, "evidence"),
        version=_version(economic),
    )


def _vendor(entry: Mapping[str, Any]) -> VendorPrice:
    try:
        vendor = Vendor(_text(entry, "vendor"))
    except ValueError:
        raise CatalogError(f"Unknown vendor in {dict(entry)!r}") from None
    effective_from = _instant(entry)
    rate = _rate(entry, "usd_per_1000", required=True)
    assert rate is not None
    economic = {
        "table": "vendor",
        "vendor": vendor.value,
        "unit": unit_for(vendor).value,
        "effective_from": effective_from.isoformat(),
        "usd_per_1000": str(rate),
    }
    return VendorPrice(
        vendor=vendor,
        unit=unit_for(vendor),
        effective_from=effective_from,
        usd_per_1000=rate,
        source=_text(entry, "source"),
        evidence=_text(entry, "evidence"),
        version=_version(economic),
    )


def parse(text: str) -> PriceCatalog:
    """Build a catalog from TOML text, refusing anything malformed."""
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as failure:
        raise CatalogError(f"The catalog is not valid TOML: {failure}") from None
    if document.get("schema") != SCHEMA:
        raise CatalogError(f"The catalog declares schema {document.get('schema')!r}, not {SCHEMA}.")
    unknown = set(document) - {"schema", "model", "vendor"}
    if unknown:
        raise CatalogError(f"Unknown top-level catalog tables: {sorted(unknown)}")
    models = [_model(entry) for entry in document.get("model", [])]
    vendors = [_vendor(entry) for entry in document.get("vendor", [])]
    return PriceCatalog(models, vendors)


def load(path: Path = CATALOG_PATH) -> PriceCatalog:
    return parse(path.read_text(encoding="utf-8"))


@cache
def default_catalog() -> PriceCatalog:
    """The catalog this package ships, parsed once per process."""
    return load()


def locked_versions(path: Path = LOCK_PATH) -> tuple[str, ...]:
    """The versions `catalog.lock` pins, in file order.

    A line's pin is the text before the first `#`: the file's header and any note beside a
    pin are commentary, not versions. Everything else must be exactly one 12-hex version —
    the shape `_version` produces — so a lock that has been hand-edited into nonsense fails
    here rather than silently pinning nothing and letting the catalog drift.
    """
    pins: list[str] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        pin = line.split("#", 1)[0].strip()
        if not pin:
            continue
        if not _VERSION.fullmatch(pin):
            raise CatalogError(f"{path.name}:{number}: {pin!r} is not a 12-hex entry version")
        pins.append(pin)
    return tuple(pins)


def lock_violations(catalog: PriceCatalog, locked: Sequence[str]) -> list[str]:
    """How `catalog` departs from append-only against the pinned `locked` versions.

    Every pinned version must still be present: editing an entry's economic content changes
    its version and deleting one removes it, and either would orphan the ledger lines priced
    against it. Position is not compared — TOML keeps array-of-tables order only within one
    table, so a model appended after the vendors is still an append.

    Presence alone is not append-only. A new entry for a key the catalog already prices must
    be effective strictly after the **latest** `effective_from` already pinned for that key —
    the last instant its pinned entries cover — rather than after the entry in force at the
    new entry's own date; one dated at or before that latest instant rewrites prices for an
    instant the catalog has already priced. `backdated_entries` states that half.
    """
    current = set(catalog.versions)
    gone = [
        f"pinned entry {version} is gone: an existing entry was edited or removed"
        for version in locked
        if version not in current
    ]
    return [*gone, *backdated_entries(catalog, locked)]


def backdated_entries(catalog: PriceCatalog, locked: Sequence[str]) -> list[str]:
    """New entries that would price an instant the catalog has already priced.

    An entry whose version is not pinned is new. New is not the same as harmless: appending a
    rate for a key the catalog already prices, dated at or before the last instant that key's
    pinned entries already cover, would make the catalog price a span it has already priced.
    The comparison is against the **latest** pinned `effective_from` for the key, not against
    the entry in force at the new entry's own date: a date can be later than the entry in
    force there — landing in the gap between two pinned entries — and still fall inside the
    span the later of them prices. A key the catalog has never priced may start at any date —
    no charge ever depended on it, and `readiness` already refuses to serve a model with no
    entry in force — so only an already-pinned key is compared.

    **The rule is about spans, not about the clock.** A new entry dated after the latest
    pinned one but before now is accepted, because the latest pinned entry has already priced
    the instants after it. Already-charged lines are not rewritten by that — each ledger line
    pins the version it was charged against — but the catalog's answer for those instants
    changes, so an append that is meant to describe the *future* should be dated in it.

    **And it compares the batch to the lock, not to itself.** Several new entries for one key
    in a single `--lock` run are each measured against the pinned maximum; appending them
    out of date order is a catch-up, and once pinned the latest is what the next append must
    follow. That is also why a pinned entry dated in the future makes every earlier date
    unappendable until then: it is already the last instant the key covers.

    The rule binds at append time, under `--lock`, the sanctioned writer. It is not a defence
    against someone editing `catalog.lock` by hand, and a missing lock pins for the first
    time and compares nothing — deleting it forges the audit record the rule reads, the same
    act by a different route.
    """
    pinned = set(locked)
    latest_model: dict[ModelKey, datetime] = {}
    latest_vendor: dict[Vendor, datetime] = {}
    for price in catalog.entries:
        if price.version not in pinned:
            continue
        if isinstance(price, ModelPrice):
            seen = latest_model.get(price.key)
            if seen is None or price.effective_from > seen:
                latest_model[price.key] = price.effective_from
        else:
            seen_vendor = latest_vendor.get(price.vendor)
            if seen_vendor is None or price.effective_from > seen_vendor:
                latest_vendor[price.vendor] = price.effective_from

    problems: list[str] = []
    for price in catalog.entries:
        if price.version in pinned:
            continue
        if isinstance(price, ModelPrice):
            label = f"{price.key.provider}/{price.key.model} ({price.key.service_tier})"
            in_force = latest_model.get(price.key)
        else:
            label = f"vendor {price.vendor.value}"
            in_force = latest_vendor.get(price.vendor)
        if in_force is not None and price.effective_from <= in_force:
            problems.append(
                f"new entry for {label} is effective {price.effective_from.isoformat()}, not "
                f"after the {in_force.isoformat()} already catalogued: an append may only "
                "price instants nothing has priced yet"
            )
    return problems


_LOCK_HEADER: Final = (
    "# The content version of every catalog entry (eulen/accounts/pricing/catalog.py). Written\n"
    "# only by `python -m eulen.accounts.pricing --lock`, which appends and never rewrites a\n"
    "# pinned line. A ledger line's `price_version` names one of these.\n"
)


def main(argv: Sequence[str] | None = None) -> int:
    """`--check` verifies the lock; `--lock` appends the versions of new entries."""
    parser = argparse.ArgumentParser(prog="python -m eulen.accounts.pricing")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--lock", action="store_true")
    arguments = parser.parse_args(argv)

    try:
        catalog = load(CATALOG_PATH)
        locked = locked_versions(LOCK_PATH) if LOCK_PATH.exists() else ()
    except CatalogError as failure:
        sys.stderr.write(f"{failure}\n")
        return 1
    problems = lock_violations(catalog, locked)
    if problems:
        for problem in problems:
            sys.stderr.write(f"catalog.lock: {problem}\n")
        return 1
    pinned_already = set(locked)
    unpinned = [version for version in catalog.versions if version not in pinned_already]
    if arguments.check:
        if unpinned:
            sys.stderr.write(
                f"catalog.lock: {len(unpinned)} entry(ies) are not pinned; run --lock\n"
            )
            return 1
        sys.stdout.write("catalog.lock: every entry is pinned and unchanged\n")
        return 0
    pinned = (*locked, *unpinned)
    LOCK_PATH.write_text(_LOCK_HEADER + "".join(f"{v}\n" for v in pinned), "utf-8")
    sys.stdout.write(f"catalog.lock: {len(pinned)} entries pinned, {len(unpinned)} new\n")
    return 0


__all__ = [
    "CATALOG_PATH",
    "LOCK_PATH",
    "SERVED_AS",
    "CatalogError",
    "CataloguedPrice",
    "ModelKey",
    "ModelKind",
    "ModelPrice",
    "PriceCatalog",
    "UnpricedError",
    "UnpricedModelError",
    "UnpricedVendorError",
    "VendorPrice",
    "backdated_entries",
    "default_catalog",
    "load",
    "lock_violations",
    "locked_versions",
    "main",
    "parse",
    "served_by",
]
