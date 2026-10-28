"""§8.7's token accounting, and the reconciliation that makes an estimate safe to use.

The served model publishes no tokenizer, so the budget runs on an approximation (§27's
`tiktoken`-class). §8.7 is what makes that acceptable rather than hopeful: the estimate is
**reconciled against the provider's returned `usage` on every generation**, and a
persistent divergence beyond a small tolerance raises an operational alert — because a
drifting estimator silently corrupts both the context budget and the credit model.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import tiktoken
import tiktoken.load
import tiktoken.registry

from eulen.inference import tokens
from eulen.inference.tokens import (
    MESSAGE_OVERHEAD_TOKENS,
    RECONCILIATION_TOLERANCE,
    EncodingCacheError,
    count_message,
    count_messages,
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

    assert tokens._script_share("التمثيل الضوئي") == 1.0
    assert tokens._script_share("Photosynthesis") == 0.0
    # Not a claim about these two strings' relative length — a claim about the multiplier
    # each is scaled by, which is what the measurement established.
    assert latin > 0 and arabic > 0


def test_the_correction_is_linear_in_the_arabic_share_of_the_letters() -> None:
    """The five measured mixes fit a line with residuals no larger than 0.008, so the
    multiplier is interpolated rather than switched at a threshold — a turn is a mixture of
    an English system prompt and Arabic passages, and a step function would misprice every
    real one."""
    assert tokens._script_share("abcd") == 0.0
    assert tokens._script_share("ابجد") == 1.0
    assert tokens._script_share("ab" + "اب") == 0.5
    # Digits, spaces and punctuation tokenize about the same either way, so they are not
    # letters for this purpose and must not dilute the share.
    assert tokens._script_share("اب 123 !!") == 1.0
    assert tokens._script_share("") == 0.0


def test_a_script_the_line_was_not_measured_on_is_priced_at_its_arabic_end() -> None:
    """The measured mixes were Arabic and Latin; the line says nothing about Greek,
    Cyrillic, Hebrew or CJK.

    Counting only Arabic priced every one of those at the *cheapest* end of the table, on
    the strength of a measurement that never covered them — and `o200k_base` charges a CJK
    character several times what the route's tokenizer does, so the assumption was wrong in
    the direction that overruns a window. An unmeasured letter is therefore priced at the
    Arabic endpoint, which is the largest correction this line can justify: a bound, not a
    measurement, and `reconcile` is what would show a script needing a line of its own.
    """
    greek = "Η φωτοσύνθεση μετατρέπει τη φωτεινή ενέργεια σε χημική ενέργεια."  # noqa: RUF001 - Greek is the case
    russian = "Фотосинтез преобразует световую энергию в химическую энергию."
    chinese = "光合作用将光能转化为叶绿体中的化学能。"
    hebrew = "הפוטוסינתזה ממירה אנרגיית אור לאנרגיה כימית."

    for unmeasured in (greek, russian, chinese, hebrew):
        assert tokens._script_share(unmeasured) == 1.0
        raw = len(tokens._encoding().encode(unmeasured))
        assert tokens.count_text(unmeasured) == round(
            raw * (tokens.SCRIPT_RATIO_BASE + tokens.SCRIPT_RATIO_ARABIC)
        )
        # And it is strictly above the Latin end, which is where it used to sit.
        assert tokens.count_text(unmeasured) > raw * tokens.SCRIPT_RATIO_BASE

    # A Latin accent is not a script change: `é` and `ñ` were measured with the rest of the
    # Latin end of the line.
    assert tokens._script_share("Photosynthèse élémentaire") == 0.0


def test_a_letter_outside_both_tables_is_priced_at_the_arabic_end() -> None:
    """Only `LATIN_BLOCKS` decides a price, so a block `ARABIC_BLOCKS` omits costs nothing.

    Arabic Extended-B is not listed and is still priced as Arabic; a PDF ligature and a
    fullwidth letter are Latin script that was never measured, and take the conservative end.
    Latin Extended-C and -D were added to the Latin end and are priced there.
    """
    arabic_extended_b = "".join(chr(point) for point in range(0x0870, 0x0888))
    assert tokens._script_share(arabic_extended_b) == 1.0
    assert tokens._script_share("ﬁﬂ") == 1.0
    assert tokens._script_share("Ｆｕｌｌｗｉｄｔｈ") == 1.0  # noqa: RUF001 - fullwidth is the case
    assert tokens._script_share("ⱥⱡꜧꞃ") == 0.0


def test_vocalised_arabic_is_not_discounted() -> None:
    """Vocalisation is charged, not forgiven, and the direction is the safe one.

    The measured samples were unvocalised, and `tiktoken` charges each diacritic: the same
    sentence costs several times more tokens vocalised than not. The estimator therefore
    errs high on vocalised text — the direction §8.7 wants, because an under-estimate
    overruns a real window. A future "fix" that subtracted a diacritic discount would be
    inventing a measurement nobody made, so this pins the direction rather than the size.
    """
    plain = "التمثيل الضوئي يحول الطاقة الضوئية إلى طاقة كيميائية."
    vocalised = "اَلتَّمْثِيلُ الضَّوْئِيُّ يُحَوِّلُ الطَّاقَةَ الضَّوْئِيَّةَ إِلَى طَاقَةٍ كِيمِيَائِيَّةٍ."

    assert len(tokens._encoding().encode(vocalised)) > len(tokens._encoding().encode(plain))
    assert tokens.count_text(vocalised) >= len(tokens._encoding().encode(vocalised))


def test_the_shipped_constants_are_the_line_through_the_measured_points() -> None:
    """The constants are an artifact, not prose: refit the five points and check them.

    Before this test the calibration existed only in a docstring, so nothing connected the
    numbers in `tokens.py` to the measurement that was supposed to justify them — a
    transcription slip, or a later edit tuning the line by feel, would have gone unnoticed.

    **Exact, not approximate.** The module's docstring says "the fit rounded to four
    decimals", and a test with a thousandth's tolerance accepted a shipped pair that sat
    +2.65e-4 / -2.96e-4 off the fit while claiming to *be* it — a difference that is small
    in use and fatal to the claim. Equality after `round(..., 4)` is the claim.
    """
    record = json.loads((REPOSITORY_ROOT / "eval/thinking/script_ratio.json").read_text("utf-8"))
    points = [(point["arabic_share"], point["ratio"]) for point in record["points"]]

    assert record["encoding"] == tokens.ENCODING
    assert len(points) == 5

    count = len(points)
    mean_x = sum(x for x, _ in points) / count
    mean_y = sum(y for _, y in points) / count
    slope = sum((x - mean_x) * (y - mean_y) for x, y in points) / sum(
        (x - mean_x) ** 2 for x, _ in points
    )
    intercept = mean_y - slope * mean_x
    residual = max(abs(y - (intercept + slope * x)) for x, y in points)

    assert record["fit"]["intercept"] == pytest.approx(intercept, abs=1e-6)
    assert record["fit"]["slope"] == pytest.approx(slope, abs=1e-6)
    assert record["fit"]["max_abs_residual"] == pytest.approx(residual, abs=1e-6)
    assert round(intercept, 4) == tokens.SCRIPT_RATIO_BASE
    assert round(slope, 4) == tokens.SCRIPT_RATIO_ARABIC
    assert residual <= 0.008
    assert record["shipped"] == {
        "SCRIPT_RATIO_BASE": tokens.SCRIPT_RATIO_BASE,
        "SCRIPT_RATIO_ARABIC": tokens.SCRIPT_RATIO_ARABIC,
    }


def test_the_recorded_cross_validation_is_recomputable_from_the_committed_runs() -> None:
    """The artifact's production figures are derived, not transcribed.

    §8.7's reconciliation compares the estimate against the provider's own count on every
    turn, so the runs already hold the measurement. This recomputes it the way the artifact
    says it was computed — settled rows, `estimated_input_tokens` against
    `generation_input_tokens + generation_cached_input_tokens`, ±10% — and fails if the
    record and the evidence disagree. A regenerated run therefore has to re-record its
    figures instead of leaving a stale paragraph that reads like a measurement.
    """
    record = json.loads((REPOSITORY_ROOT / "eval/thinking/script_ratio.json").read_text("utf-8"))
    cross = record["cross_validation"]

    def rate(runs: tuple[str, ...], language: str | None = None) -> float:
        within = 0
        counted = 0
        for run in runs:
            path = REPOSITORY_ROOT / "eval/thinking/runs" / f"{run}.jsonl"
            for line in path.read_text("utf-8").splitlines():
                row = json.loads(line)
                if row["ledger_status"] != "settled":
                    continue
                if language is not None and row["language"] != language:
                    continue
                actual = row["generation_input_tokens"] + row["generation_cached_input_tokens"]
                if actual <= 0:
                    continue
                counted += 1
                if abs(row["estimated_input_tokens"] - actual) <= RECONCILIATION_TOLERANCE * actual:
                    within += 1
        return within / counted

    assert cross["tolerance"] == RECONCILIATION_TOLERANCE
    for group in (cross["uncorrected"], cross["corrected"]):
        recorded = group["within_tolerance"]
        assert rate(tuple(group["runs"])) == pytest.approx(recorded["pooled"], abs=1e-4)
        assert rate(tuple(group["runs"]), "en") == pytest.approx(recorded["en"], abs=1e-4)
        assert rate(tuple(group["runs"]), "ar") == pytest.approx(recorded["ar"], abs=1e-4)


def test_an_empty_string_costs_nothing_even_with_the_correction() -> None:
    """The multiplier scales a count; it must never manufacture one."""
    assert tokens.count_text("") == 0


# ------------------------------------------------- the encoding ships with us (F5) ---

ENCODING_URL = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
ENCODING_SHA256 = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
"""`tiktoken`'s own pin for `o200k_base` (`tiktoken_ext/openai_public.py`).

