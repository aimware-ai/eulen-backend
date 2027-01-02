"""Token accounting for the context budget (§8.1, §8.7).

**The budget is one shared total, not fixed per-layer allocations** (§8.1). Every layer —
system prompt, user-specific prompt, retrieved passages, memory, history — competes for
the same number, and §8.4's priority order decides who loses under pressure. This module
supplies the measurement that competition is settled by; `context.py` supplies the
competition.

**Counted with the served model's own tokenizer.** §8.7 requires budgeting to use "the provider's
own tokenizer semantics". DeepSeek publishes the tokenizer it bills with
(`assets/deepseek_v4_tokenizer.zip`), and a live check settled that it is exact: over every
layout Eulen sends, in English and Arabic, the route's `prompt_tokens` was the tokenizer's count
of the text plus a fixed framing per message and per request
(`eval/reservations/probe/49597848634/report.json`, `tokenizer`). **[DECIDED — founder,
2026-12-15]**, replacing a stand-in encoding that under-counted Arabic by a median of 5.2%.
The framing constants below are that measurement and its follow-up over every reasoning level
and tool layout (`eval/reservations/probe/49605541177/report.json`), which the counter
reproduces exactly or, for a thinking-mode history, one token high.

**The estimate is still reconciled against the provider's returned `usage` block on every
generation** (§8.7): what is exact for text is approximate for tool declarations and tool
calls, whose rendering the route does not publish, and a persistent divergence raises an
operational alert.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import zipfile
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from eulen.inference.wire import IMAGE_TOKENS

if TYPE_CHECKING:
    from tokenizers import Tokenizer

logger = logging.getLogger(__name__)

TOKENIZER_ARCHIVE: Final = Path(__file__).resolve().parent / "assets" / "deepseek_v4_tokenizer.zip"
"""DeepSeek's published tokenizer, committed as DeepSeek ships it
(`assets/deepseek_v4_tokenizer.provenance.md`), so no process ever downloads one."""

TOKENIZER_MEMBER: Final = "deepseek_v4_tokenizer/tokenizer.json"

TOKENIZER_SHA256: Final = "89085f12ef79460ac5f66d1119325ddfc694b4ab209d80bbd81d35f081dc9614"
"""The SHA-256 of `tokenizer.json` as published, verified on every load."""


class TokenizerError(RuntimeError):
    """The packaged tokenizer is missing or is not the file it should be: a deployment defect,
    named at the first count rather than discovered as a wrong budget."""


IMAGE_PART: Final = "image_url"
"""The content-part type an image travels in (`wire.serialise`)."""

UNCOUNTED_KEYS: Final[frozenset[str]] = frozenset({"reasoning_content"})
"""Wire fields the route accepts and provably does not read (§8.1, §8.7, §9.3).

**`reasoning_content` is sent and discarded, and that was measured rather than assumed.**
§9.3 makes round-tripping the trace a wire rule and `wire.py` implements it; what nobody
had established is whether the route *consumes* it. It does not. Two otherwise identical
requests — one carrying 2,801 tokens of `reasoning_content` on an assistant
turn, one carrying none — both return `prompt_tokens: 25`, while the same text moved into
`content` returns 2,826 (`eval/thinking/route_contract.json`). The field is dropped before
the prompt is counted.

**So counting it corrupts the budget it is supposed to protect.** §8.1's budget is one
shared total that §8.4's priority order evicts against, and a phantom several thousand
tokens per reasoning-carrying turn evicts real passages and real history to make room for
text the model never sees — and `ensure_floor_fits` can refuse a turn that would have fit.
The error **grows with the reasoning dial**, which is the one direction that makes it worst
exactly where a student asked for the most thought.

**The round trip stays.** It is §9.3's rule, it costs nothing now that the route's handling
is known, and a provider that starts reading the field later should find Eulen already
sending it. What changes here is only the *estimate*, which must describe what the prompt
costs rather than what the payload contains. `tests/eulen/inference/test_live_provider.py`
pins the provider-side fact so a change in it is a red test rather than a silent regression.
"""

ROLE_FRAMING_TOKENS: Final[Mapping[str, int]] = {
    "system": 1,
    "user": 1,
    "assistant": 3,
    "tool": 3,
}
"""What the route bills around one message beyond its text, by role (measured, 2026-12-15).

