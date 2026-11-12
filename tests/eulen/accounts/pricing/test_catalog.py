"""The price catalog: append-only, effective-dated, exact, and locked (§18.3, §25.2).

Every figure a student is charged comes from `eulen/accounts/pricing/catalog.toml`. What is pinned
here is what makes that trustworthy: the shipped catalog parses and matches its lock; an
entry is looked up by the instant a call started, so a price change never reprices history;
arithmetic is exact at the ledger's precision; and anything malformed is refused at load.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from eulen.accounts.pricing import catalog as catalog_module
from eulen.accounts.pricing.catalog import (
    CatalogError,
    ModelKey,
    ModelKind,
    ModelPrice,
    UnpricedError,
    UnpricedModelError,
    UnpricedVendorError,
    default_catalog,
    lock_violations,
    locked_versions,
    parse,
)
from eulen.accounts.pricing.vendors import Vendor

CHAT = ModelKey(provider="deepseek", model="deepseek-flash", service_tier="standard")
NOW = datetime(2026, 11, 7, tzinfo=UTC)


def _model(
    *,
    effective_from: str = "2026-01-01T00:00:00Z",
    input_rate: str = "0.06",
    extra: str = "",
    model: str = "m",
) -> str:
    return f"""
[[model]]
provider = "deepseek"
model = "{model}"
service_tier = "standard"
kind = "chat"
effective_from = "{effective_from}"
input_per_million = "{input_rate}"
cached_input_per_million = "0.015"
output_per_million = "0.18"
source = "test"
evidence = "test"
{extra}"""


def _catalog(*entries: str) -> str:
    return "schema = 1\n" + "".join(entries)


# -------------------------------------------------------------- the shipped catalog ---


def test_the_shipped_catalog_parses_and_matches_its_lock() -> None:
    """`python -m eulen.accounts.pricing --check`, as a test: every pinned entry is still
    present unchanged, and every entry is pinned."""
    shipped = default_catalog()
    locked = locked_versions()

    assert lock_violations(shipped, locked) == []
    assert set(shipped.versions) == set(locked)
    assert catalog_module.main(["--check"]) == 0


def test_the_shipped_catalog_prices_every_model_the_product_runs() -> None:
    shipped = default_catalog()

    chat = shipped.model_price(CHAT, NOW)
    assert chat.kind is ModelKind.CHAT
    # DeepSeek's peak rates, every hour of the day (founder decision, 2026-11-07).
    assert (chat.input_per_million, chat.cached_input_per_million, chat.output_per_million) == (
        Decimal("0.30"),
        Decimal("0.006"),
        Decimal("1.20"),
    )
    embedding = shipped.model_price(
        ModelKey(provider="openrouter", model="qwen/qwen3-embedding-4b", service_tier="standard"),
        NOW,
    )
    assert embedding.kind is ModelKind.EMBEDDING
    assert embedding.output_per_million is None
    assert embedding.input_per_million == Decimal("0.02")
    visual = shipped.model_price(
        ModelKey(provider="openrouter", model="cohere/embed-5-fast", service_tier="standard"), NOW
    )
    assert visual.kind is ModelKind.EMBEDDING
    assert visual.input_per_million == Decimal("0.40"), "every page token at the image rate"
    whisper = shipped.model_price(
        ModelKey(
            provider="openrouter", model="openai/whisper-large-v3-turbo", service_tier="standard"
        ),
        NOW,
    )
    assert whisper.kind is ModelKind.TRANSCRIPTION
    assert whisper.cost_usd_for_audio(3_600) == Decimal("0.011988")


def test_no_entry_prices_the_retired_provider() -> None:
    """DeepInfra's entries were removed before launch, with no ledger line priced on them."""
    providers = {
        entry.key.provider for entry in default_catalog().entries if isinstance(entry, ModelPrice)
    }
    assert providers == {"deepseek", "openrouter"}


def test_a_recorded_version_resolves_to_the_entry_that_priced_it() -> None:
    """A ledger line's `price_version` recomputes its charge exactly, forever."""
    shipped = default_catalog()
    for version in shipped.versions:
        assert shipped.by_version(version).version == version
    with pytest.raises(UnpricedError):
        shipped.by_version("000000000000")


