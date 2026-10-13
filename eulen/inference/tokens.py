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
silently corrupts both the context budget and the credit model. There is no published
tokenizer for the served model, so §27's `tiktoken`-class tokenizer is what estimates,
and the reconciliation is what makes relying on it safe rather than hopeful.

**Estimates round up, never down.** A budget built on an underestimate overruns the real
window, and the failure lands on the provider as a rejected request after the reservation
has already been taken. Overestimating costs a little unused headroom; underestimating
costs a turn.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

import tiktoken

from config import default_third_party_variable

logger = logging.getLogger(__name__)

ENCODING: Final = "o200k_base"
"""The `tiktoken` encoding used to estimate.

Not the served model's own tokenizer, which is not published — this is the closest
widely-available modern encoding, and §8.7's reconciliation against the provider's real
counts is what turns "closest available" into a controlled approximation rather than an
assumption. `RECONCILIATION_TOLERANCE` below is where the control lives.
"""

ENCODING_CACHE: Final = Path(__file__).resolve().parent / "tokenizer_cache"
"""Where the encoding's rank file ships, so no process ever downloads it.

`tiktoken` fetches an encoding from a public blob store the first time a process counts
tokens, and the backend counts tokens on its first turn — so a fresh replica that could not
reach that host failed the turn (`eval/launch/capacity_sim/REPORT.md` §6, F5). The file is
committed here under the name `tiktoken`'s own cache gives it, the SHA-1 of its source URL,
and `tiktoken` checks it against the encoding's pinned SHA-256 on every load
(`tests/eulen/inference/test_tokens.py`). An operator's own `TIKTOKEN_CACHE_DIR` still wins."""

ENCODING_CACHE_VARIABLE: Final = "TIKTOKEN_CACHE_DIR"
"""`tiktoken`'s documented cache-directory variable."""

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
    `ENCODING_CACHE` unless the process was pointed elsewhere.
    """
    default_third_party_variable(ENCODING_CACHE_VARIABLE, str(ENCODING_CACHE))
    return tiktoken.get_encoding(ENCODING)


ARABIC_BLOCKS: Final[tuple[tuple[int, int], ...]] = (
    (0x0600, 0x06FF),  # Arabic
    (0x0750, 0x077F),  # Arabic Supplement
    (0x08A0, 0x08FF),  # Arabic Extended-A
    (0xFB50, 0xFDFF),  # Arabic Presentation Forms-A
    (0xFE70, 0xFEFF),  # Arabic Presentation Forms-B
)
"""The code-point ranges `_arabic_share` counts as Arabic script."""

SCRIPT_RATIO_BASE: Final = 1.0194
SCRIPT_RATIO_ARABIC: Final = 0.0943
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

— and the least-squares line through those five points is the pair above, with residuals no
larger than 0.008.

**Cross-validated against production rather than only against the probe.** Over the 756
settled turns in `eval/thinking/runs/`, the uncorrected estimate sat within §8.7's ±10%
tolerance on 93.7% of English turns but only **43.1%** of Arabic ones, which is the same
under-count from the other direction: `reconcile` was warning on a third of all turns, and
an operational signal that fires that often is one nobody reads. Applying this correction
takes Arabic to 97.6% and the pooled figure from 68.4% to 95.0%.

**Under-counting Arabic was the unsafe direction**, which is why this is a correction and
not a refinement. §8.4 truncates region B against this estimate, so an 11% under-count
packed 11% more context than it believed into every Arabic turn — the failure mode is
exceeding the real window, and it fell on one language only.
"""


def _arabic_share(text: str) -> float:
    """The fraction of `text`'s letters written in Arabic script.

    Letters rather than all characters, because digits, spaces and punctuation tokenize
    about the same either way and counting them would dilute the signal with whatever
    proportion of markup a passage happens to carry.

    A property of the string, deliberately, rather than of the student's language setting:
    a turn is a mixture — an English system prompt above Arabic passages — and the mixture
    is what the route tokenizes. Reading the setting would also get a student asking in
    Arabic under an English preference exactly wrong.
    """
    letters = [character for character in text if character.isalpha()]
    if not letters:
        return 0.0
    arabic = sum(
        1
        for character in letters
        if any(low <= ord(character) <= high for low, high in ARABIC_BLOCKS)
    )
    return arabic / len(letters)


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
    return round(raw * (SCRIPT_RATIO_BASE + _arabic_share(text) * SCRIPT_RATIO_ARABIC))


def count_message(message: dict[str, Any]) -> int:
    """Estimated tokens for one serialized wire message, framing included.

    Counts every string the payload carries **except the ones the route discards**. A tool
    call's arguments are on the wire and are counted, because Phase 7 makes them large and
    a budget that ignored them would understate the threads that use tools most.
    `reasoning_content` is sent and dropped, so counting it would charge the budget for
    text the model never reads — see `UNCOUNTED_KEYS`.

    Keyed exclusion rather than a type check, so what is skipped is a named, reviewable
    list with a measurement behind each entry instead of a rule somebody has to infer.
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
        return sum(_count_value(item) for item in value.values())
    if isinstance(value, list):
        return sum(_count_value(item) for item in value)
    return 0


def count_messages(messages: Sequence[dict[str, Any]]) -> int:
    """Estimated tokens for a whole assembled payload."""
    return sum(count_message(message) for message in messages)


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


def reconcile(*, estimated: int, actual: int) -> Reconciliation:
    """Compare the assembler's estimate against the provider's `usage` (§8.7).

    Logs at `warning` beyond tolerance, which is what makes it an operational signal
    rather than a number nobody reads. It never raises: a divergent estimate is a
    measurement problem to investigate, not a reason to fail a turn that has already been
    answered — the student's answer is correct either way, and it is the *next* turn's
    budget that is at risk.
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
    return result
