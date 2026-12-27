"""The production configuration (`vendors/supabase_auth/config/auth.env.example`, §5.2).

**The template is the artifact the 25 gates were earned with, in production values.** The gates
were proven against a configuration the bake-off builds for its own harness — a mock provider
behind a test CA, a mail sink, loopback URLs — and every variable in it that is not *harness-only*
has to appear here too, or the deployment ships without something a gate depends on. That comparison
is the point of this file: a variable the harness sets and the template forgets is a gate silently
lost between "proven" and "deployed".

Three kinds of difference are allowed, and each has to be written down with its reason:

* harness-only — a value that exists to reach the mock provider or the test CA, which production
  must not have (trusting a test CA is worse than trusting nothing);
* deliberately not skipped — a check the harness disables for its mock and production keeps;
* owned elsewhere — a variable the rotation writes into the watched directory instead of the
  environment.

**And the entrypoint only accepts what the template documents.** The reverse comparison — every
variable `entrypoint.sh` refuses to start without must be in the template — is what keeps the
runbook and the code from disagreeing about what a deployment needs.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Final

import httpx2

from eulen.accounts.send_email_hook import HOOK_PATH
from tools.identity_bakeoff import pki
from tools.identity_bakeoff.candidates.base import Environment
from tools.identity_bakeoff.candidates.supabase import SupabaseAuth
from tools.identity_bakeoff.flows import Browser, Mailpit, MockControl
from tools.identity_bakeoff.mock_providers import ALL_HOSTS

ROOT = Path(__file__).resolve().parents[3]
VENDOR = ROOT / "vendors" / "supabase_auth"
TEMPLATE = (VENDOR / "config" / "auth.env.example").read_text(encoding="utf-8")
SCRIPT = (VENDOR / "image" / "entrypoint.sh").read_text(encoding="utf-8")

PROVIDERS: Final = ("GOOGLE", "FACEBOOK", "APPLE", "AZURE", "X")

# A variable the harness sets, what it is for there, and why the deployment differs. Every entry is
# a decision somebody made rather than an omission, which is the only reason this list is allowed to
# exist at all.
HARNESS_ONLY: Final = {
    "SSL_CERT_FILE": (
        "trusts the bake-off's own certificate authority; production trusts the system store"
    ),
    "GOTRUE_EXTERNAL_TWITTER_ENABLED": (
        "the legacy OAuth 1.0a X provider, enabled by the harness only to record which of the two "
        "X providers a candidate has; production offers the modern one"
    ),
    "GOTRUE_EXTERNAL_TWITTER_CLIENT_ID": "as above",
    "GOTRUE_EXTERNAL_TWITTER_SECRET": "as above",
    "GOTRUE_EXTERNAL_TWITTER_REDIRECT_URI": "as above",
}

# Not "harness-only": the harness disables a check its mock cannot satisfy, and the deployment is
# proved to pass it without (`identity-bakeoff.yml` runs the battery against the built image).
NOT_SKIPPED_IN_PRODUCTION: Final = {
    "GOTRUE_EXTERNAL_FACEBOOK_SKIP_NONCE_CHECK": (
        "a deployment does not skip an authentication check to satisfy a mock; the deployed gate "
        "run is what proves Facebook passes without it"
    ),
}

OWNED_BY_THE_ROTATION: Final = {
    "GOTRUE_JWT_KEYS": (
        "the rotation writes the signing key set into the watched directory, which overrides the "
        "environment"
    ),
    "GOTRUE_EXTERNAL_APPLE_SECRET": (
        "minted from the Apple team key by the rotation, 7 days before each 30-day life ends"
    ),
}

# Derived by the entrypoint from something the platform supplies, so that one value cannot disagree
# with another.
SUPPLIED_BY_THE_ENTRYPOINT: Final = {
    "DATABASE_URL": (
        "exported from AUTH_DATABASE_SERVICE_URL so the service never holds the database owner's "
        "credentials"
    ),
    "GOTRUE_DB_DATABASE_URL": (
        "the same value again: GoTrue prefers this over DATABASE_URL, and the entrypoint sets both "
        "so neither can be the one somebody forgot"
    ),
    "GOTRUE_API_PORT": "exported from the platform's PORT, which is the port the proxy routes to",
}

# The harness measured GoTrue sending its own mail to a sink. Production hands every account message
# to the backend's send-email hook instead (founder decision D20, architecture §32.115), so the
# variables that configured GoTrue's own mailer have no place in the template — and the entrypoint
# refuses every `GOTRUE_SMTP_*` but the frequency, which GoTrue still applies before each message.
REPLACED_BY_THE_HOOK: Final = {
    "GOTRUE_SMTP_HOST": (
        "the harness's mail sink; production sends no mail from this service — the backend's hook "
        "does, and the entrypoint refuses a configured SMTP transport"
    ),
    "GOTRUE_SMTP_PORT": "as above",
    "GOTRUE_SMTP_ADMIN_EMAIL": "as above: the sender is the backend's EMAIL_FROM_ADDRESS",
    "GOTRUE_SMTP_SENDER_NAME": "as above",
    "GOTRUE_MAILER_URLPATHS_CONFIRMATION": (
        "places links in GoTrue's own templates, which production does not use; `/verify` is also "
        "GoTrue's default (`internal/conf/configuration.go:1185-1199`)"
    ),
    "GOTRUE_MAILER_URLPATHS_RECOVERY": "as above",
}

EXCUSED: Final = {
    **HARNESS_ONLY,
    **NOT_SKIPPED_IN_PRODUCTION,
    **OWNED_BY_THE_ROTATION,
    **SUPPLIED_BY_THE_ENTRYPOINT,
    **REPLACED_BY_THE_HOOK,
}

# A value a deployment must supply rather than the template. Placeholders are the reason the
# entrypoint can refuse a deployment that copied the file and stopped. `PASSWORD` only at the end:
# `GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION` names a rule about passwords, not one.
SECRET_NAME = re.compile(r"(SECRET|PASSWORD$|PASS$|TEAM_KEY|_DSN$|_KEY$)")


def template() -> dict[str, str]:
    """The template's assignment lines: a flat `KEY=value` file, comments ignored."""
    values: dict[str, str] = {}
    for line in TEMPLATE.splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        if name.strip():
            values[name.strip()] = value.strip()
    return values


