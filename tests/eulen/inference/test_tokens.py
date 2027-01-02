"""§8.7's token accounting, and the reconciliation that keeps it honest.

Text is counted with the served model's published tokenizer, which a live check showed to be
exactly what the route bills; the framing around messages is the measured constant. The
estimate is still **reconciled against the provider's returned `usage` on every generation**,
because tool declarations and tool calls are rendered in a way the route does not publish.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final

import pytest

from eulen.inference import tokens
from eulen.inference.tokens import (
    RECONCILIATION_TOLERANCE,
    TokenizerError,
    count_message,
    count_messages,
    count_prompt,
    count_text,
    count_tools,
    reconcile,
)
from eulen.inference.wire import Message, ToolCall, serialise
from tests.conftest import REPOSITORY_ROOT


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


def test_a_message_costs_its_text_and_its_roles_framing() -> None:
    """Every chat message carries framing the provider counts and a naive sum does not."""
    text = "what is mitosis?"

    assert count_message(_wire(Message.user(text))[0]) == count_text(text) + 1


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


def test_a_tool_calls_structure_is_counted_per_call() -> None:
    """A tool call is re-rendered for every call, so two calls cost more than one plus the
    per-message framing — which is what counting only string values got wrong.

    The message overhead is a per-message allowance; it cannot grow with the number of calls
    on the message, so a transcript of forty tool calls used to be charged the framing of
    one. The nested keys (`id`, `type`, `function`, `name`, `arguments`) are the structure
    the provider re-renders, so they are counted.
    """
    call = ToolCall(id="call_a1b2c3d4e5f6", name="search", arguments='{"q":"mitosis"}')
    with_one = count_message(_wire(Message.assistant("answer", tool_calls=(call,)))[0])
    with_two = count_message(_wire(Message.assistant("answer", tool_calls=(call, call)))[0])
    plain = count_message(_wire(Message.assistant("answer"))[0])

    assert with_two - with_one > 0
    assert with_one - plain > count_text(call.arguments)


def test_a_tools_array_costs_something_and_its_schema_is_counted() -> None:
    """§9.3: every request that offers a tool sends its declaration, so the provider counts
    it on every turn that offers it — estimating from `messages` alone understated the call
    by the size of its array (§8.7)."""
    definition: dict[str, Any] = {
        "type": "function",
        "function": {
            "name": "search_corpus",
            "description": "Search the student's sources.",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
        },
    }

    assert count_tools(()) == 0
    assert count_tools((definition,)) > count_text(definition["function"]["description"])
    assert count_tools((definition, definition)) > count_tools((definition,))


def test_a_nested_dicts_keys_are_counted() -> None:
    """A nested dict's keys are structure the provider re-renders, and the per-message
    allowance is a per-message number that cannot grow with what the message contains.

    Counting only string *values* therefore charged a tool call's `id`, `type`, `function`
    and `name` nothing at all, so a transcript of forty calls was charged the framing of
    one. The distinction is deliberate rather than incidental: the message's own keys are
    covered by `MESSAGE_OVERHEAD_TOKENS`, which is why `count_message` iterates its own
    dict's keys but `_count_value` charges a nested one's.
    """
    inner = {"function_name": "search_corpus", "arguments_json": '{"q": "mitosis"}'}
    outer = {"id": "call_a1b2c3d4e5f6", "function": inner}

    with_nested_keys = tokens._count_value(outer)
    values_only = tokens._count_value(outer["id"]) + sum(
        tokens._count_value(value) for value in inner.values()
    )

    assert with_nested_keys - values_only == sum(
        count_text(key) for key in ("id", "function", *inner)
    )


def test_an_uncounted_key_is_skipped_at_every_depth() -> None:
    """`UNCOUNTED_KEYS` is a property of the field's name, not of where it sits: a trace
    nested inside a structure is still text the route drops, so counting it would charge
    the context budget for it however deeply it was buried."""
    trace = "a long trace of thinking " * 200

    counted = tokens._count_value({"function": {"reasoning_content": trace, "arguments": "x"}})

    assert counted == tokens._count_value({"function": {"arguments": "x"}})
    assert counted < tokens._count_value({"function": {"arguments": trace}})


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


# --------------------------------------------- the served model's own tokenizer (§8.7) ---

PROBE: Final = REPOSITORY_ROOT / "eval/reservations/probe/49597848634/report.json"
"""The live billing check: every layout's `prompt_tokens`, and the published tokenizer's count
of the same text."""


def test_text_is_counted_exactly_as_the_published_tokenizer_counts_it() -> None:
    """The probe recorded the published tokenizer's count of every text it sent; the counter
    reproduces each one, in English and in Arabic."""
    rows = json.loads(PROBE.read_text("utf-8"))["tokenizer"]["rows"]
    sent = [row for row in rows if row["language"] == "short" and row["level"] == "none"]
    short = ["Hello!", "مرحبا", "x", "3.14", "Mitosis vs meiosis?", "ما الفرق بين الانقسامين؟"]
    assert [count_text(text) for text in short] == [row["official"] for row in sent]
    assert [count_text(text) + 4 for text in short] == [row["billed"] for row in sent]


@pytest.mark.parametrize(
    ("layout", "level", "billed_framing"),
    [
        ("user", "none", 4),
        ("system+user", "none", 5),
        ("system+user+assistant+user", "none", 9),
        ("user", "high", 30),
    ],
)
def test_the_framing_constants_reproduce_what_the_route_billed(
    layout: str, level: str, billed_framing: int
) -> None:
    """`billed - text` per layout, as the probe measured it, is the counter's framing."""
    measured = json.loads(PROBE.read_text("utf-8"))["tokenizer"]["overheads"]
    assert measured[f"{layout}|{level}"] == [billed_framing]
    roles = {
        "user": ("user",),
        "system+user": ("system", "user"),
        "system+user+assistant+user": ("system", "user", "assistant", "user"),
    }[layout]
    framing = (
        tokens.REQUEST_FRAMING_TOKENS
        + tokens.THINKING_FRAMING_TOKENS[level]
        + sum(tokens.ROLE_FRAMING_TOKENS[role] for role in roles)
    )
    assert framing == billed_framing