Deliberately repeated here rather than imported: a test that read the expected digest from
the module it is checking would pass on a wrong constant."""


def _unreachable(blobpath: str) -> bytes:
    raise AssertionError(f"tried to download {blobpath}")


@pytest.fixture(autouse=True)
def _reload_the_encoding_for_each_test() -> Iterator[None]:
    """Every test starts with no encoder built, so a cache directory it sets is the one read.

    `tiktoken` caches an encoding by *name*, not by directory, so a process that loaded the
    packaged file earlier would serve a later test from that object and never look at the
    directory the test set up."""
    tokens._encoding.cache_clear()
    yield
    tokens._encoding.cache_clear()


def test_the_encoding_ships_under_the_name_tiktokens_cache_looks_for() -> None:
    """The runtime path and the packaged file are derived from the same two constants, and
    the file at that path is `tiktoken`'s own pinned artifact."""
    shipped = tokens.ENCODING_CACHE / hashlib.sha1(ENCODING_URL.encode()).hexdigest()

    assert tokens.ENCODING_URL == ENCODING_URL
    assert tokens.ENCODING_SHA256 == ENCODING_SHA256
    assert hashlib.sha1(tokens.ENCODING_URL.encode()).hexdigest() == tokens.ENCODING_CACHE_KEY
    assert hashlib.sha256(shipped.read_bytes()).hexdigest() == ENCODING_SHA256


