"""Token accounting for the context budget (§8.1, §8.7).

**The budget is one shared total, not fixed per-layer allocations** (§8.1). Every layer —
system prompt, user-specific prompt, retrieved passages, memory, history — competes for
the same number, and §8.4's priority order decides who loses under pressure. This module
supplies the measurement that competition is settled by; `context.py` supplies the
competition.

**The estimate is an estimate, and the architecture says so.** §8.7 requires budgeting to
use "the provider's own tokenizer semantics" and the estimate to be **reconciled against
the provider's returned `usage` block on every generation**, with a persistent divergence
beyond a small tolerance raising an operational alert — because a drifting estimator
silently corrupts both the context budget and the credit model. §27's `tiktoken`-class
tokenizer is what estimates, and the reconciliation is what makes relying on it safe rather
than hopeful. The served model's provider has since published its tokenizer; run offline
against it, this estimate under-counts Arabic text by a median of 5.2% and over-counts English
by 3.9% (`eval/launch/deepseek_api_contract.json`, `tokenizer`), and whether to count with it
instead is a decision that has not been taken.

**Estimates round up, never down.** A budget built on an underestimate overruns the real
window, and the failure lands on the provider as a rejected request after the reservation
has already been taken. Overestimating costs a little unused headroom; underestimating
costs a turn.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

import tiktoken

from config import default_third_party_variable

logger = logging.getLogger(__name__)

ENCODING: Final = "o200k_base"
"""The `tiktoken` encoding used to estimate.

Not the served model's own tokenizer — this is the closest widely-available modern encoding,
chosen before that tokenizer was published (see the module docstring), and §8.7's
reconciliation against the provider's real
counts is what turns "closest available" into a controlled approximation rather than an
assumption. `RECONCILIATION_TOLERANCE` below is where the control lives.
"""

ENCODING_URL: Final = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
"""Where `tiktoken` would fetch this encoding's rank file from, if it ever fetched it."""

ENCODING_SHA256: Final = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
"""The SHA-256 `tiktoken` pins for that file, and the one this module verifies against.

The library checks the same digest on every cache hit, so a mismatch here would be caught
one layer down anyway; checking it first is what makes the failure *this* module's, named
and raised before any code that could reach the network runs (`_verify_cache`)."""

ENCODING_CACHE_KEY: Final = hashlib.sha1(ENCODING_URL.encode()).hexdigest()
"""The filename `tiktoken` gives the rank file in its cache: the SHA-1 of its URL."""

ENCODING_CACHE: Final = Path(__file__).resolve().parent / "tokenizer_cache"
"""Where the encoding's rank file ships, so no process ever downloads it.

`tiktoken` fetches an encoding from a public blob store the first time a process counts
tokens, and the backend counts tokens on its first turn — so a fresh replica that could not
reach that host failed the turn (`eval/launch/capacity_sim/REPORT.md` §6, F5). The file is
committed here under the name `tiktoken`'s own cache gives it, the SHA-1 of its source URL,
and `tiktoken` checks it against the encoding's pinned SHA-256 on every load
(`tests/eulen/inference/test_tokens.py`). An operator's own `TIKTOKEN_CACHE_DIR` still wins,
and it must contain the same verified file: `_verify_cache` refuses anything else rather
than letting `tiktoken` repair it from the network."""

ENCODING_CACHE_VARIABLE: Final = "TIKTOKEN_CACHE_DIR"
"""`tiktoken`'s documented cache-directory variable."""


class EncodingCacheError(RuntimeError):
    """The encoding's rank file is absent from the cache or is not the file it should be.

    **A named failure rather than a silent repair.** `tiktoken` treats a missing or corrupt
    cache entry as a cache miss and re-downloads it, which is the F5 failure this module's
    packaged cache exists to prevent: a replica that cannot reach the blob store would fail
    mid-turn, and one that can would have quietly depended on it. Raising here makes a
    missing, truncated or replaced file a deployment defect that names itself at the first
    count, instead of a network call nobody asked for.
    """


