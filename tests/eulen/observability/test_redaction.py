"""Redaction: credential fields, content fields, and credential-shaped free text (§25.1).

Every case here is a way a credential or a student's words could otherwise reach a log
line that Eulen retains indefinitely (§4.6, §21.1).
"""

from __future__ import annotations

import time
import traceback
import uuid
from enum import Enum

import asyncpg  # type: ignore[import-untyped]
import pytest
from sqlalchemy.exc import IntegrityError

from eulen.observability.redaction import (
    REDACTED,
    Redactor,
    is_content_field,
    is_credential_field,
)

SECRET = "sk-live-abcdef1234567890"


@pytest.fixture
def redactor() -> Redactor:
    return Redactor(secret_values=[SECRET, "postgres-password-value"])


# ------------------------------------------------------------- field classification ---


@pytest.mark.parametrize(
    "name",
    [
        "api_key",
        "API_KEY",
        "inference_api_key",
        "stripe_webhook_secret",
        "password",
        "passwd",
        "authorization",
        "access_token",
        "stripe_checkout_session_id",
        "signature",
        "sentry_dsn",
        "cookie",
        "activation_key_hash",
    ],
)
def test_credential_field_names_are_recognised(name: str) -> None:
    assert is_credential_field(name)


@pytest.mark.parametrize("name", ["user_id", "thread_id", "duration_ms", "status", "count"])
def test_ordinary_field_names_are_not_credentials(name: str) -> None:
    assert not is_credential_field(name)


@pytest.mark.parametrize(
    "name",
    ["content", "reasoning_content", "messages", "prompt", "quote", "query", "email", "abstract"],
)
def test_content_field_names_are_recognised(name: str) -> None:
    assert is_content_field(name)


def test_content_matching_is_exact_not_substring() -> None:
    """`content_chars` is a length, and a length is exactly what a call site may log."""
    assert not is_content_field("content_chars")
    assert not is_content_field("message_id")


# -------------------------------------------------------------- structured fields ---


def test_credential_field_value_is_replaced(redactor: Redactor) -> None:
    assert redactor.mapping({"inference_api_key": "whatever-it-is"}) == {
        "inference_api_key": REDACTED
    }


def test_content_field_value_is_replaced(redactor: Redactor) -> None:
    assert redactor.mapping({"content": "ما هي قوانين نيوتن؟"}) == {"content": REDACTED}


def test_ordinary_field_value_survives(redactor: Redactor) -> None:
    assert redactor.mapping({"thread_id": "01998f0e"}) == {"thread_id": "01998f0e"}


def test_nested_mappings_are_walked(redactor: Redactor) -> None:
    result = redactor.mapping(
        {
            "request": {"headers": {"authorization": "Bearer abcdefghijkl"}, "path": "/v1/threads"},
            "usage": {"input_tokens": 812},
        }
    )
    assert result == {
        "request": {"headers": {"authorization": REDACTED}, "path": "/v1/threads"},
        "usage": {"input_tokens": 812},
    }


class _Field(Enum):
    """A plain `Enum`, deliberately not a `StrEnum`: its keys are not strings."""

    API_KEY = "api_key"
    CONTENT = "content"
    COUNT = "count"


def test_integer_keys_are_normalized_rather_than_crashing(redactor: Redactor) -> None:
    """`is_credential_field` called `.lower()` on the key it was handed.

    An integer id is an ordinary mapping key in a diagnostic payload; the formatter must
    render it, not raise on it.
    """
    assert redactor.mapping({7: "seven", 8: SECRET}) == {"7": "seven", "8": REDACTED}


def test_enum_keys_are_classified_by_their_value(redactor: Redactor) -> None:
    """A credential behind an enum key is still a credential, and a count is still a count."""
    assert redactor.mapping(
        {_Field.API_KEY: SECRET, _Field.CONTENT: "a question", _Field.COUNT: 3}
    ) == {"api_key": REDACTED, "content": REDACTED, "count": 3}


def test_uuid_keys_are_normalized_and_their_values_still_scrubbed(redactor: Redactor) -> None:
    identifier = uuid.UUID("01998f0e-0000-4000-8000-000000000001")

    assert redactor.mapping({identifier: SECRET}) == {str(identifier): REDACTED}


@pytest.mark.parametrize(
    "name",
    [
        "input_tokens",
        "output_tokens",
        "usage_cached_input_tokens",
        "tokenizer",
        "keyword",
        "monkey_patched",
    ],
)
def test_token_counts_and_lookalikes_are_not_treated_as_credentials(name: str) -> None:
    """§25.2's cost ledger is built from the provider's token counts.

    Redacting them would blind the one measurement that converts the credit model's
    assumptions into facts, and §25.3's cached-vs-uncached ratio with it.
    """
    assert not is_credential_field(name)