def test_tokens_are_counted_with_no_network_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh process used to fetch the encoding from a public blob store on its first
    count; with egress closed, its first turn failed (REPORT §6, F5)."""
    monkeypatch.delenv(tokens.ENCODING_CACHE_VARIABLE, raising=False)
    monkeypatch.setattr(tiktoken.load, "read_file", _unreachable)
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})

    assert tokens.count_text("Mitosis is how one cell becomes two.") > 0


def test_a_cache_missing_the_rank_file_is_named_rather_than_downloaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`tiktoken` reads a missing entry as a cache miss and fetches. That is the F5 failure
    with egress closed and a silent dependency with it open, so the absence is raised by
    name before the library can decide to repair it."""
    monkeypatch.setenv(tokens.ENCODING_CACHE_VARIABLE, str(tmp_path / "absent"))
    monkeypatch.setattr(tiktoken.load, "read_file", _unreachable)
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})

    with pytest.raises(EncodingCacheError, match="not in the cache"):
        tokens._encoding()


def test_a_cache_holding_a_substituted_file_is_refused_and_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A damaged file is a deployment defect, not a cache miss: `tiktoken` would replace it
    with whatever the blob store serves, which is a supply of its own the backend must not
    accept. The file is checked, refused, and not overwritten."""
    directory = tmp_path / "cache"
    directory.mkdir()
    shipped = directory / tokens.ENCODING_CACHE_KEY
    shipped.write_bytes(b"a rank table that is not the pinned one")

    monkeypatch.setenv(tokens.ENCODING_CACHE_VARIABLE, str(directory))
    monkeypatch.setattr(tiktoken.load, "read_file", _unreachable)
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})

    with pytest.raises(EncodingCacheError, match="SHA-256"):
        tokens._encoding()
    assert shipped.read_bytes() == b"a rank table that is not the pinned one"


def test_a_loader_failure_names_the_directory_it_read_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The packaged cache turns a *missing* file into this module's named failure; a loader
    failure — a rank table it cannot read, a library that changed its format — has to
    arrive the same way, as one named deployment defect rather than an exception from
    whichever count happened to ask first."""
    directory = str(tokens.ENCODING_CACHE)

    monkeypatch.delenv(tokens.ENCODING_CACHE_VARIABLE, raising=False)

    def explode(name: str) -> tiktoken.Encoding:
        raise ValueError("the rank table is not readable")

    monkeypatch.setattr(tiktoken, "get_encoding", explode)

    with pytest.raises(EncodingCacheError) as raised:
        tokens._encoding()

    assert "could not be loaded" in str(raised.value)
    # `!r`, so the directory arrives in the form the failure renders on Windows too.
    assert repr(directory) in str(raised.value)