UNCOUNTED_KEYS: Final[frozenset[str]] = frozenset({"reasoning_content"})
"""Wire fields the route accepts and provably does not read (§8.1, §8.7, §9.3).

**`reasoning_content` is sent and discarded, and that was measured rather than assumed.**
§9.3 makes round-tripping the trace a wire rule and `wire.py` implements it; what nobody
had established is whether the route *consumes* it. It does not. Two otherwise identical
requests — one carrying 2,801 `tiktoken` tokens of `reasoning_content` on an assistant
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

MESSAGE_OVERHEAD_TOKENS: Final = 4
"""Per-message framing the provider's own counting includes and a naive sum does not.

Every chat message costs more than its text: the role, the delimiters the serving stack
puts around it. Four is the long-standing figure for OpenAI-shaped chat encodings and it
errs high for short messages, which is the direction §8.7 wants an estimate to err in.
"""

RECONCILIATION_TOLERANCE: Final = 0.10
"""How far the estimate may sit from the provider's own count before it is a defect.

Ten percent. Wide enough to absorb a tokenizer that is not the model's own — the whole
reason this figure exists — and narrow enough that a systematic drift shows up rather
than hiding inside it. §8.7 asks for an alert beyond "a small tolerance" and does not fix
the number; what matters is that the comparison happens on **every** generation, which
`chat/turn.py` does, so the alert fires on a trend rather than on one unusual prompt.
"""


@lru_cache(maxsize=1)
def _encoding() -> tiktoken.Encoding:
    """The encoder, built once per process.

    `tiktoken` builds a rank table on first use, which is expensive enough that doing it
    per turn would be measurable on the busiest path in the product. It reads the ranks from
    `ENCODING_CACHE` unless the process was pointed elsewhere, and the file it will read is
    verified before the library sees it.
    """
    directory = default_third_party_variable(ENCODING_CACHE_VARIABLE, str(ENCODING_CACHE))
    _verify_cache(directory)
    try:
        return tiktoken.get_encoding(ENCODING)
    except Exception as exc:  # any load failure is the same deployment defect
        raise EncodingCacheError(
            f"The {ENCODING} encoding could not be loaded from {directory!r}: {exc}"
        ) from exc


def _verify_cache(directory: str) -> None:
    """Check the rank file `tiktoken` is about to read, before it can decide to repair it.

    `tiktoken` verifies the file's SHA-256 on a cache *hit* and silently re-downloads on a
    miss or a mismatch. That ordering is right for a library and wrong for this backend: a
    missing file would become a network fetch on the first turn of a fresh replica, which is
    F5, and an altered file would be replaced rather than reported. Verifying first turns
    both into one explicit failure at the point the estimate is first asked for.

    The digest is the library's own pin, so a file this function accepts is one `tiktoken`
    would also accept; nothing is loosened, only checked earlier.
    """
    path = Path(directory) / ENCODING_CACHE_KEY
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise EncodingCacheError(
            f"The {ENCODING} encoding is not in the cache at {str(path)!r}: {exc}. "
            "A replica must ship the rank file; it never downloads one."
        ) from exc
    digest = hashlib.sha256(payload).hexdigest()
    if digest != ENCODING_SHA256:
        raise EncodingCacheError(
            f"The {ENCODING} encoding at {str(path)!r} has SHA-256 {digest}, "
            f"not the pinned {ENCODING_SHA256}. A damaged or substituted file is a "
            "deployment defect, and fetching a replacement is not this backend's repair path."
        )


LATIN_BLOCKS: Final[tuple[tuple[int, int], ...]] = (
    (0x0041, 0x005A),  # Basic Latin capitals
    (0x0061, 0x007A),  # Basic Latin small letters
    (0x00C0, 0x024F),  # Latin-1 Supplement and Latin Extended-A/B
    (0x1E00, 0x1EFF),  # Latin Extended Additional
    (0x2C60, 0x2C7F),  # Latin Extended-C
    (0xA720, 0xA7FF),  # Latin Extended-D
)
"""The code-point ranges `_script_share` counts as Latin script.