A user turn's role marker is one token, and so is a system prompt's separator; an assistant
turn costs its marker, the thinking marker and its end-of-sentence. A tool result is counted at
the assistant's three, the larger of the measured markers, because its own framing is not
published and an estimate must not run low."""

REQUEST_FRAMING_TOKENS: Final = 3
"""What the route bills once per request: the beginning-of-sentence token and the assistant
marker and thinking marker the answer is generated after (measured, 2026-12-15)."""

THINKING_FRAMING_TOKENS: Final[Mapping[str, int]] = {"none": 0, "low": 26, "high": 26, "max": 26}
"""What a reasoning level adds to the request's framing: the thinking instruction the route
places before the answer (measured, 2026-12-15, the same at every level)."""

TOOLS_FRAMING_TOKENS: Final = 240
"""What offering any tools adds beyond the declarations' own text: the tool-use instructions
the route renders once per request (measured, 2026-12-15: one declaration billed 272 tokens,
of which its JSON counts 32)."""

TOOL_CALL_FRAMING_TOKENS: Final = 25
"""What one tool call and the result answering it add beyond their text: the call and output
markers the route renders around them (measured, 2026-12-15). Charged per call, on the
assistant message that makes it."""

RECONCILIATION_TOLERANCE: Final = 0.10
"""How far the estimate may sit from the provider's own count before it is a defect.

Ten percent. Text is counted exactly, so this allows for what is only approximated — an image
counted at its bound, how the route renders a tool — and is narrow enough that a systematic
drift shows up rather than hiding inside it. §8.7 asks for an alert beyond "a small
tolerance" and does not fix the number; what matters is that the comparison happens on
**every** generation, which `chat/turn.py` does, so the alert fires on a trend rather than on
one unusual prompt.
"""


@lru_cache(maxsize=1)
def _tokenizer() -> Tokenizer:
    """The tokenizer, read and verified once per process."""
    from tokenizers import Tokenizer

    try:
        with zipfile.ZipFile(TOKENIZER_ARCHIVE) as archive:
            payload = archive.read(TOKENIZER_MEMBER)
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        raise TokenizerError(
            f"The tokenizer could not be read from {TOKENIZER_ARCHIVE}: {exc}"
        ) from exc
    digest = hashlib.sha256(payload).hexdigest()
    if digest != TOKENIZER_SHA256:
        raise TokenizerError(
            f"The packaged tokenizer has SHA-256 {digest}, not the published {TOKENIZER_SHA256}."
        )
    return Tokenizer.from_str(payload.decode("utf-8"))


def count_text(text: str) -> int:
    """The tokens the route bills for `text`, exactly (§8.7).

    Every consumer reads this function — the context budget (§8.1), every cost bound and
    `corpus_chunks.token_count` — so a chunk's stored cost and the budget that spends it agree.

    **Counted as a batch of one**, because only a batch gives up the interpreter's lock while it
    is counted. `encode` holds it, so a long text counted on a worker thread stopped the event
    loop all the same.
    """
    if not text:
        return 0
    if not text.isascii():
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            # A lone surrogate (a JSON body can decode to one) has no UTF-8 form, and the
            # tokenizer takes only text that has: it is counted as the replacement character.
            text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return len(_tokenizer().encode_batch_fast([text], add_special_tokens=False)[0].ids)


FRAMING_KEYS: Final[frozenset[str]] = frozenset({"role", "tool_call_id", "prefix"})
"""A message's own keys whose values are not rendered as text: the role is its framing
(`ROLE_FRAMING_TOKENS`), and the call id and the prefix flag address and mark the message."""


def count_message(message: dict[str, Any]) -> int:
    """Tokens for one serialized wire message, framing included.

    Its text exactly, and its role's framing (`ROLE_FRAMING_TOKENS`). Counts every string the
    payload carries **except the ones the route discards**: `reasoning_content` is sent and
    dropped, so counting it would charge the budget for text the model never reads — see
    `UNCOUNTED_KEYS` — except on a prefix to continue from, where the route reads it as the
    reasoning the answer was written from (Prefix Completion).

    A tool call's arguments are on the wire and are counted, and so is the structure around
    them: the route renders each call's type, name and arguments between markers of its own,
    so counting the nested keys and values stands in for a rendering it does not publish.
    """
    role = message.get("role")
    total = (
        ROLE_FRAMING_TOKENS.get(role, max(ROLE_FRAMING_TOKENS.values()))
        if isinstance(role, str)
        else max(ROLE_FRAMING_TOKENS.values())
    )
    continued = message.get("prefix") is True
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        total += TOOL_CALL_FRAMING_TOKENS * len(calls)
    for key, value in message.items():
        if key in FRAMING_KEYS or (key in UNCOUNTED_KEYS and not continued):
            continue
        total += _count_value(value)
    return total


def _count_value(value: object) -> int:
    if isinstance(value, str):
        return count_text(value)
    if isinstance(value, dict) and value.get("type") == IMAGE_PART:
        # An image part carries its pixels as a base64 `data:` URL, which is not text the model
        # reads: it is counted at the provider's bound on one image (`wire.IMAGE_TOKENS`).
        return IMAGE_TOKENS
    if isinstance(value, dict):
        return sum(
            count_text(key) + _count_value(item)
            for key, item in value.items()
            if key not in UNCOUNTED_KEYS
        )
    if isinstance(value, list):
        return sum(_count_value(item) for item in value)
    return 0


def count_messages(messages: Sequence[dict[str, Any]]) -> int:
    """Tokens for an assembled payload's messages, without the request's own framing."""
    return sum(count_message(message) for message in messages)


def count_prompt(
    messages: Sequence[dict[str, Any]],
    tools: Sequence[Mapping[str, Any]] = (),
    *,
    effort: str | None,
) -> int:
    """Tokens the route bills for a whole request's prompt: its messages, its tool
    declarations, and the request's own framing at reasoning level `effort`
    (`REQUEST_FRAMING_TOKENS`, `THINKING_FRAMING_TOKENS`). `None` — an estimate made before the
    level is known — and a level not measured are counted at the largest measured framing, so
    an estimate never runs low for want of a measurement."""
    largest = max(THINKING_FRAMING_TOKENS.values())
    thinking = largest if effort is None else THINKING_FRAMING_TOKENS.get(effort, largest)
    offered = TOOLS_FRAMING_TOKENS + count_tools(tools) if tools else 0
    return REQUEST_FRAMING_TOKENS + thinking + count_messages(messages) + offered


def count_tools(tools: Sequence[Mapping[str, Any]]) -> int:
    """Estimated tokens for a request's `tools` declarations (§9.3).

    **The declarations are in the prompt, so they are in the estimate.** A request that
    carries tools sends a JSON Schema for each of them, and the provider counts every one
    of those tokens on every turn that offers the tool — which, with a stable registry, is
    every turn. Estimating the prompt from `messages` alone understated every call by the
    size of its tool array, in the direction that overruns a budget (§8.7).

    Takes the wire shapes (`ToolDefinition.as_wire`, reached through
    `InferenceRequest.tool_payloads`) rather than the declarations, so what is counted is
    what is sent rather than a second rendering of it that could drift.
    """
    return sum(_count_value(dict(tool)) for tool in tools)


DIVERGENCE_WINDOW: Final = 50
"""How many reconciled turns the divergence signal remembers.

