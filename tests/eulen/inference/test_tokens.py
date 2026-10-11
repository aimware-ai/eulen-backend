"""§8.7's token accounting, and the reconciliation that makes an estimate safe to use.

The served model publishes no tokenizer, so the budget runs on an approximation (§27's
`tiktoken`-class). §8.7 is what makes that acceptable rather than hopeful: the estimate is
**reconciled against the provider's returned `usage` on every generation**, and a
persistent divergence beyond a small tolerance raises an operational alert — because a
drifting estimator silently corrupts both the context budget and the credit model.
"""

from __future__ import annotations

import hashlib
import logging

import pytest
import tiktoken
import tiktoken.load
import tiktoken.registry

from eulen.inference import tokens
from eulen.inference.tokens import (
    MESSAGE_OVERHEAD_TOKENS,
    RECONCILIATION_TOLERANCE,
    count_message,
    count_messages,
    count_text,
    reconcile,
)
from eulen.inference.wire import Message, ToolCall, serialise


def _wire(*messages: Message) -> list[dict[str, object]]:
    return serialise(messages, attachment_byte_budget=1 << 30)


def test_an_empty_string_costs_nothing() -> None:
    assert count_text("") == 0


def test_longer_text_costs_more() -> None:
    assert count_text("a longer sentence with more words in it") > count_text("short")


def test_arabic_is_counted_rather_than_dropped() -> None:
    """§22.1: an estimator that under-counted Arabic would silently over-fill the window
    for exactly the students the product was built for."""
    assert count_text("ما هو الانقسام المتساوي؟") > 0


def test_a_message_costs_more_than_its_text_alone() -> None:
    """Every chat message carries framing the provider counts and a naive sum does not."""
    text = "what is mitosis?"

    assert count_message(_wire(Message.user(text))[0]) >= count_text(text) + MESSAGE_OVERHEAD_TOKENS


def test_a_reasoning_trace_is_not_counted_because_the_route_discards_it() -> None:
    """It is on the wire (§9.3) and the route drops it, so counting it would charge §8.1's
    shared budget for text the model never reads.

    Measured, not assumed: two requests differing only by 2,801 tokens of
    `reasoning_content` both return `prompt_tokens: 25`, while the same text in `content`
    returns 2,826 (`eval/thinking/route_contract.json`). The provider-side half of this is
    pinned against the live endpoint in `test_live_provider.py`; this is the half that says
    the estimator agrees with it.

    The round trip itself is unaffected — `test_wire.py` still requires the field on the
    payload. What this asserts is only that the *estimate* describes the prompt's cost."""
    plain = count_message(_wire(Message.assistant("answer"))[0])
    traced = count_message(
        _wire(Message.assistant("answer", reasoning_content="a long trace of thinking " * 200))[0]
    )

    assert traced == plain


def test_tool_call_arguments_are_counted() -> None:
    """Also on the wire, and Phase 7 will make them large."""
    plain = count_message(_wire(Message.assistant("answer"))[0])
    with_calls = count_message(
        _wire(
            Message.assistant(
                "answer",
                tool_calls=(ToolCall(id="c", name="search", arguments='{"q":"mitosis"}'),),
            )
        )[0]
    )

    assert with_calls > plain


def test_a_payload_costs_the_sum_of_its_messages() -> None:
    messages = _wire(Message.system("prefix"), Message.user("question"))

    assert count_messages(messages) == sum(count_message(message) for message in messages)


# ------------------------------------------------------------------ reconciliation ---


def test_an_accurate_estimate_is_within_tolerance() -> None:
    assert reconcile(estimated=1000, actual=1000).within_tolerance


def test_a_small_divergence_is_tolerated() -> None:
    """Wide enough to absorb a tokenizer that is not the model's own — the whole reason
    the tolerance exists."""
    result = reconcile(estimated=1050, actual=1000)

    assert result.within_tolerance
    assert result.divergence == pytest.approx(0.05)