An accent is not a script change: `é` and `ñ` sit inside these ranges and are priced at the
Latin end of the line, which is where they were measured. A character that is a letter and
is in neither these ranges nor `ARABIC_BLOCKS` is treated as **unmeasured**, and priced at
the Arabic endpoint — see `_script_share`."""

ARABIC_BLOCKS: Final[tuple[tuple[int, int], ...]] = (
    (0x0600, 0x06FF),  # Arabic
    (0x0750, 0x077F),  # Arabic Supplement
    (0x08A0, 0x08FF),  # Arabic Extended-A
    (0xFB50, 0xFDFF),  # Arabic Presentation Forms-A
    (0xFE70, 0xFEFF),  # Arabic Presentation Forms-B
)
"""The code-point ranges `_script_share` counts as Arabic script.

**Deliberately not the same table as `knowledge.external.language`'s, and not a defect.**
That module *detects* a script; this one *prices* one, and only `LATIN_BLOCKS` decides a
price here: a letter outside it is priced at the Arabic end whether or not it is listed
above. So the Arabic Extended-B block (`U+0870`–`U+089F`), which the detector lists and this
table does not, is priced exactly as it would be if it were added — verified over every
letter Unicode 15.1 defines, where swapping in the detector's Arabic table moves the price of
none. Conversely `LATIN_BLOCKS` holds Latin Extended-C and -D, which the detector leaves out;
each table's gaps fall on its own safe side (here an over-count, there an abstention that
keeps the declared label). `tests/eulen/knowledge/external/test_language.py` pins the two
relations that make the difference harmless: whatever the detector reads as Arabic is priced
at the Arabic end, and whatever it reads as Latin at the Latin end."""

SCRIPT_RATIO_BASE: Final = 1.0191
SCRIPT_RATIO_ARABIC: Final = 0.0946
"""How far `tiktoken` sits from the route's own tokenizer, as a function of script.

**`o200k_base` is a stand-in for a vocabulary Eulen does not have, and the size of the
error depends on the language being counted** — which is why one constant cannot serve both
(§22.1, and the founder decision of 2026-09-22 that language is a legitimate technical
dimension rather than something to normalise away).

Measured against the live route: the same passage rendered at five Arabic/Latin mixes and
sent with `max_tokens: 1`, comparing `tiktoken` against the returned `prompt_tokens`. The
ratio is linear in the Arabic share of the text's letters —

    share 0.00 -> 1.0113    share 0.47 -> 1.0706    share 1.00 -> 1.1065
    share 0.23 -> 1.0447    share 0.72 -> 1.0915

— and the least-squares line through those five points is the pair above, rounded to four
decimals, with residuals no larger than 0.008. The five points, the fit and the
cross-validation below are recorded in `eval/thinking/script_ratio.json`, and
`tests/eulen/inference/test_tokens.py` refits the points and fails unless each constant is
that fit rounded to four decimals — the constants exist as an artifact rather than as prose
a reader has to trust.

**Cross-validated against production runs rather than only against the probe.** §8.7's
reconciliation compares the estimate against the provider's own count on every turn, so the
estimate's quality is measurable from the runs themselves. Over the two runs made before
this correction (766 settled turns in `primary` and `holdout`), the uncorrected estimate sat
within ±10% on 93.5% of English turns but only **43.0%** of Arabic ones — the same under-count
from the other direction, and an operational signal that fired on a third of all turns is one
nobody reads. The first run made after it (`layout-ab`, 216 settled turns) sits at 88.0% of
English turns and **91.7%** of Arabic ones.

