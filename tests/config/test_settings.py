"""Settings behaviour: profile selection, required-in-production, and blank-vs-unset.

These cover three of Phase 1's verification items directly -- the service boots locally
with nothing configured, production refuses to boot with a required variable missing,
and a blank value is never treated as an unset one -- so each is asserted by test rather
than by inspection.
"""

from __future__ import annotations

import base64
import re
from ipaddress import ip_network
from pathlib import Path

import pytest
from pydantic import ValidationError

from config import (
    ENVIRONMENT_VARIABLE,
    HOSTED_MARKER,
    PROCESSOR_SECRETS,
    REQUIRED_IN_PRODUCTION,
    BlankConfigurationValueError,
    Environment,
    LocalSettings,
    LogLevel,
    NonProductionHostedEnvironmentError,
    ProductionSettings,
    UnknownEnvironmentError,
    UnsetHostedEnvironmentError,
    get_settings,
    load_settings,
    resolve_environment,
)
from config.base import AppSettings
from config.test import TestSettings as AutomatedTestProfile
from tests.conftest import REPOSITORY_ROOT


def _set_all_required(
    monkeypatch: pytest.MonkeyPatch, *, omit: str | None = None, processor: str = "stripe"
) -> None:
    """Everything production needs to start: the narrowed fields, and the secrets of the
    payment processor in use."""
    for name in (*REQUIRED_IN_PRODUCTION, *PROCESSOR_SECRETS[processor]):
        if name != omit:
            monkeypatch.setenv(name.upper(), f"value-for-{name}")


# --------------------------------------------------------------- profile selection ---


def test_absent_profile_selector_falls_back_to_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HOSTED_MARKER, raising=False)
    assert resolve_environment() is Environment.LOCAL


def test_a_hosted_process_with_no_profile_selector_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployed service whose `EULEN_ENV` was never set does not run the local profile behind a
    public address: it stops, and says which variable to set (§32.66)."""
    monkeypatch.setenv(HOSTED_MARKER, "7a4c1f0e-environment")

    with pytest.raises(UnsetHostedEnvironmentError, match=f"Set {ENVIRONMENT_VARIABLE}=production"):
        resolve_environment()
    with pytest.raises(UnsetHostedEnvironmentError):
        load_settings()


def test_a_hosted_process_runs_production(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one profile a deployed process may name."""
    monkeypatch.setenv(HOSTED_MARKER, "7a4c1f0e-environment")
    monkeypatch.setenv(ENVIRONMENT_VARIABLE, Environment.PRODUCTION.value)

    assert resolve_environment() is Environment.PRODUCTION


@pytest.mark.parametrize("profile", [Environment.LOCAL, Environment.TEST])
def test_a_hosted_process_refuses_any_other_profile(
    monkeypatch: pytest.MonkeyPatch, profile: Environment
) -> None:
    """A named `local` or `test` is refused where the marker says the process is deployed: it
    would serve the API's internal documentation and require none of the production variables."""
    monkeypatch.setenv(HOSTED_MARKER, "7a4c1f0e-environment")
    monkeypatch.setenv(ENVIRONMENT_VARIABLE, profile.value)

    with pytest.raises(NonProductionHostedEnvironmentError) as excinfo:
        resolve_environment()
    message = str(excinfo.value)
    assert profile.value in message
    assert HOSTED_MARKER in message
    assert f"Set {ENVIRONMENT_VARIABLE}=production" in message


def test_a_hosted_process_with_a_blank_profile_is_still_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blank is checked before the hosted rule, so it names itself, as outside a hosted process."""
    monkeypatch.setenv(HOSTED_MARKER, "7a4c1f0e-environment")
    monkeypatch.setenv(ENVIRONMENT_VARIABLE, "   ")

    with pytest.raises(BlankConfigurationValueError):
        resolve_environment()


def test_a_blank_hosted_marker_is_no_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Presence is a value the platform wrote; an empty one names no environment."""
    monkeypatch.setenv(HOSTED_MARKER, "  ")

    assert resolve_environment() is Environment.LOCAL