def test_hosted_reranking_is_priced_on_its_reported_input_only() -> None:
    price = default_catalog().model_price(
        ModelKey("openrouter", "cohere/rerank-5-fast", "standard"), NOW
    )
    assert price.kind is ModelKind.RERANKING
    assert price.cost_usd(input_tokens=217) == Decimal("0.00000434")
    with pytest.raises(ValueError, match="no output"):
        price.cost_usd(input_tokens=217, output_tokens=1)


# ------------------------------------------------------------------ the arithmetic ---


def test_a_usage_block_is_priced_exactly() -> None:
    """Uncached input, cached input and output each at their own rate, with no rounding
    between a published number and a charge."""
    price = default_catalog().model_price(CHAT, NOW)

    assert price.cost_usd(
        input_tokens=1_000_000, cached_input_tokens=1_000_000, output_tokens=1_000_000
    ) == Decimal("1.506")
    assert price.cost_usd(input_tokens=1) == Decimal("0.0000003")


def test_an_unset_cache_rate_bills_cached_input_at_the_full_rate() -> None:
    price = parse(
        _catalog(_model().replace('cached_input_per_million = "0.015"\n', ""))
    ).model_price(ModelKey("deepseek", "m", "standard"), NOW)

    assert price.cached_input_per_million is None
    assert price.cost_usd(input_tokens=0, cached_input_tokens=1_000_000) == Decimal("0.06")


def test_impossible_usage_is_refused_rather_than_priced() -> None:
    price = default_catalog().model_price(CHAT, NOW)
    with pytest.raises(ValueError, match="never negative"):
        price.cost_usd(input_tokens=-1)
    with pytest.raises(ValueError, match="per second"):
        price.cost_usd_for_audio(10)
    embedding = default_catalog().model_price(
        ModelKey(provider="openrouter", model="qwen/qwen3-embedding-4b", service_tier="standard"),
        NOW,
    )
    with pytest.raises(ValueError, match="no output"):
        embedding.cost_usd(input_tokens=1, output_tokens=1)


def test_a_vendor_is_priced_per_thousand_of_its_own_unit() -> None:
    brave = default_catalog().vendor_price(Vendor.BRAVE, NOW)

    assert brave.cost_usd(1) == Decimal("0.005")
    assert brave.cost_usd(1_000) == Decimal("5")
    with pytest.raises(ValueError):
        brave.cost_usd(-1)


# --------------------------------------------------------------- effective dating ---


def test_the_entry_in_force_is_the_latest_that_has_begun() -> None:
    """A call is priced by the rate in force when it started, so a price change never
    reprices history and a deploy never has to land at the exact instant."""
    catalog = parse(
        _catalog(
            _model(effective_from="2026-01-01T00:00:00Z", input_rate="0.06"),
            _model(effective_from="2026-11-01T00:00:00Z", input_rate="0.08"),
        )
    )
    key = ModelKey("deepseek", "m", "standard")

    assert catalog.model_price(key, datetime(2026, 10, 1, tzinfo=UTC)).input_per_million == Decimal(
        "0.06"
    )
    later = datetime(2026, 11, 2, tzinfo=UTC)
    assert catalog.model_price(key, later).input_per_million == Decimal("0.08")
    with pytest.raises(UnpricedModelError):
        catalog.model_price(key, datetime(2025, 12, 31, tzinfo=UTC))


def test_an_entry_is_in_force_from_its_own_effective_instant() -> None:
    """The boundary belongs to the new entry: `effective_from <= at`, so the instant a price
    change begins is priced at the new rate and the microsecond before it at the old one.

    Pinned on both sides because an exclusive comparison would move one instant's rate
    silently, and which way it moved would depend on nothing anyone could see."""
    catalog = parse(
        _catalog(
            _model(effective_from="2026-01-01T00:00:00Z", input_rate="0.06"),
            _model(effective_from="2026-11-01T00:00:00Z", input_rate="0.08"),
        )
    )
    key = ModelKey("deepseek", "m", "standard")
    boundary = datetime(2026, 11, 1, tzinfo=UTC)

    before = catalog.model_price(key, boundary - timedelta(microseconds=1))
    assert before.input_per_million == Decimal("0.06")
    assert catalog.model_price(key, boundary).input_per_million == Decimal("0.08")


def test_prices_are_never_looked_up_at_a_naive_instant() -> None:
    with pytest.raises(ValueError, match="aware"):
        default_catalog().model_price(CHAT, datetime(2026, 11, 7))