§8.7 asks for a *persistent* divergence to raise an alert, and one turn's comparison is not
persistence: a single long prompt with a lot of markup inside it can sit outside tolerance
with nothing wrong. Fifty turns is about a session's worth of generation on a single replica
— long enough that a systematic drift fills it, short enough that it is filled the same day
the drift starts rather than a week later.
"""

DIVERGENCE_MINIMUM: Final = 20
"""The fewest samples a window must hold before its breach rate means anything.

A run of four bad turns at startup is not a trend, and an alert that can fire on the first
dozen turns of a fresh process would be noise every deploy. Twenty is where
`DIVERGENCE_ALERT_SHARE` separates the measured healthy rate (10–12%) from the uncorrected
one on Arabic traffic (57%) without waiting for a window to fill on a quiet replica.
"""

DIVERGENCE_ALERT_SHARE: Final = 0.30
"""The share of a window that must be out of tolerance before the alert is raised.

**Set above the estimator's own breach rate, with room for a fifty-sample window's noise.**
The post-correction run breaches on 12.0% of English turns and 8.3% of Arabic ones — 10.2%
pooled, which is what one process's mixed traffic looks like. Twenty percent — the first
value tried — does not clear that: at a 12% true rate a twenty-sample window reaches five
breaches 8.3% of the time, and because every turn from the minimum onward is evaluated, a
fresh replica raised the alert on roughly one start in twelve, re-armed at 10% (43.5% of
windows) and did it again. That is an alert on healthy traffic, which is how a signal stops
being read.