@pytest.mark.parametrize("profile", list(Environment))
def test_profile_selector_resolves_each_profile(
    monkeypatch: pytest.MonkeyPatch, profile: Environment
) -> None:
    monkeypatch.setenv(ENVIRONMENT_VARIABLE, profile.value)
    assert resolve_environment() is profile


def test_profile_selector_tolerates_surrounding_whitespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENVIRONMENT_VARIABLE, "  production  ")
    assert resolve_environment() is Environment.PRODUCTION


def test_blank_profile_selector_is_an_error_not_a_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENVIRONMENT_VARIABLE, "   ")
    with pytest.raises(BlankConfigurationValueError) as excinfo:
        resolve_environment()
    assert excinfo.value.variable == ENVIRONMENT_VARIABLE


def test_unknown_profile_is_an_error_not_a_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENVIRONMENT_VARIABLE, "staging")
    with pytest.raises(UnknownEnvironmentError) as excinfo:
        resolve_environment()
    assert excinfo.value.value == "staging"
    assert "local, test, production" in str(excinfo.value)


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        (Environment.LOCAL, LocalSettings),
        (Environment.TEST, AutomatedTestProfile),
    ],
)
def test_load_settings_builds_the_selected_profile(
    profile: Environment, expected: type[AppSettings]
) -> None:
    assert isinstance(load_settings(profile), expected)