def test_an_unknown_key_or_vendor_is_unpriced() -> None:
    shipped = default_catalog()
    with pytest.raises(UnpricedModelError):
        shipped.model_price(ModelKey("deepseek", "a-later-model", "standard"), NOW)
    with pytest.raises(UnpricedVendorError):
        shipped.vendor_price(Vendor.EXA, NOW)
    assert shipped.prices_vendor(Vendor.BRAVE, NOW)


def test_a_different_service_tier_is_a_different_price() -> None:
    """Keyed by (provider, model, tier): the same model on a priority tier is not priced by
    the standard tier's rate."""
    shipped = default_catalog()
    priority = ModelKey(provider=CHAT.provider, model=CHAT.model, service_tier="priority")

    with pytest.raises(UnpricedModelError):
        shipped.model_price(priority, NOW)


# ------------------------------------------------------------- refused at load ---


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("schema = 2\n", "schema"),
        ("schema = 1\nextra = 1\n", "Unknown top-level"),
        (_catalog(_model(input_rate="0.00001")), "decimal places"),
        (_catalog(_model(input_rate="-1")), "non-negative"),
        (_catalog(_model(input_rate="abc")), "not a decimal"),
        (_catalog(_model(effective_from="2026-01-01T00:00:00")), "UTC offset"),
        (_catalog(_model(), _model()), "share the version|two entries"),
        (
            _catalog(_model().replace('input_per_million = "0.06"', "input_per_million = 0.06")),
            "decimal string",
        ),
        (_catalog(_model().replace('kind = "chat"', 'kind = "vision"')), "Unknown model kind"),
        ("schema = 1\n[[model]]\n", "non-empty|missing"),
        ("not toml [", "not valid TOML"),
    ],
)
def test_a_malformed_catalog_is_refused_at_load(text: str, match: str) -> None:
    with pytest.raises(CatalogError, match=match):
        parse(text)


def test_an_unknown_vendor_is_refused_at_load() -> None:
    entry = """
[[vendor]]
vendor = "a-vendor-nobody-named"
effective_from = "2026-01-01T00:00:00Z"
usd_per_1000 = "1"
source = "test"
evidence = "test"
"""
    with pytest.raises(CatalogError, match="Unknown vendor"):
        parse(_catalog(entry))


# ------------------------------------------------------------------- the lock ---


def test_editing_or_removing_an_entry_breaks_the_lock() -> None:
    original = parse(_catalog(_model()))
    edited = parse(_catalog(_model(input_rate="0.07")))

    assert lock_violations(original, original.versions) == []
    assert lock_violations(edited, original.versions)
    assert lock_violations(parse("schema = 1\n"), original.versions)


def test_appending_an_entry_keeps_the_lock_and_lock_pins_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry appended after the vendors is still an append: position is not compared."""
    catalog_path = tmp_path / "catalog.toml"
    lock_path = tmp_path / "catalog.lock"
    catalog_path.write_text(_catalog(_model()), encoding="utf-8")
    monkeypatch.setattr(catalog_module, "CATALOG_PATH", catalog_path)
    monkeypatch.setattr(catalog_module, "LOCK_PATH", lock_path)

    assert catalog_module.main(["--lock"]) == 0
    assert catalog_module.main(["--check"]) == 0
    catalog_path.write_text(
        _catalog(_model(), _model(effective_from="2026-12-01T00:00:00Z", input_rate="0.05")),
        encoding="utf-8",
    )
    assert catalog_module.main(["--check"]) == 1  # the new entry is not pinned yet
    assert catalog_module.main(["--lock"]) == 0
    assert catalog_module.main(["--check"]) == 0
    catalog_path.write_text(_catalog(_model(input_rate="0.09")), encoding="utf-8")
    assert catalog_module.main(["--check"]) == 1  # an edit, which the lock refuses


def test_a_comment_beside_a_pin_is_not_a_version(tmp_path: Path) -> None:
    """The header, an indented note and a note trailing a pin are commentary, not versions."""
    lock_path = tmp_path / "catalog.lock"
    lock_path.write_text(
        "# header\n  # an indented note\n0123456789ab  # pinned 2026-10-01\n\nba9876543210\n",
        encoding="utf-8",
    )

    assert locked_versions(lock_path) == ("0123456789ab", "ba9876543210")


def test_a_lock_line_that_is_not_an_entry_version_is_refused(tmp_path: Path) -> None:
    lock_path = tmp_path / "catalog.lock"
    lock_path.write_text("0123456789ab\nnot-a-version\n", encoding="utf-8")

    with pytest.raises(CatalogError, match="not a 12-hex"):
        locked_versions(lock_path)


def test_a_backdated_entry_is_refused_and_the_lock_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry dated before the one in force reprices instants already charged."""
    catalog_path = tmp_path / "catalog.toml"
    lock_path = tmp_path / "catalog.lock"
    catalog_path.write_text(_catalog(_model()), encoding="utf-8")
    monkeypatch.setattr(catalog_module, "CATALOG_PATH", catalog_path)
    monkeypatch.setattr(catalog_module, "LOCK_PATH", lock_path)
    assert catalog_module.main(["--lock"]) == 0
    pinned = lock_path.read_text(encoding="utf-8")

    catalog_path.write_text(
        _catalog(_model(), _model(effective_from="2025-12-01T00:00:00Z", input_rate="0.05")),
        encoding="utf-8",
    )

    assert catalog_module.main(["--check"]) == 1
    assert catalog_module.main(["--lock"]) == 1
    assert lock_path.read_text(encoding="utf-8") == pinned