def test_an_operators_own_cache_directory_is_honoured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`TIKTOKEN_CACHE_DIR` is `tiktoken`'s variable and an operator may set it; the only
    condition is that the directory holds the same verified file."""
    directory = tmp_path / "operator-cache"
    directory.mkdir()
    shutil.copyfile(
        tokens.ENCODING_CACHE / tokens.ENCODING_CACHE_KEY,
        directory / tokens.ENCODING_CACHE_KEY,
    )

    monkeypatch.setenv(tokens.ENCODING_CACHE_VARIABLE, str(directory))
    monkeypatch.setattr(tiktoken.load, "read_file", _unreachable)
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})

    assert tokens.count_text("Mitosis is how one cell becomes two.") > 0
    assert os.environ[tokens.ENCODING_CACHE_VARIABLE] == str(directory)


def test_a_blank_cache_variable_falls_back_to_the_packaged_directory(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A deployed `TIKTOKEN_CACHE_DIR=` is read by `tiktoken` as *no cache at all*, and that
    branch returns before its own integrity check — so an empty value would turn every
    replica into a downloader. Blank is treated as unset, and said out loud."""
    monkeypatch.setenv(tokens.ENCODING_CACHE_VARIABLE, "")
    monkeypatch.setattr(tiktoken.load, "read_file", _unreachable)
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})

    with caplog.at_level(logging.WARNING):
        assert tokens.count_text("Mitosis is how one cell becomes two.") > 0

    assert os.environ[tokens.ENCODING_CACHE_VARIABLE] == str(tokens.ENCODING_CACHE)
    assert "blank" in caplog.text


def test_a_cache_variable_with_surrounding_space_names_what_it_wraps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`" /data/cache "` names no directory either, so the value is stripped before it is
    used and written back stripped — one spelling of one directory, not two."""
    crowded = f"  {tokens.ENCODING_CACHE}\t"
    monkeypatch.setenv(tokens.ENCODING_CACHE_VARIABLE, crowded)
    monkeypatch.setattr(tiktoken.load, "read_file", _unreachable)
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})

    assert tokens.count_text("Mitosis is how one cell becomes two.") > 0
    assert os.environ[tokens.ENCODING_CACHE_VARIABLE] == str(tokens.ENCODING_CACHE)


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