def test_the_singular_token_is_still_a_credential() -> None:
    assert is_credential_field("access_token")
    assert is_credential_field("refresh_token")


def test_a_session_column_and_a_token_count_are_not_credentials() -> None:
    """Both are §25.4 archive columns, and redacting them made the archive unusable.

    `council_takes.session_id` is the council session an answer belongs to — the join an
    investigation into a council run needs, and a UUID naming the account's own artifact.
    `corpus_chunks.token_count` is a length, the counterpart of `content_chars`.

    The exemption is by whole name rather than by segment, which is what keeps
    `stripe_checkout_session_id` redacted: `session` is still a marker everywhere else.
    """
    assert not is_credential_field("session_id")
    assert not is_credential_field("token_count")
    assert is_credential_field("stripe_checkout_session_id")
    assert is_credential_field("session_token")


def test_sequences_are_walked(redactor: Redactor) -> None:
    assert redactor.value([SECRET, "safe"]) == [REDACTED, "safe"]


def test_recursion_is_bounded(redactor: Redactor) -> None:
    """A pathological structure must not turn a log call into a stack overflow."""
    node: dict[str, object] = {"leaf": SECRET}
    for _ in range(50):
        node = {"nested": node}

    rendered = repr(redactor.mapping(node))

    assert SECRET not in rendered


def test_exceptions_are_rendered_and_redacted(redactor: Redactor) -> None:
    result = redactor.value(RuntimeError(f"provider rejected {SECRET}"))
    assert result == f"RuntimeError: provider rejected {REDACTED}"


# --------------------------------------------------------------------- free text ---


def test_live_configured_secret_is_scrubbed_from_free_text(redactor: Redactor) -> None:
    """§21.1: an error names the failing entry point and never the key."""
    assert (
        redactor.text(f"401 from provider using {SECRET}") == f"401 from provider using {REDACTED}"
    )


@pytest.mark.parametrize(
    ("text", "must_not_contain"),
    [
        ("Authorization: Bearer abcdefghijklmnop", "abcdefghijklmnop"),
        ("Authorization: Basic YWxhZGRpbjpvcGVuc2VzYW1l", "YWxhZGRpbjpvcGVuc2VzYW1l"),
        (
            "token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.dBjftJeZ4CVPmB92K27uhbUJU1p1r",
            "eyJhbGciOiJIUzI1NiJ9",
        ),
        ("stripe said sk_live_51H8xKzABCDEFGH is invalid", "sk_live_51H8xKzABCDEFGH"),
        ("signature whsec_9f8a7b6c5d4e3f2a mismatched", "whsec_9f8a7b6c5d4e3f2a"),
        ("the key eulen_kit_Zr9Kp2Lm-N4xTy7_UwB was sent in a URL", "Zr9Kp2Lm-N4xTy7_UwB"),
        # A Standard Webhooks secret is base64, so `+`, `/` and `=` sit inside it.
        ("hook secret v1,whsec_q+Zr/9Kp2LmN4xTy7UwB= refused", "Kp2LmN4xTy7UwB"),
        ("connect postgresql://eulen:hunter2hunter2@db.internal:5432/eulen", "hunter2hunter2"),
        ("connect rediss://default:AXbQm9ZkQ0NkYw@cache.internal:6379", "AXbQm9ZkQ0NkYw"),
        ("connect redis://:AXbQm9ZkQ0NkYw@cache.internal:6379", "AXbQm9ZkQ0NkYw"),
    ],
)
def test_credential_shaped_text_is_scrubbed(
    redactor: Redactor, text: str, must_not_contain: str
) -> None:
    assert must_not_contain not in redactor.text(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The access log's request line: what a student typed in a search box.
        (
            "/v1/threads/search?q=what%20it%27s%20called&limit=20",
            "/v1/threads/search?q=[redacted]&limit=[redacted]",
        ),
        # The way back from a sign-in elsewhere, with its one-time code.
        (
            "/v1/library/reference-managers/mendeley/callback?code=Zx9&state=abc",
            "/v1/library/reference-managers/mendeley/callback?code=[redacted]&state=[redacted]",
        ),
        # An HTTP library's error, which quotes the address it failed at.
        (
            "Client error '429' for url 'https://api.openalex.org/works?search=%22a+b%22&api_key=k'",
            "Client error '429' for url "
            "'https://api.openalex.org/works?search=[redacted]&api_key=[redacted]",
        ),
        # A signed link somebody pasted.
        (
            "https://files.example/notes.pdf?X-Amz-Signature=c0ffee",
            "https://files.example/notes.pdf?X-Amz-Signature=[redacted]",
        ),
    ],
)
def test_an_address_keeps_the_names_in_its_query_and_not_the_values(
    redactor: Redactor, text: str, expected: str
) -> None:
    """§25.1: the names say what was asked and which parameter was refused; the values are what
    a student searched for, or a credential."""
    assert redactor.text(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "DELETE https://api.zotero.org/keys/P9NiFoyLeZu2bZNvvuQPDWsd?oauth_version=1.0",
            "DELETE https://api.zotero.org/keys/[redacted]?oauth_version=[redacted]",
        ),
        (
            "GET https://doaj.org/api/search/articles/title%3A%22metformin%22?pageSize=5",
            "GET https://doaj.org/api/search/articles/[redacted]?pageSize=[redacted]",
        ),
    ],
)
def test_a_key_or_a_search_in_an_addresss_path_is_removed(
    redactor: Redactor, text: str, expected: str
) -> None:
    """Revoking a Zotero key names it, and a DOAJ search is a path."""
    assert redactor.text(text) == expected