def test_profile_is_fixed_by_the_class_not_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ENVIRONMENT` is not a field, so nothing can make a profile misreport itself."""
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert load_settings(Environment.LOCAL).environment is Environment.LOCAL
    assert "environment" not in AppSettings.model_fields


# ------------------------------------------------------- local boots with nothing ---


def test_local_boots_with_no_external_services_configured() -> None:
    """Phase 1 verification: a fresh checkout runs with no environment at all."""
    settings = load_settings(Environment.LOCAL)

    assert settings.environment is Environment.LOCAL
    assert settings.log_level is LogLevel.DEBUG
    assert settings.database_url is None
    assert settings.redis_url is None
    assert settings.inference_api_key is None
    assert settings.object_storage_endpoint is None


def test_test_profile_boots_with_no_external_services_configured() -> None:
    settings = load_settings(Environment.TEST)

    assert settings.environment is Environment.TEST
    assert settings.log_level is LogLevel.WARNING
    assert settings.database_url is None


def test_decided_defaults_are_the_decided_values() -> None:
    """§4.3 fixes the presigned-read expiry at 300 seconds."""
    assert load_settings(Environment.LOCAL).object_storage_presigned_ttl_seconds == 300


def test_settings_are_frozen() -> None:
    settings = load_settings(Environment.LOCAL)
    with pytest.raises(ValidationError):
        settings.log_level = LogLevel.ERROR


def test_a_budget_is_near_once_a_quarter_of_its_window_is_left() -> None:
    """`EULEN_UX_BLUEPRINT.md` §10.3: "more than roughly three-quarters spent"."""
    assert load_settings(Environment.LOCAL).usage_near_fraction_remaining == 0.25


@pytest.mark.parametrize("value", ["0", "1", "-0.1", "1.5"])
def test_the_near_threshold_is_strictly_inside_a_window(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """At 0 no budget could ever be near, and at 1 a full one would be: either would make
    `near` say nothing, so neither boots."""
    monkeypatch.setenv("USAGE_NEAR_FRACTION_REMAINING", value)

    with pytest.raises(ValidationError, match="usage_near_fraction_remaining"):
        load_settings(Environment.LOCAL)


def test_the_near_threshold_can_be_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USAGE_NEAR_FRACTION_REMAINING", "0.3")

    assert load_settings(Environment.LOCAL).usage_near_fraction_remaining == 0.3


# --------------------------------------------------- production refuses to boot ---


def test_production_refuses_to_boot_with_no_required_variables() -> None:
    """Phase 1 verification, and it names every missing variable in one error."""
    with pytest.raises(ValidationError) as excinfo:
        load_settings(Environment.PRODUCTION)

    missing = {error["loc"][0] for error in excinfo.value.errors()}
    assert missing == set(REQUIRED_IN_PRODUCTION)


@pytest.mark.parametrize(
    "vendor_variable",
    ["ZOTERO_CLIENT_ID", "ZOTERO_CLIENT_SECRET", "MENDELEY_CLIENT_ID", "MENDELEY_CLIENT_SECRET"],
)
def test_production_will_not_offer_a_vendor_it_cannot_encrypt_tokens_for(
    monkeypatch: pytest.MonkeyPatch, vendor_variable: str
) -> None:
    """A student's Zotero or Mendeley grant is never stored in the clear: a deployment that
    configures a vendor application without the key refuses to boot, rather than accept the
    grant at the first connection and have nowhere safe to put it."""
    _set_all_required(monkeypatch)
    monkeypatch.setenv(vendor_variable, "configured")

    with pytest.raises(ValidationError, match="OAUTH_TOKEN_ENCRYPTION_KEYS"):
        load_settings(Environment.PRODUCTION)


def test_production_boots_with_a_vendor_and_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_all_required(monkeypatch)
    monkeypatch.setenv("ZOTERO_CLIENT_ID", "configured")
    monkeypatch.setenv("OAUTH_TOKEN_ENCRYPTION_KEYS", "k1:" + "A" * 43)

    settings = load_settings(Environment.PRODUCTION)

    assert settings.oauth_token_encryption_keys is not None
    assert "A" * 10 not in repr(settings)  # a SecretStr: the object never prints the key


def test_production_needs_no_key_where_no_vendor_is_offered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_all_required(monkeypatch)

    assert load_settings(Environment.PRODUCTION).oauth_token_encryption_keys is None


@pytest.mark.parametrize("omitted", REQUIRED_IN_PRODUCTION)
def test_production_refuses_to_boot_with_any_one_required_variable_missing(
    monkeypatch: pytest.MonkeyPatch, omitted: str
) -> None:
    _set_all_required(monkeypatch, omit=omitted)

    with pytest.raises(ValidationError) as excinfo:
        load_settings(Environment.PRODUCTION)

    assert [error["loc"][0] for error in excinfo.value.errors()] == [omitted]


def test_production_boots_once_every_required_variable_is_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_all_required(monkeypatch)

    settings = load_settings(Environment.PRODUCTION)

    assert settings.environment is Environment.PRODUCTION
    assert settings.database_url == "value-for-database_url"
    assert settings.firecrawl_api_key is None, "an optional source stays optional"


@pytest.mark.parametrize(
    ("variable", "named"),
    [
        ("RETRIEVAL_RERANKER_MODEL", "VISUAL_EMBEDDING_MODEL"),
        ("VISUAL_EMBEDDING_MODEL", "RETRIEVAL_RERANKER_MODEL"),
    ],
)
def test_a_gateway_in_production_must_name_both_retrieval_stages(
    monkeypatch: pytest.MonkeyPatch, variable: str, named: str
) -> None:
    _set_all_required(monkeypatch)
    monkeypatch.setenv("MODEL_GATEWAY_BASE_URL", "https://gateway.example/api/v1")
    monkeypatch.setenv("MODEL_GATEWAY_API_KEY", "gateway-key")
    monkeypatch.setenv(named, "a/model")

    with pytest.raises(ValidationError, match=variable):
        load_settings(Environment.PRODUCTION)


def test_production_refuses_a_stand_in_stripe_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """`STRIPE_API_BASE` points the Stripe client at a test stand-in. A production process
    carrying one would send its secret key and every payment there, so it does not start."""
    _set_all_required(monkeypatch)
    monkeypatch.setenv("STRIPE_API_BASE", "http://stripe-stand-in:12111")

    with pytest.raises(ValidationError, match="STRIPE_API_BASE"):
        load_settings(Environment.PRODUCTION)


@pytest.mark.parametrize("profile", [Environment.LOCAL, Environment.TEST])
def test_a_stand_in_stripe_address_is_accepted_outside_production(
    monkeypatch: pytest.MonkeyPatch, profile: Environment
) -> None:
    monkeypatch.setenv("STRIPE_API_BASE", "http://stripe-stand-in:12111")

    assert load_settings(profile).stripe_api_base == "http://stripe-stand-in:12111"


def test_required_list_and_narrowed_fields_cannot_drift_apart() -> None:
    narrowed = {
        name for name, field in ProductionSettings.model_fields.items() if field.is_required()
    }
    assert narrowed == set(REQUIRED_IN_PRODUCTION)


def test_required_set_is_exactly_what_production_refuses_to_boot_without() -> None:
    """§30.3's list, plus the two the acceptance gate added to it.

    §30.3 was written while §10.3.4's OCR engine was `[OPEN]` and every candidate was a
    local library, so it could not name an OCR credential. The gate selected a hosted
    service as the exclusive production path, and an absent endpoint or key fails §30.3's
    own test rather than degrading honestly: `application/pdf` stays published because the
    born-digital branch still serves it, so a *scanned* PDF is accepted, stored, queued and
    only then refused — the rejection state §7.6 says should not exist.

    Enumerated rather than derived, so adding a ninth is a deliberate edit in two files and
    not a side effect of adding a field.
    """
    assert set(REQUIRED_IN_PRODUCTION) == {
        "database_url",
        "redis_url",
        "inference_api_key",
        "track_a_shared_secret",
        "ingestion_ocr_endpoint",
        "ingestion_ocr_api_key",
    }


@pytest.mark.parametrize(
    ("processor", "omitted"),
    [(processor, name) for processor, names in PROCESSOR_SECRETS.items() for name in names],
)
def test_production_refuses_to_boot_without_a_secret_of_the_processor_in_use(
    monkeypatch: pytest.MonkeyPatch, processor: str, omitted: str
) -> None:
    """§30.3's payment secrets are the ones of the processor `BILLING_PROVIDER` names (§19.1).
    Without its API key a deployment takes no payment while appearing to; without its webhook
    secret no payment reaches the plan it paid for; and without the secret Dodo Payments'
    checkouts are signed with, none is opened. Each is named in the refusal."""
    monkeypatch.setenv("BILLING_PROVIDER", processor)
    _set_all_required(monkeypatch, omit=omitted, processor=processor)

    with pytest.raises(ValidationError, match=omitted.upper()):
        load_settings(Environment.PRODUCTION)


@pytest.mark.parametrize(("processor", "other"), [("stripe", "dodo"), ("dodo", "stripe")])
def test_production_asks_nothing_of_the_processor_it_does_not_use(
    monkeypatch: pytest.MonkeyPatch, processor: str, other: str
) -> None:
    """A deployment on Dodo Payments is not made to invent a Stripe key, nor the reverse: the
    other processor's variables are used for nothing, so none of them is required."""
    monkeypatch.setenv("BILLING_PROVIDER", processor)
    _set_all_required(monkeypatch, processor=processor)

    settings = load_settings(Environment.PRODUCTION)

    assert settings.billing_provider == processor
    assert all(getattr(settings, name) is None for name in PROCESSOR_SECRETS[other])


@pytest.mark.parametrize(
    "secrets",
    [
        "",
        "short",
        "a-secret-of-thirty-two-characters|",
        "|a-secret-of-thirty-two-characters",
        "a-secret-of-thirty-two-characters||another-secret-of-that-length-too",
        "a-secret-of-thirty-two-characters|" + " " * 40,
        "a-secret-of-thirty-two-characters | another-secret-of-that-length-too",
    ],
)
def test_a_dodo_signing_secret_too_short_to_be_one_is_refused(
    monkeypatch: pytest.MonkeyPatch, secrets: str
) -> None:
    """Every entry verifies a signature (§32.165), so an empty one — a `|` left at either end
    by a rotation — is a key everybody holds, and anyone could sign any account onto a payment
    of their own. Refused at startup, in every profile, without repeating the value."""
    monkeypatch.setenv("DODO_PAYMENTS_METADATA_SECRETS", secrets)

    with pytest.raises((ValidationError, BlankConfigurationValueError)) as refusal:
        load_settings(Environment.LOCAL)

    assert "thirty-two" not in str(refusal.value)


def test_a_dodo_signing_secret_is_one_or_two_long_random_strings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    both = "a-secret-of-thirty-two-characters|another-secret-of-that-length-too"
    monkeypatch.setenv("DODO_PAYMENTS_METADATA_SECRETS", both)

    assert load_settings(Environment.LOCAL).dodo_payments_metadata_secrets == both


def test_the_processor_is_stripe_unless_named_and_only_one_of_the_two(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unset, a deployment stays on the processor it was already on. A name that is neither
    is refused rather than read as one of them."""
    assert load_settings(Environment.LOCAL).billing_provider == "stripe"

    monkeypatch.setenv("BILLING_PROVIDER", "paddle")
    with pytest.raises(ValidationError):
        load_settings(Environment.LOCAL)


def test_an_unconfigured_ocr_service_would_accept_a_scanned_pdf_and_then_refuse_it() -> None:
    """Why the two above are on the list, held as behaviour rather than as prose.

    Images leave the accepted-type registry when the service is unconfigured (§32.44), which
    is honest. PDFs do not — the born-digital branch serves them with no OCR engine at all —
    so the type stays published and the refusal arrives after the upload. In production that
    combination is now unreachable because the settings refuse to construct; this asserts the
    hazard the requirement removes, on the local profile where it is still reachable.
    """
    import httpx2

    from eulen.knowledge.ingestion.runtime import build_ingestion_runtime

    runtime = build_ingestion_runtime(load_settings(Environment.LOCAL), httpx2.AsyncClient())

    offered = {entry.mime for entry in runtime.accepted_types()}

    assert "image/png" not in offered, "images withdraw honestly"
    assert "application/pdf" in offered, "and PDFs do not, which is the hazard"


# ------------------------------------------------- trusted proxies (§21.7) ---


def test_the_default_trusts_only_the_private_space() -> None:
    """The default has to be usable with no configuration at all *and* safe.

    A platform edge reaches this service on a private address, so trusting the private
    space is what lets the forwarding header be read behind it. No public range is here:
    trusting one would let whoever owns it name the client of every request that arrives
    through it. See `test_trusting_every_address_is_refused` for the extreme.
    """
    trusted = load_settings(Environment.LOCAL).trusted_proxy_networks

    assert ip_network("10.0.0.0/8") in trusted
    assert ip_network("127.0.0.0/8") in trusted
    assert not any(network.is_global for network in trusted)


def test_the_server_believes_the_same_proxies_as_the_application() -> None:
    """`uvicorn` learns that a request came over HTTPS only from a proxy it is told to believe,
    and the application reads the client's address only behind one: one list, or the two halves
    of a request disagree about who sent it."""
    [believed] = re.findall(
        r"uvicorn eulen\.main:create_app .*--forwarded-allow-ips ([\w.:/,]+)",
        (REPOSITORY_ROOT / "Procfile").read_text(encoding="utf-8"),
    )

    assert {ip_network(network) for network in believed.split(",")} == set(
        load_settings(Environment.LOCAL).trusted_proxy_networks
    )


def test_an_operator_names_their_own_proxy_as_a_json_array(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A proxy outside the private default is declared, not guessed at."""
    monkeypatch.setenv("TRUSTED_PROXY_NETWORKS", '["203.0.113.0/24", "2001:db8::/32"]')

    settings = load_settings(Environment.LOCAL)

    assert tuple(settings.trusted_proxy_networks) == (
        ip_network("203.0.113.0/24"),
        ip_network("2001:db8::/32"),
    )


def test_an_empty_list_is_a_deployment_reached_directly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Supported on purpose: it ignores the forwarding header outright rather than
    believing it, which is the honest configuration for a service with nothing in front."""
    monkeypatch.setenv("TRUSTED_PROXY_NETWORKS", "[]")

    assert load_settings(Environment.LOCAL).trusted_proxy_networks == ()


@pytest.mark.parametrize("everywhere", ["0.0.0.0/0", "::/0"])
def test_trusting_every_address_is_refused(
    monkeypatch: pytest.MonkeyPatch, everywhere: str
) -> None:
    """The one value that would silently undo the whole mechanism.

    With every peer treated as a proxy, the client address becomes whatever the request
    says it is — the spoof `X-Forwarded-For` reading exists to prevent. Refusing the
    setting says so at boot rather than leaving it to be discovered from an abuse report.
    """
    monkeypatch.setenv("TRUSTED_PROXY_NETWORKS", f'["{everywhere}"]')

    with pytest.raises(ValidationError, match="trusts every address"):
        load_settings(Environment.LOCAL)


# ------------------------------------------------- account emails (§32.115) ---

HOOK_SECRET = "v1,whsec_" + base64.b64encode(b"k" * 32).decode()
"""A well-formed secret: 32 bytes, 44 base64 characters, as `OPERATIONS.md` §6 generates one."""


@pytest.mark.parametrize(
    "secrets",
    [HOOK_SECRET, f"{HOOK_SECRET}|v1,whsec_{base64.b64encode(b'n' * 32).decode()}"],
)
def test_a_hook_secret_is_accepted_alone_or_beside_its_replacement(
    monkeypatch: pytest.MonkeyPatch, secrets: str
) -> None:
    monkeypatch.setenv("ACCOUNT_EMAIL_HOOK_SECRETS", secrets)

    assert load_settings(Environment.LOCAL).account_email_hook_secrets == secrets


@pytest.mark.parametrize(
    "secret",
    [
        # No version prefix: the identity provider refuses it at boot.
        "whsec_" + base64.b64encode(b"k" * 32).decode(),
        # The asymmetric form the provider also knows; this backend verifies symmetric only.
        "v1a,whpk_" + "A" * 44 + ":whsk_" + "B" * 44,
        # Too short to be the provider's 32-88 characters.
        "v1,whsec_" + base64.b64encode(b"k" * 8).decode(),
        # The right alphabet and length, and not base64.
        "v1,whsec_" + "A" * 33,
        # An empty entry beside a real one.
        f"{HOOK_SECRET}|",
        f"{HOOK_SECRET} ",
    ],
)
def test_a_hook_secret_nobody_could_sign_with_stops_the_boot_without_repeating_it(
    monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    monkeypatch.setenv("ACCOUNT_EMAIL_HOOK_SECRETS", secret)

    with pytest.raises(ValidationError, match="ACCOUNT_EMAIL_HOOK_SECRETS") as refused:
        load_settings(Environment.LOCAL)

    assert secret.strip() not in str(refused.value)


@pytest.mark.parametrize(
    "origin", ["https://eulen.app", "https://app.eulen.app:8443", "http://localhost:3000"]
)
def test_a_client_origin_is_scheme_host_and_port(
    monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    monkeypatch.setenv("CLIENT_ORIGIN", origin)

    assert load_settings(Environment.LOCAL).client_origin == origin


@pytest.mark.parametrize(
    "origin",
    [
        "https://eulen.app/",
        "https://eulen.app/verify",
        "https://eulen.app?next=x",
        "https://eulen.app#top",
        "https://user:pass@eulen.app",
        "ftp://eulen.app",
        "javascript:alert(1)",
        "eulen.app",
        "https://",
        "https://eulen.app:99999",
    ],
)
def test_anything_but_an_origin_is_refused_as_the_client_origin(
    monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    """A path, a query or credentials would send a student's one-time value somewhere other
    than the client's `/verify`."""
    monkeypatch.setenv("CLIENT_ORIGIN", origin)

    with pytest.raises(ValidationError, match="CLIENT_ORIGIN"):
        load_settings(Environment.LOCAL)


def test_an_origin_pattern_that_does_not_compile_stops_the_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CORS_ALLOWED_ORIGIN_REGEX", r"^https://web-[1-9.up\.railway\.app$")

    with pytest.raises(ValidationError, match="CORS_ALLOWED_ORIGIN_REGEX is not a valid"):
        load_settings(Environment.LOCAL)


@pytest.mark.parametrize(
    "pattern",
    [
        ".*",
        "https?://.*",
        r"https://[^/]+",
        r"https://.*example\.(com|net)",
        r"https://[a-z.]+\.(com|net)",
        r"null|https://eulen\.ai",
    ],
)
def test_an_origin_pattern_that_admits_an_unrelated_origin_stops_the_boot(
    monkeypatch: pytest.MonkeyPatch, pattern: str
) -> None:
    """The permissive shapes a mistaken pattern takes, refused outright."""
    monkeypatch.setenv("CORS_ALLOWED_ORIGIN_REGEX", pattern)

    with pytest.raises(ValidationError, match="CORS_ALLOWED_ORIGIN_REGEX admits"):
        load_settings(Environment.LOCAL)


def test_a_blank_origin_pattern_is_refused_rather_than_read_as_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production leaves the variable unset; an empty value there is a mistake, not a choice."""
    _set_all_required(monkeypatch)
    monkeypatch.setenv("CORS_ALLOWED_ORIGIN_REGEX", "")

    with pytest.raises(BlankConfigurationValueError, match="CORS_ALLOWED_ORIGIN_REGEX"):
        load_settings(Environment.PRODUCTION)


def test_production_without_the_variable_has_no_origin_pattern(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_all_required(monkeypatch)

    assert load_settings(Environment.PRODUCTION).cors_allowed_origin_regex is None


def test_production_sends_account_email_links_and_requests_over_tls_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_all_required(monkeypatch)
    monkeypatch.setenv("CLIENT_ORIGIN", "http://eulen.app")
    with pytest.raises(ValidationError, match="CLIENT_ORIGIN must use https"):
        load_settings(Environment.PRODUCTION)

    monkeypatch.setenv("CLIENT_ORIGIN", "https://eulen.app")
    monkeypatch.setenv("EMAIL_API_URL", "http://127.0.0.1:8025/emails")
    with pytest.raises(ValidationError, match="EMAIL_API_URL must use https"):
        load_settings(Environment.PRODUCTION)

    monkeypatch.delenv("EMAIL_API_URL")
    settings = load_settings(Environment.PRODUCTION)
    assert settings.email_api_url == "https://api.resend.com/emails"


UNSUBSCRIBE_KEY = "A" * 43 + "="
"""Standard base64 of 32 bytes: the least an unsubscribe key may be."""


def test_production_that_sends_email_refuses_to_boot_without_unsubscribe_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§32.117: a process that can send notification email can sign their one-click unsubscribe
    link, and the API that honours it knows its own origin — or it does not start."""
    _set_all_required(monkeypatch)
    monkeypatch.setenv("EMAIL_API_KEY", "re_live")
    monkeypatch.setenv("EMAIL_FROM_ADDRESS", "Eulen <no-reply@eulen.app>")
    with pytest.raises(ValidationError, match="NOTIFICATION_UNSUBSCRIBE_SECRETS, API_ORIGIN"):
        load_settings(Environment.PRODUCTION)

    monkeypatch.setenv("NOTIFICATION_UNSUBSCRIBE_SECRETS", UNSUBSCRIBE_KEY)
    with pytest.raises(ValidationError, match="API_ORIGIN is required beside EMAIL_API_KEY"):
        load_settings(Environment.PRODUCTION)

    monkeypatch.setenv("API_ORIGIN", "http://api.eulen.app")
    with pytest.raises(ValidationError, match="API_ORIGIN must use https"):
        load_settings(Environment.PRODUCTION)

    monkeypatch.setenv("API_ORIGIN", "https://api.eulen.app")
    settings = load_settings(Environment.PRODUCTION)
    assert settings.api_origin == "https://api.eulen.app"


def test_production_without_email_needs_no_unsubscribe_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_all_required(monkeypatch)

    settings = load_settings(Environment.PRODUCTION)

    assert settings.notification_unsubscribe_secrets is None and settings.api_origin is None


@pytest.mark.parametrize(
    "configured",
    [
        "A" * 40,  # base64 of 30 bytes: too short to be the key
        "not base64!",
        f"{UNSUBSCRIBE_KEY}|short",
        f"{UNSUBSCRIBE_KEY}|",
    ],
)
def test_an_unsubscribe_key_that_is_not_one_stops_the_boot_without_repeating_it(
    monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    monkeypatch.setenv("NOTIFICATION_UNSUBSCRIBE_SECRETS", configured)

    with pytest.raises(ValidationError, match="NOTIFICATION_UNSUBSCRIBE_SECRETS must be") as error:
        load_settings(Environment.LOCAL)

    assert configured not in str(error.value).split("[type=")[0].split("must be")[1]


def test_two_unsubscribe_keys_are_accepted_while_one_replaces_the_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOTIFICATION_UNSUBSCRIBE_SECRETS", f"{UNSUBSCRIBE_KEY}|{'B' * 43}=")

    assert load_settings(Environment.LOCAL).notification_unsubscribe_secrets is not None


@pytest.mark.parametrize(
    "origin",
    [
        "https://api.eulen.app/",
        "https://api.eulen.app/v1",
        "api.eulen.app",
        "https://api.eulen.app\r\nX-Injected: 1",
        "https://api.eulen.app\n",
        " https://api.eulen.app",
        "https://api.eulen.app ",
        "https://api.eulen.app\t",
    ],
)
def test_an_api_origin_that_is_not_an_origin_stops_the_boot(
    monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    monkeypatch.setenv("API_ORIGIN", origin)

    with pytest.raises(ValidationError, match="API_ORIGIN must be an origin"):
        load_settings(Environment.LOCAL)


# ---------------------------------------------------------- blank is not unset ---


@pytest.mark.parametrize("blank", ["", " ", "\t", "  \n  "])
@pytest.mark.parametrize("profile", list(Environment))
def test_blank_value_is_an_error_in_every_profile(
    monkeypatch: pytest.MonkeyPatch, profile: Environment, blank: str
) -> None:
    _set_all_required(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", blank)

    with pytest.raises(BlankConfigurationValueError) as excinfo:
        load_settings(profile)

    assert excinfo.value.variable == "DATABASE_URL"


def test_blank_does_not_fall_back_to_a_documented_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sharp case: a field that *has* a default still rejects a blank value.

    Falling back here is the §32.66 failure -- the operator set the variable, so the
    backend running on the default is the backend running without a control it believes
    it has.
    """
    monkeypatch.setenv("LOG_LEVEL", "  ")

    with pytest.raises(BlankConfigurationValueError) as excinfo:
        load_settings(Environment.LOCAL)

    assert excinfo.value.variable == "LOG_LEVEL"


def test_unset_does_fall_back_to_the_documented_default() -> None:
    """The other half of the distinction, so the rule is asserted in both directions."""
    assert load_settings(Environment.LOCAL).log_level is LogLevel.DEBUG


def test_a_real_value_is_accepted_where_a_blank_one_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    assert load_settings(Environment.LOCAL).log_level is LogLevel.ERROR


def test_blank_error_names_the_variable_and_never_a_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INFERENCE_API_KEY", "")

    with pytest.raises(BlankConfigurationValueError) as excinfo:
        load_settings(Environment.LOCAL)

    assert "INFERENCE_API_KEY" in str(excinfo.value)


# ------------------------------------------------------------- source discipline ---


def test_a_dotenv_file_beside_the_process_is_not_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only the environment configures the backend (§21.1).

    A `.env` file is a second source the blank-rejection rule does not cover, and
    secrets come from the environment rather than from anything on disk. A checkout that
    happened to contain one must not quietly acquire its values.
    """
    (tmp_path / ".env").write_text("DATABASE_URL=postgres://from-a-file/db\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert load_settings(Environment.LOCAL).database_url is None


def test_the_process_wide_settings_object_is_built_once() -> None:
    """`get_settings` is cached: the environment is read once, and the result shared."""
    get_settings.cache_clear()
    try:
        first = get_settings()
        assert first is get_settings()
        assert first.environment is Environment.LOCAL
    finally:
        get_settings.cache_clear()