def test_a_whole_prompt_is_its_text_plus_its_framing() -> None:
    payload = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hello!"}]
    text = count_text("Be brief.") + count_text("Hello!")
    assert count_prompt(payload, effort="none") == text + 5
    assert count_prompt(payload, effort="high") == text + 5 + 26


def test_a_level_not_yet_known_is_counted_at_the_largest_framing() -> None:
    payload = [{"role": "user", "content": "Hello!"}]
    largest = max(tokens.THINKING_FRAMING_TOKENS.values())
    assert count_prompt(payload, effort=None) == count_prompt(payload, effort="none") + largest


def test_a_long_text_counted_on_a_thread_leaves_the_others_running() -> None:
    """Counting gives up the interpreter's lock, or a worker thread would stop the event loop."""
    count_text("warm")
    counting = threading.Thread(target=count_text, args=("A cell divides in two. " * 40_000,))
    began = time.perf_counter()
    counting.start()
    longest, at = 0.0, began
    while counting.is_alive():
        time.sleep(0.002)
        longest, at = max(longest, time.perf_counter() - at), time.perf_counter()
    assert longest < (at - began) / 2


def test_the_packaged_tokenizer_is_the_published_file() -> None:
    with zipfile.ZipFile(tokens.TOKENIZER_ARCHIVE) as archive:
        payload = archive.read(tokens.TOKENIZER_MEMBER)
    assert hashlib.sha256(payload).hexdigest() == tokens.TOKENIZER_SHA256


def test_a_substituted_tokenizer_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forged = tmp_path / "tokenizer.zip"
    with zipfile.ZipFile(forged, "w") as archive:
        archive.writestr(tokens.TOKENIZER_MEMBER, "{}")
    monkeypatch.setattr(tokens, "TOKENIZER_ARCHIVE", forged)
    tokens._tokenizer.cache_clear()
    try:
        with pytest.raises(TokenizerError):
            count_text("anything")
    finally:
        tokens._tokenizer.cache_clear()


def test_a_missing_tokenizer_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tokens, "TOKENIZER_ARCHIVE", tmp_path / "absent.zip")
    tokens._tokenizer.cache_clear()
    try:
        with pytest.raises(TokenizerError):
            count_text("anything")
    finally:
        tokens._tokenizer.cache_clear()


# ---------------------------------------------------- persistent divergence (F1) ---