def proven_environment(tmp_path: Path) -> dict[str, str]:
    """The bake-off's own configuration, built from the harness rather than restated here."""
    certs = tmp_path / "certs"
    pki.write_authority_and_server(certs, list(ALL_HOSTS))
    pki.write_apple_team_key(certs)
    http = httpx2.AsyncClient(timeout=30.0)
    environment = Environment(
        work=tmp_path,
        certs=certs,
        network="test",
        mock_tls_port=8443,
        browser=Browser(certs / pki.CA_FILE, 8443),
        mail=Mailpit("http://127.0.0.1:8025"),
        mock=MockControl("http://127.0.0.1:8081"),
        http=http,
    )
    try:
        return SupabaseAuth(environment)._environment()
    finally:
        asyncio.run(http.aclose())


def test_every_variable_the_proven_configuration_sets_is_in_the_template(
    tmp_path: Path,
) -> None:
    """A harness variable the template forgets is a gate lost between proven and deployed."""
    proven = set(proven_environment(tmp_path))
    documented = set(template())

    missing = proven - documented - set(EXCUSED)

    assert not missing, (
        f"{sorted(missing)} is set by the configuration the 25 gates were proven against and is "
        "neither in config/auth.env.example nor excused with a reason in this test"
    )


def test_the_excuses_are_still_excuses(tmp_path: Path) -> None:
    """An excuse for a variable the harness no longer sets is a stale decision, not a decision."""
    proven = set(proven_environment(tmp_path))

    assert set(EXCUSED) <= proven, (
        f"{sorted(set(EXCUSED) - proven)} is excused here and no longer set by the harness"
    )


def test_the_template_covers_every_provider_and_turns_on_the_ones_the_product_offers() -> None:
    """The entrypoint asks each of the five whether it is on, and X's is the modern OAuth 2.0 one.

    Apple's `SECRET` is the exception, and the only one: it is not a variable a deployment sets,
    because the rotation mints it (`rotation/apple.py`).
    """
    documented = template()

    for provider in PROVIDERS:
        for suffix in ("ENABLED", "CLIENT_ID", "SECRET"):
            if provider == "APPLE" and suffix == "SECRET":
                continue
            assert f"GOTRUE_EXTERNAL_{provider}_{suffix}" in documented
        assert f"GOTRUE_EXTERNAL_{provider}_REDIRECT_URI" in documented
    on = {name for name in PROVIDERS if documented[f"GOTRUE_EXTERNAL_{name}_ENABLED"] == "true"}
    assert on == {"GOOGLE", "FACEBOOK"}, "the two buttons eulen-frontend shows"


