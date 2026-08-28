"""§21.1's credential scrubbing on every tool exception.

Phase 8's third verification item: *"A tool exception containing a credential is scrubbed
before logging and before reaching the model."* Both halves are asserted, and the second is
the one this module exists for — the logging boundary was already unconditional after
Phase 1, but a log line is not the only place an error string lands. An external call that
fails inside a turn produces text a tool-result message can carry straight into the context
window, where the log formatter never sees it.

**Why this matters more here than in most products:** Eulen retains conversations
**indefinitely** (§4.6). A key echoed back inside a provider's error message and written into
a `messages` row is not a transient leak — it is a permanent record, in a table with no purge
job anywhere in this backend, that every later turn in that thread replays into the model's
context.
"""

from __future__ import annotations

import pytest

from eulen.knowledge.external.providers import ProviderError
from eulen.knowledge.external.scrub import TRUNCATION_NOTICE, scrub_exception, scrub_text
from eulen.observability.redaction import REDACTED, Redactor

LIVE_SECRET = "sk-live-9f3c2a7e41b8d6"


@pytest.fixture
def redactor() -> Redactor:
    """A redactor holding one live configured secret, as `configure_observability` builds
    it from the settings surface."""
    return Redactor(secret_values=(LIVE_SECRET,))


# ---------------------------------------------------------- before reaching the model ---


@pytest.mark.parametrize(
    "message",
    [
        "GET https://api.openalex.org/works?search=x&api_key=abc123def456 failed",
        "GET https://api.example.com/v1?access_token=zzzzzzzzzzzz returned 401",
        "connect wss://connect.browserbase.com?apiKey=bb_live_abcdef123456 refused",
        "POST /search?signature=deadbeefcafebabe rejected",
    ],
)
def test_a_credential_in_a_query_string_is_removed(message: str, redactor: Redactor) -> None:
    """**The shape this package meets most, and the one the shared redactor does not
    cover.**

    `observability.redaction` handles bearer headers, JWTs, Stripe keys and connection-string
    userinfo — none of which is how a hosted CDP endpoint or a keyed academic API presents a
    credential. OpenAlex, Springer and Browserbase all put theirs in the query string, and an
    HTTP client quotes the full request URL in its error by default.
    """
    scrubbed = scrub_text(message, redactor)

    assert REDACTED in scrubbed
    for secret in ("abc123def456", "zzzzzzzzzzzz", "bb_live_abcdef123456", "deadbeefcafebabe"):
        assert secret not in scrubbed


def test_the_parameter_name_survives_so_the_diagnosis_does() -> None:
    """ "The API key was rejected" and "the signature was rejected" are different diagnoses.

    Removing the whole pair would be safe and useless; the value goes and the name stays.
    """
    scrubbed = scrub_text("failed: https://x.test/a?api_key=SECRETVALUE1234", Redactor())

    assert "api_key=" in scrubbed
    assert "SECRETVALUE1234" not in scrubbed


def test_a_live_configured_secret_echoed_back_by_a_provider_is_removed(
    redactor: Redactor,
) -> None:
    """§21.1: "any error names the failing entry point and never the key".

    A provider that quotes the credential it rejected is the case this covers, and it is not
    hypothetical — several APIs echo the offending token in their error body.
    """
    scrubbed = scrub_text(f"Invalid key {LIVE_SECRET} for project eulen", redactor)

    assert LIVE_SECRET not in scrubbed
    assert REDACTED in scrubbed


def test_bearer_tokens_and_jwts_are_removed_by_the_shared_rules(redactor: Redactor) -> None:
    """The shared `Redactor` is reused rather than reimplemented.

    Two credential patterns that drift apart are worse than one that is imperfect: a rule
    added to the logging side and forgotten here would produce an error string that is safe
    in Sentry and unsafe in a student's conversation.
    """
    scrubbed = scrub_text(
        "Authorization: Bearer abcdefghijklmnop rejected; token "
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl expired",
        redactor,
    )

    assert "abcdefghijklmnop" not in scrubbed
    assert "eyJhbGciOiJIUzI1NiJ9" not in scrubbed


def test_an_exception_keeps_its_type_and_loses_its_payload(redactor: Redactor) -> None:
    """The type is most of the diagnostic value and is not a leak.

    `TimeoutError` and `SSRFRejectedError` are different operational facts, and a caller that
    could not tell them apart would be unable to decide whether the rung is slow or the URL
    was hostile.
    """
    error = ProviderError("openalex", f"HTTP 401 for key {LIVE_SECRET}")

    rendered = scrub_exception(error, redactor)

    assert rendered.startswith("ProviderError:")
    assert "openalex" in rendered
    assert LIVE_SECRET not in rendered


def test_an_exception_with_no_message_still_names_its_type(redactor: Redactor) -> None:
    assert scrub_exception(RuntimeError(), redactor) == "RuntimeError"


def test_an_oversized_error_body_is_bounded(redactor: Redactor) -> None:
    """A bound on what an origin can put in front of the model through an error path.

    §21.3 treats externally fetched content as untrusted, and an exception message *is*
    externally fetched content arriving through a channel nobody thinks of as one — a server
    returning ten kilobytes of attacker-chosen text in a `500` body would otherwise have it
    rendered into a tool result verbatim.
    """
    scrubbed = scrub_text("A" * 5_000, redactor)

    assert len(scrubbed) < 1_000
    assert scrubbed.endswith(TRUNCATION_NOTICE)


def test_a_scrubbed_message_is_still_usable(redactor: Redactor) -> None:
    """The point is not silence.

    §10.11's discipline is that `error` is never presented as `empty`, and an unusable error
    message pushes a caller toward exactly that collapse — so what survives names the source
    and the failure class.
    """
    rendered = scrub_exception(ProviderError("doaj", "HTTP 503"), redactor)

    assert "doaj" in rendered
    assert "503" in rendered


# --------------------------------------------------------------- before it is logged ---


def test_the_logging_boundary_scrubs_the_same_exception(redactor: Redactor) -> None:
    """The other half of §21.1's requirement.

    Redaction lives in the formatter rather than at call sites so that nothing reaches a
    handler unscrubbed — including a log line emitted by a third-party library, or by a
    module written by someone who never read §25.1. This asserts the two paths agree.
    """
    error = ProviderError("openalex", f"HTTP 401 for key {LIVE_SECRET}")

    assert LIVE_SECRET not in str(redactor.value(error))
    assert LIVE_SECRET not in scrub_exception(error, redactor)


def test_a_provider_error_carries_no_response_body_in_the_first_place() -> None:
    """Belt and braces, and this is the belt.

    The cheapest way to honour §21.1 at the source is not to put a provider's response into
    an exception message at all — so `ProviderError` takes a short typed detail rather than
    the body, and the scrubber is what catches everything else.
    """
    error = ProviderError("crossref", "HTTP 429")

    assert str(error) == "crossref could not be reached: HTTP 429."