@pytest.mark.parametrize("unit", ["?a", "&b", "?a=&", "/?/&=", "&=", "?=x&"])
def test_a_crafted_address_costs_no_more_than_its_length(redactor: Redactor, unit: str) -> None:
    """Anybody can send a request line of tens of thousands of characters, and it is logged."""
    started = time.perf_counter()
    redactor.text("/v1" + unit * 20_000)
    assert time.perf_counter() - started < 1.0


def test_scrubbing_keeps_the_part_that_makes_an_error_diagnosable(redactor: Redactor) -> None:
    """Redaction must not turn a useful error into an unreadable one."""
    scrubbed = redactor.text("connect postgresql://eulen:hunter2hunter2@db.internal:5432/eulen")
    assert "db.internal:5432/eulen" in scrubbed
    assert scrubbed.startswith("connect postgresql://")


def test_a_refused_row_is_not_quoted_and_what_refused_it_still_is(redactor: Redactor) -> None:
    """Postgres quotes the row a constraint refused: on `messages`, what a student wrote. Raised
    for real, so the text is the driver's own and the traceback has every link of the chain."""

    def refused() -> None:
        try:
            raise asyncpg.NotNullViolationError.new(
                {
                    "C": "23502",
                    "M": 'null value in column "role" violates not-null constraint',
                    "D": "Failing row contains (7, My exam\n\nis on [Monday]. (Help.), null).",
                }
            )
        except asyncpg.PostgresError as error:
            raise IntegrityError("INSERT INTO messages", None, error) from error

    with pytest.raises(IntegrityError) as raised:
        refused()
    logged = redactor.text("".join(traceback.format_exception(raised.value)))

    assert "exam" not in logged
    assert "Monday" not in logged
    assert logged.count('null value in column "role" violates not-null constraint') == 2
    assert logged.count(REDACTED) == 2
    assert "[SQL: INSERT INTO messages]" in logged


def test_ordinary_text_is_untouched(redactor: Redactor) -> None:
    message = "Generation complete in 1284 ms"
    assert redactor.text(message) == message


def test_a_very_short_configured_value_is_not_used_as_a_scrub_pattern() -> None:
    """Scrubbing on a two-character value would redact the log into uselessness."""
    redactor = Redactor(secret_values=["ab"])
    assert redactor.text("abstract about abalone") == "abstract about abalone"


def test_overlapping_secrets_are_scrubbed_longest_first() -> None:
    redactor = Redactor(secret_values=["prefix-secret", "prefix-secret-longer"])
    assert redactor.text("value prefix-secret-longer here") == f"value {REDACTED} here"


def test_absent_percent_arguments_stay_absent(redactor: Redactor) -> None:
    assert redactor.arguments(None) is None


def test_mapping_style_percent_arguments_are_redacted(redactor: Redactor) -> None:
    """`log.info("%(key)s", {...})` is as valid as the positional form, and as leaky."""
    assert redactor.arguments({"api_key": SECRET, "attempt": 2}) == {
        "api_key": REDACTED,
        "attempt": 2,
    }


def test_deep_sequences_are_bounded_too(redactor: Redactor) -> None:
    """The depth cap guards the value walk, not only the mapping walk."""
    node: object = [SECRET]
    for _ in range(50):
        node = [node]

    assert SECRET not in repr(redactor.value(node))