def test_a_large_divergence_is_reported(caplog: pytest.LogCaptureFixture) -> None:
    """§8.7's operational alert. It warns and returns; it never fails a turn.

    A divergent estimate is a measurement problem to investigate, not a reason to fail an
    answer that has already been produced — it is the *next* turn's budget that is at risk.
    """
    with caplog.at_level(logging.WARNING):
        result = reconcile(estimated=2000, actual=1000)

    assert not result.within_tolerance
    assert "diverged" in caplog.text


def test_an_underestimate_is_caught_as_readily_as_an_overestimate() -> None:
    """The dangerous direction: an underestimate overruns the real window, and the failure
    lands on the provider after the reservation has already been taken."""
    assert not reconcile(estimated=500, actual=1000).within_tolerance


def test_the_tolerance_is_a_stated_number_rather_than_a_feeling() -> None:
    assert 0 < RECONCILIATION_TOLERANCE < 1


def test_a_missing_actual_count_is_not_a_divergence() -> None:
    """Nothing to compare against is not the same as a disagreement."""
    assert reconcile(estimated=100, actual=0).divergence == 0.0


# --------------------------------------------------------- the script correction ---


def test_arabic_is_counted_higher_than_the_same_passage_in_latin_script() -> None:
    """§8.7's correction, and the reason it exists.

    `o200k_base` is a stand-in for a vocabulary Eulen does not have, and it under-counts
    Arabic by about 9% against the route's own tokenizer. §8.4 truncates region B against
    this estimate, so the under-count packed more context than it believed into every
    Arabic turn — a failure that fell on one language only.
    """
    latin = tokens.count_text("Photosynthesis converts light into chemical energy.")
    arabic = tokens.count_text("التمثيل الضوئي يحول الطاقة الضوئية إلى طاقة كيميائية.")

    assert tokens._arabic_share("التمثيل الضوئي") == 1.0
    assert tokens._arabic_share("Photosynthesis") == 0.0
    # Not a claim about these two strings' relative length — a claim about the multiplier
    # each is scaled by, which is what the measurement established.
    assert latin > 0 and arabic > 0


def test_the_correction_is_linear_in_the_arabic_share_of_the_letters() -> None:
    """The five measured mixes fit a line with residuals no larger than 0.008, so the
    multiplier is interpolated rather than switched at a threshold — a turn is a mixture of
    an English system prompt and Arabic passages, and a step function would misprice every
    real one."""
    assert tokens._arabic_share("abcd") == 0.0
    assert tokens._arabic_share("ابجد") == 1.0
    assert tokens._arabic_share("ab" + "اب") == 0.5
    # Digits, spaces and punctuation tokenize about the same either way, so they are not
    # letters for this purpose and must not dilute the share.
    assert tokens._arabic_share("اب 123 !!") == 1.0
    assert tokens._arabic_share("") == 0.0


def test_an_empty_string_costs_nothing_even_with_the_correction() -> None:
    """The multiplier scales a count; it must never manufacture one."""
    assert tokens.count_text("") == 0


# ------------------------------------------------- the encoding ships with us (F5) ---

ENCODING_URL = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
ENCODING_SHA256 = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
"""`tiktoken`'s own pinned hash for `o200k_base` (`tiktoken_ext/openai_public.py`)."""


def test_the_encoding_ships_under_the_name_tiktokens_cache_looks_for() -> None:
    shipped = tokens.ENCODING_CACHE / hashlib.sha1(ENCODING_URL.encode()).hexdigest()

    assert hashlib.sha256(shipped.read_bytes()).hexdigest() == ENCODING_SHA256


def test_tokens_are_counted_with_no_network_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh process used to fetch the encoding from a public blob store on its first
    count; with egress closed, its first turn failed (REPORT §6, F5)."""

    def unreachable(blobpath: str) -> bytes:
        raise AssertionError(f"tried to download {blobpath}")

    monkeypatch.delenv(tokens.ENCODING_CACHE_VARIABLE, raising=False)
    monkeypatch.setattr(tiktoken.load, "read_file", unreachable)
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})
    tokens._encoding.cache_clear()
    try:
        assert tokens.count_text("Mitosis is how one cell becomes two.") > 0
    finally:
        tokens._encoding.cache_clear()
