"""§8.7's token accounting, and the reconciliation that makes an estimate safe to use.

The served model publishes no tokenizer, so the budget runs on an approximation (§27's
`tiktoken`-class). §8.7 is what makes that acceptable rather than hopeful: the estimate is
**reconciled against the provider's returned `usage` on every generation**, and a
persistent divergence beyond a small tolerance raises an operational alert — because a
drifting estimator silently corrupts both the context budget and the credit model.
"""

from __future__ import annotations

import logging

import pytest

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
