"""The configuration surface itself: provider-agnostic names, and one place that reads it.

Both properties are stated in §30.3 and §32.66 and neither is self-enforcing. A
vendor-named variable costs nothing on the day it is added and costs a rename in every
deployment on the day the vendor changes; an `os.environ` read hidden in a domain module
is invisible until someone asks what this backend actually needs to run.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from config.base import AppSettings
from tests.conftest import REPOSITORY_ROOT

SWAPPABLE_VENDOR_NAMES = (
    "aws",
    "brave",
    "cloudflare",
    "deepinfra",
    "deepseek",
    "postgres",
    "railway",
    "resend",
    "supabase",
    "tavily",
    "tinybird",
    "upstash",
)
"""Vendors sitting behind an interface or a connection string, whose names must never
appear in a variable name (§30.3, §32.67).

Deliberately *not* here: `stripe` (§19.1 the sole processor),
`firecrawl` (§32.42 hosted-only), `sentry` (§32.17), `turnstile` (§32.16), `grobid`
(§32.13), and the named academic sources of §10.7. For each of those the vendor *is* the
capability, decided as such, so the vendor name is the honest name -- a variable called
`PAYMENT_PROCESSOR_KEY` would imply a swappability the architecture does not have.
"""

SCANNED_PACKAGES = ("eulen", "tools")

ENVIRONMENT_READS = (("os", "environ"), ("os", "getenv"))

VENDOR_NAME_IS_THE_CAPABILITY = (
    "eval_tavily_api_key",
    "eval_brave_api_key",
    "vendor_price_brave_per_1k_requests",
    "vendor_price_tavily_per_1k_requests",
)
"""§33.1 item 7's bilingual provider comparison (`tools/websearch_provider.py`,
`config/base.py`), for the identical reason `SWAPPABLE_VENDOR_NAMES`'s own docstring
already carves out `stripe`/`firecrawl`/etc.: naming these after the vendor is
not a production swappability leak, because the vendor identity *is* what the harness
tests — a head-to-head comparison needs both providers' credentials live at once, which
one swappable variable (`web_search_api_key`) cannot hold. Listed by exact field name
rather than exempted by pattern, so an unrelated future field that happens to contain
"tavily" or "brave" is not silently waved through.

**The two unit prices are here for the same reason, one level along.** §18.9's register is
per *vendor* by construction — "tagged so it can be summed independently" — and Brave and
Tavily are two contracts at two prices, not one capability at one. A single
`vendor_price_web_search_per_1k_requests` could price whichever provider §32.11 happens to
have selected, and would be unable to say what the *other* one cost during item 7's
comparison, which runs both at once. The swappability §30.3 protects is of the
implementation behind the interface; what a named vendor charged is a fact about that
vendor, and a register that could not name it would be back to the aggregate this whole
mechanism replaced."""


def _field_names() -> tuple[str, ...]:
    return tuple(AppSettings.model_fields)


def _swappable_field_names() -> tuple[str, ...]:
    """Every field the rule applies to: all of them, less the named exemptions."""
    return tuple(name for name in _field_names() if name not in VENDOR_NAME_IS_THE_CAPABILITY)


def test_every_exemption_names_a_field_that_exists() -> None:
    """An exemption for a field that has been renamed or removed would wave through whatever
    later takes its name, so the list is held to the fields it actually covers."""
    assert set(VENDOR_NAME_IS_THE_CAPABILITY) <= set(_field_names())


@pytest.mark.parametrize("field_name", _swappable_field_names())
def test_no_variable_is_named_after_a_swappable_vendor(field_name: str) -> None:
    offenders = [vendor for vendor in SWAPPABLE_VENDOR_NAMES if vendor in field_name]
    assert not offenders, (
        f"{field_name.upper()} names {offenders}, which sits behind an interface or a "
        "connection string. A provider change must cost no rename (§30.3)."
    )


def test_every_declared_field_documents_itself() -> None:
    """A variable nobody can explain is a variable nobody can safely remove."""
    undocumented = [
        name for name, field in AppSettings.model_fields.items() if not field.description
    ]
    assert not undocumented


def _reads_environment(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        value = node.value
        if isinstance(value, ast.Name) and (value.id, node.attr) in ENVIRONMENT_READS:
            lines.append(node.lineno)
    return lines


def _python_files() -> list[Path]:
    files: list[Path] = []
    for package in SCANNED_PACKAGES:
        files.extend(sorted((REPOSITORY_ROOT / package).rglob("*.py")))
    return files


def test_nothing_outside_config_reads_the_environment() -> None:
    """One configuration surface, or eleven (§30.3).

    `config/` is the only package permitted to touch `os.environ`. Everything else
    receives a settings object, which is what makes the declared surface a complete
    answer to "what does this backend read".
    """
    offenders: list[str] = []
    for path in _python_files():
        source = path.read_text(encoding="utf-8")
        for lineno in _reads_environment(ast.parse(source, filename=str(path))):
            offenders.append(f"{path.relative_to(REPOSITORY_ROOT).as_posix()}:{lineno}")

    assert not offenders, (
        f"these modules read the environment directly instead of taking settings: {offenders}"
    )


def test_the_scan_would_catch_a_violation() -> None:
    """The previous test passes trivially if the detector is broken, so prove it works."""
    tree = ast.parse("import os\nvalue = os.environ['DATABASE_URL']\n")
    assert _reads_environment(tree) == [2]

    tree = ast.parse("import os\nvalue = os.getenv('DATABASE_URL')\n")
    assert _reads_environment(tree) == [2]