@pytest.fixture
def fresh_divergence_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """A window of its own for each test that drives the module-level one.

    `_reconciliation_window` is process state: one test's excursion would otherwise be the
    next one's first turn, and the ordering would decide what the tests mean. Replacing the
    module attribute is the same seam `monkeypatch` is for everywhere else.
    """
    monkeypatch.setattr(tokens, "_reconciliation_window", tokens._DivergenceWindow())


def test_a_window_below_its_minimum_never_alerts(
    fresh_divergence_window: None, caplog: pytest.LogCaptureFixture
) -> None:
    """A run of bad turns at startup is not a trend, and an alert that can fire on a fresh
    process is noise on every deploy."""
    with caplog.at_level(logging.ERROR, logger=tokens.__name__):
        for _ in range(tokens.DIVERGENCE_MINIMUM - 1):
            reconcile(estimated=2000, actual=1000)

    assert "persistently" not in caplog.text


def test_a_persistent_divergence_raises_one_event_per_excursion(
    fresh_divergence_window: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """§8.7's operational alert, and the reason it is a window rather than a per-turn log:
    with the estimator corrected this project's own traffic breaches on about a tenth of
    turns, and a warning on every one of those is a signal nobody reads.

    The event fires on the turn that opens the excursion and not again while it persists, so
    one drift is one Sentry issue rather than one issue per turn.
    """
    with caplog.at_level(logging.ERROR, logger=tokens.__name__):
        for _ in range(tokens.DIVERGENCE_MINIMUM):
            reconcile(estimated=2000, actual=1000)
        assert caplog.text.count("persistently") == 1
        for _ in range(5):
            reconcile(estimated=2000, actual=1000)

    assert caplog.text.count("persistently") == 1


def test_a_breach_rate_like_the_corrected_estimators_own_does_not_alert() -> None:
    """The threshold has to sit above the rate the estimator actually has.

    The post-correction run breaches on 12.0% of English turns and 8.3% of Arabic ones, so a
    window of fifty holds six breaches at the worse of the two — 40% of the shipped ceiling.
    An alert tuned below the estimator's own rate fires on healthy traffic, which is how a
    signal stops being read.

    The shipped constants, not restated numbers: a copy of them here would pass while the
    module moved.
    """
    window = tokens._DivergenceWindow()

    outcomes = [window.record(breached=index % 9 == 3) for index in range(50)]

    assert outcomes == [None] * 50


def test_the_divergence_thresholds_are_stated_numbers() -> None:
    """§8.7 asks for an alert beyond "a small tolerance" and does not fix any of the three
    numbers. They are stated because the arithmetic behind them is: without a pin, a later
    edit can lower the ceiling back under the rate the estimator actually has and the only
    failing test would be an alert nobody was watching for."""
    assert tokens.DIVERGENCE_WINDOW == 50
    assert tokens.DIVERGENCE_MINIMUM == 20
    assert tokens.DIVERGENCE_ALERT_SHARE == 0.30
    assert tokens.DIVERGENCE_MINIMUM < tokens.DIVERGENCE_WINDOW
    assert 0 < tokens.DIVERGENCE_ALERT_SHARE < 1


def test_a_share_the_first_ceiling_caught_does_not_alert() -> None:
    """Twenty-two percent is not a rate anyone wants to call healthy; it is what a healthy
    estimator's own twenty-sample noise reaches often enough to matter, and the ceiling has
    to clear it.

    At 12% true breaches a twenty-sample window reaches five — 25% — on 8.3% of
    evaluations, so the first ceiling this module shipped (0.20) raised a Sentry event on
    roughly one fresh replica in twelve, re-armed at 10%, and did it again. The shipped
    ceiling sees the same sequence and stays quiet, while still catching the uncorrected
    estimator's 31.6% pooled rate.
    """
    breaches = set(range(0, 50, 5)) | {49}
    assert len(breaches) == 11, "22% of the window"

    shipped = tokens._DivergenceWindow()
    assert [shipped.record(breached=index in breaches) for index in range(50)] == [None] * 50

    first_ceiling = tokens._DivergenceWindow(ceiling=0.20)
    assert any(
        first_ceiling.record(breached=index in breaches) is not None for index in range(50)
    ), "the counterfactual must fire, or this test proves nothing about the change"


def test_the_window_survives_concurrent_recording() -> None:
    """`count_text` and `reconcile` are called from worker threads as well as the event
    loop, and iterating a deque while another thread appends raises `RuntimeError`.

    The assertion is what a lock can be checked for from outside: no raised exception, a
    bounded window, and a returned value that is always either silence or the excursion's
    own counts. A missing lock is a race, so this test cannot fail on every run of a
    broken build — it fails on the overlapping ones, which is what a stress test is.
    """
    window = tokens._DivergenceWindow()

    def record_many(breached: bool) -> list[tuple[int, int] | None]:
        return [window.record(breached=breached) for _ in range(400)]

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(record_many, [True, False] * 4))

    assert len(window._breaches) == tokens.DIVERGENCE_WINDOW
    for opened in (opened for outcome in outcomes for opened in outcome):
        if opened is not None:
            breaches, samples = opened
            assert 0 < breaches <= samples <= tokens.DIVERGENCE_WINDOW


