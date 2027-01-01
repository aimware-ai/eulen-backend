"""`.env.example` names real settings and can be copied as it stands.

A template that drifted from the settings would send an operator to set a variable nothing reads,
and one with a blank value would stop the boot (`BlankConfigurationValueError`). So every name in
it, commented out or not, must be a setting, and every line left uncommented must load.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from config import Environment, load_settings
from config.base import AppSettings

EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"

NOT_SETTINGS = frozenset(
    {"EULEN_ENV", "SSL_CERT_FILE", "EVAL_BRAVE_API_KEY", "EVAL_TAVILY_API_KEY"}
)
"""Read by the process, the profile selector or the evaluation harness, not by `AppSettings`."""

LINE = re.compile(r"^(?P<comment>#\s*)?(?P<name>[A-Z][A-Z0-9_]*)=(?P<value>.*)$")


def entries() -> list[tuple[str, str, bool]]:
    """`(name, value, commented_out)` for every assignment the template shows."""
    found = []
    for raw in EXAMPLE.read_text(encoding="utf-8").splitlines():
        match = LINE.match(raw.strip())
        if match:
            found.append((match["name"], match["value"].strip(), match["comment"] is not None))
    return found


def test_the_template_exists_and_lists_the_enrichment_settings() -> None:
    names = {name for name, _value, _commented in entries()}

    assert {
        "CORE_API_KEY",
        "SEMANTIC_SCHOLAR_API_KEY",
        "RETRIEVAL_ENRICHMENT_PROVIDERS",
        "RETRIEVAL_ENRICHMENT_GRACE_SECONDS",
        "RETRIEVAL_RERANK_CANDIDATES_ARABIC",
        "DISABLED_RETRIEVAL_PROVIDERS",
    } <= names


def test_every_name_in_the_template_is_a_setting() -> None:
    fields = {name.upper() for name in AppSettings.model_fields}

    unknown = {name for name, _value, _commented in entries()} - fields - NOT_SETTINGS

    assert not unknown, f"not settings: {sorted(unknown)}"


def test_no_name_is_listed_twice() -> None:
    names = [name for name, _value, _commented in entries()]

    assert len(names) == len(set(names))


def test_a_line_left_uncommented_is_never_blank() -> None:
    blank = [name for name, value, commented in entries() if not commented and not value]

    assert not blank, f"a blank value stops the boot: {blank}"


NOT_SECRET = {"OBJECT_STORAGE_ACCESS_KEY_ID", "KIT_RATE_LIMIT_PER_KEY_PER_MINUTE"}
"""Settings named for a key that hold none."""


def test_a_secret_is_never_given_a_value_in_the_template() -> None:
    secret = re.compile(r"(KEY|SECRET|PASSWORD|TOKEN)", re.IGNORECASE)

    filled = [
        name
        for name, value, _commented in entries()
        if secret.search(name) and value and name not in NOT_SECRET
    ]
    assert not filled, f"a secret carries a value: {filled}"


def test_the_uncommented_lines_load_as_they_stand(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value, commented in entries():
        if not commented and name != "EULEN_ENV":
            monkeypatch.setenv(name, value)

    settings = load_settings(Environment.TEST)

    assert settings.retrieval_enrichment_providers == ()
    assert settings.retrieval_enrichment_grace_seconds == 0.5
    assert settings.retrieval_rerank_candidates_arabic == 40
    assert settings.disabled_retrieval_providers == ()