def test_an_append_leaves_the_instants_it_does_not_cover_at_the_rate_that_priced_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule protects history in both directions, through the real writer: the appended
    entry is in force from its own date, and every instant before it still resolves to the
    entry that priced it.

    That second half is what makes refusing a backdated append a statement about history
    rather than about tidiness."""
    catalog_path = tmp_path / "catalog.toml"
    lock_path = tmp_path / "catalog.lock"
    catalog_path.write_text(_catalog(_model()), encoding="utf-8")
    monkeypatch.setattr(catalog_module, "CATALOG_PATH", catalog_path)
    monkeypatch.setattr(catalog_module, "LOCK_PATH", lock_path)
    assert catalog_module.main(["--lock"]) == 0

    catalog_path.write_text(
        _catalog(_model(), _model(effective_from="2026-12-01T00:00:00Z", input_rate="0.05")),
        encoding="utf-8",
    )
    assert catalog_module.main(["--lock"]) == 0

    appended = parse(catalog_path.read_text(encoding="utf-8"))
    key = ModelKey("deepseek", "m", "standard")
    change = datetime(2026, 12, 1, tzinfo=UTC)
    assert appended.model_price(key, NOW).input_per_million == Decimal("0.06")
    assert appended.model_price(
        key, change - timedelta(microseconds=1)
    ).input_per_million == Decimal("0.06")
    assert appended.model_price(key, change).input_per_million == Decimal("0.05")


def test_a_backdated_vendor_rate_is_refused() -> None:
    def entry(effective_from: str, usd_per_1000: str = "5") -> str:
        return f"""
[[vendor]]
vendor = "brave"
effective_from = "{effective_from}"
usd_per_1000 = "{usd_per_1000}"
source = "test"
evidence = "test"
"""

    original = parse(_catalog(entry("2026-01-01T00:00:00Z")))
    later = parse(_catalog(entry("2026-01-01T00:00:00Z"), entry("2026-06-01T00:00:00Z")))
    earlier = parse(_catalog(entry("2026-01-01T00:00:00Z"), entry("2025-06-01T00:00:00Z")))

    assert lock_violations(later, original.versions) == []
    assert lock_violations(earlier, original.versions)
    # "strictly later" has a second guard: equality never reaches the lock, because two
    # entries for one vendor at one instant are the same identity and are refused at load.
    with pytest.raises(CatalogError, match="two entries effective at"):
        parse(_catalog(entry("2026-01-01T00:00:00Z"), entry("2026-01-01T00:00:00Z", "6")))


def test_a_key_the_catalog_has_never_priced_may_start_at_any_date() -> None:
    """Readiness refuses to serve a model with no entry in force, so no charge can depend on
    the date a first entry picks."""
    original = parse(_catalog(_model()))
    added = parse(_catalog(_model(), _model(model="other", effective_from="2025-01-01T00:00:00Z")))

    assert lock_violations(added, original.versions) == []


def test_the_catalog_is_parsed_once_per_process() -> None:
    assert default_catalog() is default_catalog()


def test_an_entry_that_has_not_begun_prices_nothing_yet() -> None:
    catalog = parse(_catalog(_model(effective_from="2026-12-01T00:00:00Z")))
    key = ModelKey("deepseek", "m", "standard")
    with pytest.raises(UnpricedModelError):
        catalog.model_price(key, NOW)
    assert catalog.model_price(key, NOW + timedelta(days=61)).key == key