def test_the_window_re_arms_after_the_breach_rate_halves() -> None:
    """Without re-arming, one excursion would silence the alert for the life of the process
    and the next, worse drift would be invisible."""
    window = tokens._DivergenceWindow(window=10, minimum=4, ceiling=0.2)

    assert [window.record(breached=True) for _ in range(3)] == [None, None, None]
    assert window.record(breached=True) == (4, 4)
    assert window.record(breached=True) is None
    # Ten clean turns push the breaches out of the window, through the 0.1 re-arm point.
    assert [window.record(breached=False) for _ in range(10)] == [None] * 10
    assert [window.record(breached=True) for _ in range(3)] == [None, None, (3, 10)]


def test_a_sample_with_nothing_to_compare_against_is_not_recorded(
    fresh_divergence_window: None, caplog: pytest.LogCaptureFixture
) -> None:
    """`actual <= 0` says nothing about the estimate. Recording it as a success would dilute
    the window toward never alerting, which is the failure this signal exists to avoid.

    Asserted by behaviour rather than by the window's contents: a run of uncomparable turns
    followed by exactly the minimum number of real breaches must alert on the last one, which
    can only happen if none of the uncomparable turns were counted.
    """
    for _ in range(tokens.DIVERGENCE_MINIMUM * 2):
        reconcile(estimated=100, actual=0)

    with caplog.at_level(logging.ERROR, logger=tokens.__name__):
        for _ in range(tokens.DIVERGENCE_MINIMUM - 1):
            reconcile(estimated=2000, actual=1000)
        assert "persistently" not in caplog.text
        reconcile(estimated=2000, actual=1000)

    assert caplog.text.count("persistently") == 1


def test_a_lone_surrogate_is_counted_rather_than_raised() -> None:
    assert count_text("a\ud800b") == count_text("a�b")
    assert count_text("\U0001f600") == count_text(
        "😀".encode("utf-16", "surrogatepass").decode("utf-16")
    )


FRAMING_PROBE: Final = REPOSITORY_ROOT / "eval/reservations/probe/49605541177/report.json"
"""The follow-up check: every reasoning level, tools offered, and a tool call with its result."""


@pytest.mark.parametrize("level", ["none", "low", "high", "max"])
def test_every_reasoning_level_adds_the_measured_thinking_framing(level: str) -> None:
    framing = json.loads(FRAMING_PROBE.read_text("utf-8"))["tokenizer"]["framing"]
    expected = tokens.REQUEST_FRAMING_TOKENS + tokens.ROLE_FRAMING_TOKENS["user"]
    assert framing[f"user|{level}"] == [expected + tokens.THINKING_FRAMING_TOKENS[level]]


def test_tools_and_a_tool_round_are_counted_as_the_route_billed_them() -> None:
    """The counter reproduces the probe's tool layouts: a declaration offered, and a call with
    its result, at no reasoning; at high it may run two tokens high, never low."""
    from tools.deepseek_probe import FRAMING_TOOL

    report = json.loads(FRAMING_PROBE.read_text("utf-8"))["tokenizer"]
    rows = {(row["layout"], row["level"]): row for row in report["rows"] if "billed" in row}
    question = _wire(Message.user("Mitosis vs meiosis?"))
    offered = rows[("user+tools", "none")]
    assert count_prompt(question, (FRAMING_TOOL,), effort="none") == offered["billed"]
    thinking = rows[("user+tools", "high")]
    assert 0 <= count_prompt(question, (FRAMING_TOOL,), effort="high") - thinking["billed"] <= 2