Thirty percent sits well over three standard errors above the healthy pooled rate at the
full window: at 12% true breaches, a fifty-sample window clears 0.30 on **0.016%** of
evaluations, and a twenty-sample one on 0.67%. It still catches the state this correction
was made between: with the estimator uncorrected the pooled breach rate was 31.6% (57.0% of
Arabic turns, 6.5% of English ones), which clears the ceiling **53%** of the time at fifty
samples and 45% at twenty — and over Arabic traffic alone, 99.99%.
`_DivergenceWindow` re-arms at half the ceiling (0.15), which a healthy full window reaches
on 87% of evaluations and an uncorrected mixed one on 0.4%, so one excursion stays one event.
"""


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """§8.7's comparison of one turn's estimate against the provider's own count."""

    estimated: int
    actual: int

    @property
    def divergence(self) -> float:
        """Signed relative error. Positive means the estimate ran high."""
        if self.actual <= 0:
            return 0.0
        return (self.estimated - self.actual) / self.actual

    @property
    def within_tolerance(self) -> bool:
        return abs(self.divergence) <= RECONCILIATION_TOLERANCE


class _DivergenceWindow:
    """The recent breach history `reconcile` alerts on (§8.7).

    Process-local and bounded, deliberately. §8.7's alert is an operational signal, and this
    backend's decided alerting mechanism is the log level — `analytics/metrics.py` makes the
    same choice for its thresholds and calls it "alerting is the log level". A durable,
    queryable metric would mean a table, a migration and a collector; this needs neither,
    and it is the estimator's own drift (a property of one process's inputs) that it is
    there to catch, not fleet-wide traffic. A replica that drifts logs its own event, and
    Sentry's logging integration turns it into one.

    Thread-safe because `count_text` and `reconcile` are called from worker threads as well
    as the event loop, and iterating a deque while another thread appends to it raises.
    """

    def __init__(
        self,
        *,
        window: int = DIVERGENCE_WINDOW,
        minimum: int = DIVERGENCE_MINIMUM,
        ceiling: float = DIVERGENCE_ALERT_SHARE,
    ) -> None:
        self._breaches: deque[bool] = deque(maxlen=window)
        self._minimum = minimum
        self._ceiling = ceiling
        self._lock = threading.Lock()
        self._alerting = False

    def record(self, *, breached: bool) -> tuple[int, int] | None:
        """Add one turn's outcome. Returns `(breaches, samples)` where an alert opens."""
        with self._lock:
            self._breaches.append(breached)
            samples = len(self._breaches)
            if samples < self._minimum:
                return None
            breaches = sum(self._breaches)
            share = breaches / samples
            if not self._alerting and share > self._ceiling:
                self._alerting = True
                return breaches, samples
            if self._alerting and share <= self._ceiling / 2:
                self._alerting = False
            return None


_reconciliation_window = _DivergenceWindow()


def reconcile(*, estimated: int, actual: int) -> Reconciliation:
    """Compare the assembler's estimate against the provider's `usage` (§8.7).

    Logs one turn's divergence at `warning` beyond tolerance, which is what makes it an
    operational signal rather than a number nobody reads. It never raises: a divergent
    estimate is a measurement problem to investigate, not a reason to fail a turn that has
    already been answered — the student's answer is correct either way, and it is the *next*
    turn's budget that is at risk.

    **A persistent divergence is logged at `error`, which is the alert.** §8.7 asks for one,
    and this project's alerting is the log level (`analytics/metrics.py`): an `error` becomes
    a Sentry event, a `warning` does not. So the per-turn comparison feeds a bounded window,
    and the window raises the `error` once the breach share passes
    `DIVERGENCE_ALERT_SHARE` — above the corrected estimator's own rate, and below the rate
    the uncorrected one had on Arabic traffic (57% of turns outside tolerance).

    A comparison with nothing to compare against (`actual <= 0`) is not recorded: it says
    nothing about the estimate, and counting it as a success would dilute the window.
    """
    result = Reconciliation(estimated=estimated, actual=actual)
    if not result.within_tolerance:
        logger.warning(
            "Context estimate diverged from the provider's own token count",
            extra={
                "estimated_input_tokens": estimated,
                "usage_input_tokens": actual,
                "divergence_ratio": round(result.divergence, 4),
            },
        )
    if actual > 0:
        opened = _reconciliation_window.record(breached=not result.within_tolerance)
        if opened is not None:
            breaches, samples = opened
            logger.error(
                "Context estimate has diverged persistently from the provider's token count",
                extra={
                    "breaches_in_window": breaches,
                    "window_samples": samples,
                    "breach_share": round(breaches / samples, 4),
                    "tolerance": RECONCILIATION_TOLERANCE,
                    "estimated_input_tokens": estimated,
                    "usage_input_tokens": actual,
                    "divergence_ratio": round(result.divergence, 4),
                },
            )
    return result