**Under-counting Arabic was the unsafe direction**, which is why this is a correction and
not a refinement. §8.4 truncates region B against this estimate, so an 11% under-count
packed 11% more context than it believed into every Arabic turn — the failure mode is
exceeding the real window, and it fell on one language only.
"""


def _script_share(text: str) -> float:
    """The fraction of `text`'s letters whose script is priced at the Arabic endpoint.

    Letters rather than all characters, because digits, spaces and punctuation tokenize
    about the same either way and counting them would dilute the signal with whatever
    proportion of markup a passage happens to carry.

    A property of the string, deliberately, rather than of the student's language setting:
    a turn is a mixture — an English system prompt above Arabic passages — and the mixture
    is what the route tokenizes. Reading the setting would also get a student asking in
    Arabic under an English preference exactly wrong.

    **Scripts the line was not measured on are priced at its Arabic end, not its Latin one.**
    The five measured mixes were Arabic and Latin, so the line says nothing about Greek,
    Cyrillic, Hebrew or CJK — and pricing those at the Latin end, which is what counting
    only Arabic did, assumes the cheapest error in the table applies to a script nobody
    measured. `o200k_base` charges a CJK character several times what the route's tokenizer
    does, so that assumption is wrong in the unsafe direction. Pricing every unmeasured
    letter at the Arabic endpoint is the **conservative bound the measurement supports**: it
    is the largest correction this line can justify, and it is a bound rather than a
    measurement, which is why `reconcile` is what would eventually show a script that needs
    a line of its own.

    **Vocalised Arabic is over-counted, and deliberately not corrected.** The measured
    samples were unvocalised, and `tiktoken` charges each diacritic as its own tokens (a
    probe string of 45 Arabic letters costs 24 tokens unvocalised and 59 vocalised), so a
    fully vocalised passage is estimated high. That is the safe direction for a budget
    (§8.7: an under-estimate overruns a real window), and inventing a discount nobody
    measured would be the unsafe one. `tests/eulen/inference/test_tokens.py` pins the
    direction so a later "fix" cannot quietly reverse it.

    **Each distinct character is classified once** (`Counter` tallies them in C), so the cost
    follows the text's alphabet rather than its length: a two-million-character paste was
    3.7 seconds of per-character Python, and is now one C pass and a loop over its alphabet.
    """
    if text.isascii():
        return 0.0
    letters = 0
    priced = 0
    for character, occurrences in Counter(text).items():
        if not character.isalpha():
            continue
        letters += occurrences
        point = ord(character)
        if _within(point, ARABIC_BLOCKS) or not _within(point, LATIN_BLOCKS):
            priced += occurrences
    if not letters:
        return 0.0
    return priced / letters


def _within(point: int, blocks: tuple[tuple[int, int], ...]) -> bool:
    return any(low <= point <= high for low, high in blocks)


def count_text(text: str) -> int:
    """Estimated tokens for one string, corrected for script (§8.7).

    The raw `tiktoken` count scaled by `SCRIPT_RATIO_BASE + share x SCRIPT_RATIO_ARABIC`,
    which is what turns "closest available encoding" into the controlled approximation this
    module's docstring claims. Applied here rather than at a call site so that every
    consumer gets the same number: the context budget (§8.1) and `corpus_chunks.token_count`
    both read this function, and a correction applied to one of them would make a chunk's
    stored cost disagree with the budget that spends it.
    """
    if not text:
        return 0
    raw = len(_encoding().encode(text, disallowed_special=()))
    return round(raw * (SCRIPT_RATIO_BASE + _script_share(text) * SCRIPT_RATIO_ARABIC))


def count_message(message: dict[str, Any]) -> int:
    """Estimated tokens for one serialized wire message, framing included.

    Counts every string the payload carries **except the ones the route discards**. A tool
    call's arguments are on the wire and are counted, because Phase 7 makes them large and
    a budget that ignored them would understate the threads that use tools most.
    `reasoning_content` is sent and dropped, so counting it would charge the budget for
    text the model never reads — see `UNCOUNTED_KEYS`.

    Keyed exclusion rather than a type check, so what is skipped is a named, reviewable
    list with a measurement behind each entry instead of a rule somebody has to infer.

    **A message's own keys are covered by `MESSAGE_OVERHEAD_TOKENS`; a nested dict's keys
    are counted.** The per-message overhead is the four-token allowance for the framing the
    provider puts around a message, and `role`/`content` are part of that framing. A tool
    call is not: its `id`, `type` and `function` structure is re-rendered for every call, and
    the per-message allowance does not grow with the number of calls — so counting only
    string *values* charged a transcript of forty calls the same framing as one, which is
    the under-count `_count_value` below now closes.
    """
    total = MESSAGE_OVERHEAD_TOKENS
    for key, value in message.items():
        if key in UNCOUNTED_KEYS:
            continue
        total += _count_value(value)
    return total


def _count_value(value: object) -> int:
    if isinstance(value, str):
        return count_text(value)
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
    """Estimated tokens for a whole assembled payload."""
    return sum(count_message(message) for message in messages)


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