def _required_by_the_entrypoint() -> set[str]:
    """Every variable the entrypoint insists on, including the ones it names inside a loop.

    Reading the script rather than listing the names here is the point. `for _name in
    GOTRUE_SMTP_USER … ; do require "$_name"` is where a variable goes missing without anyone
    noticing: it has no line of its own to review, and an extraction that only recognises
    `require GOTRUE_…` cannot see it. The first `Identity deployed` run stopped on exactly that.
    """
    literal = {
        match.group(1)
        for match in re.finditer(
            r"\brequire(?:_secret|_unquoted)?\s+\"?([A-Z][A-Z0-9_]*)\"?", SCRIPT
        )
        # The provider loops require `"GOTRUE_EXTERNAL_${_provider}_${_suffix}"`, whose static part
        # is a prefix rather than a name; the provider test above covers the expansions.
        if not match.group(1).endswith("_")
    }
    looped = {
        name
        for block in re.findall(r"for _name in \\\n(.*?); do", SCRIPT, re.S)
        for name in re.findall(r"[A-Z][A-Z0-9_]{2,}", block)
    }
    asserted = set(re.findall(r"\bvalue_of ([A-Z][A-Z0-9_]*)", SCRIPT))
    return literal | looped | asserted


def test_the_template_covers_every_variable_the_entrypoint_requires() -> None:
    """The runbook and the code cannot disagree about what a deployment must set."""
    documented = template()
    required = _required_by_the_entrypoint()

    assert required, "the entrypoint's required-variable checks must be findable here"
    assert required <= set(documented), (
        f"{sorted(required - set(documented))} is required by image/entrypoint.sh and absent from "
        "config/auth.env.example"
    )


def test_no_secret_in_the_template_carries_a_usable_value() -> None:
    """Every secret-named variable is a placeholder or empty, never a value somebody typed."""
    for name, value in template().items():
        if SECRET_NAME.search(name) and not name.endswith("_ENABLED"):
            assert value == "" or "<" in value, f"{name} must be a placeholder, not a value"


VERIFY_BURST: Final = 30
"""GoTrue's burst for `/verify`, fixed in code (`internal/api/apilimiter/apilimiter.go`, `New`)."""


def test_a_one_time_code_cannot_be_guessed_from_one_client() -> None:
    """BLK-1: `POST /verify` accepts a code with only the address beside it, so a client may make at
    most `30 + VERIFY/300 × EXP` guesses in a code's life, and that over `10^LENGTH` is at most one
    in a thousand — counted per address from the header Railway's edge overwrites, the only one a
    client cannot forge."""
    documented = template()
    length = int(documented["GOTRUE_MAILER_OTP_LENGTH"])
    expiry = int(documented["GOTRUE_MAILER_OTP_EXP"])
    verify = int(documented["GOTRUE_RATE_LIMIT_VERIFY"])

    assert documented["GOTRUE_RATE_LIMIT_HEADER"] == "X-Real-IP"
    assert 6 <= length <= 10, "GoTrue turns any other length into 6 (`configuration.go:1206`)"
    guesses = VERIFY_BURST + verify / 300 * expiry
    assert guesses / 10**length <= 0.001
    assert (length, expiry, verify) == (10, 3600, 60), "the values measured through the edge"


def test_forty_rapid_guesses_meet_a_refusal_before_the_fortieth() -> None:
    """Forty guesses inside forty seconds — one a second, slower than the edge measurement's nine
    seconds for all forty — find the burst spent and fewer than ten tokens refilled, so the 39th
    is refused at the latest."""
    verify = int(template()["GOTRUE_RATE_LIMIT_VERIFY"])

    allowed = VERIFY_BURST + verify / 300 * 40

    assert allowed < 39


def test_the_template_hands_every_account_email_to_the_backend() -> None:
    """D20 (§32.115): the hook on, at the backend's own path over `https`, with a secret the
    deployment supplies — and no transport of GoTrue's own beside it."""
    documented = template()

    assert documented["GOTRUE_HOOK_SEND_EMAIL_ENABLED"] == "true"
    uri = documented["GOTRUE_HOOK_SEND_EMAIL_URI"]
    assert uri.startswith("https://") and uri.endswith(HOOK_PATH)
    assert "<" in documented["GOTRUE_HOOK_SEND_EMAIL_SECRETS"]
    assert [name for name in documented if name.startswith("GOTRUE_SMTP_")] == [
        "GOTRUE_SMTP_MAX_FREQUENCY"
    ]
    assert not [name for name in documented if name.startswith("GOTRUE_MAILER_URLPATHS_")]
    assert documented["GOTRUE_MAILER_AUTOCONFIRM"] == "false"
