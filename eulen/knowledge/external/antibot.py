"""§21.4's three-tier anti-bot and block detection (§10.11, §21.4, §32.60).

**The failure this prevents is not a wasted fetch — it is a cited interstitial.** §21.4 puts
it plainly: Eulen must never spend inference tokens summarising, *or worse, citing*, a
Cloudflare challenge page as a grounded source. That is a worse outcome than an empty
result by a wide margin, because §10.12's citation enforcer would happily verify a quotation
against a chunk whose text genuinely reads "Checking your browser before accessing" — the
quote *is* a literal substring of what was retrieved. Every downstream guarantee in this
product is a guarantee about faithfulness to a source, and none of them notices that the
source is a robot detector.

**Three tiers, because each catches what the others structurally cannot.**

- **`structural`** reads the status code and response headers, and catches the blocks that
  announce themselves: `403`, `429`, `503`, `cf-mitigated`.
- **`phrase`** reads the body's visible text, and catches the `200 OK` challenge — which is
  most of them: an interstitial that returns success and asks the *browser* to prove itself.
- **`integrity`** reads how much readable text a large response yields, and its ratio to the
  markup while that text is short, and catches the interstitial nobody has a phrase for: a
  new vendor, a localised variant, a JS shell that renders nothing server-side.

The third tier is the one that keeps this from being a blocklist that ages. Tiers 1 and 2
enumerate; tier 3 measures, so a challenge page in a language nobody wrote a phrase for
still fails on the fact that eighty kilobytes of markup produced forty characters of prose.
It measures *volume of prose* first and density second, in that order of weight: density
alone is a measure of how much script a page ships, and read at every volume it discarded
real articles (`INTEGRITY_RATIO_TEXT_CEILING`).

**Arabic phrases are here for the same reason the rest of this codebase carries them**
(§22.1). An Arabic-language university site behind a regional WAF serves its interstitial in
Arabic, and a detector that knew only English phrases would pass it straight through to the
model — an Arabic-side failure that no aggregate metric would show, which is exactly the
class of regression §10.13 scores per language to prevent.

**Detection runs at the gate, on the raw response, before anything is sanitised or
extracted** — §21.4 fixes that order and this module honours it. Tier 3 therefore measures
readable-text density on the raw HTML with a deliberately crude tag strip rather than
waiting for `trafilatura`'s output: running the integrity check after extraction would put
one third of the gate *behind* two stages the gate is supposed to protect.

**A blocked page has no text.** The boundary raises rather than returning content with a
flag, because a flag is something a caller can forget to read and a raised exception is not.
The rung records `error` — never `empty`, since a challenge tells you nothing about whether
the page had the material (§10.11, §32.44).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

BLOCKED_STATUSES: Final[frozenset[int]] = frozenset({401, 402, 403, 407, 429, 451, 503})
"""Status codes that mean "not this way", distinct from "not here".

`404` and `410` are deliberately absent: those are honest answers about a page, and a rung
that treated them as blocks would report `error` where `empty` is the truth — the inverse of
§10.11's rule and just as dishonest.

`401`, `402` and `407` are here because §21.4 forbids bypassing authentication and paywall
boundaries. Meeting one is a terminal stop, not a signal to escalate the ladder: the
response to a wall somebody put up on purpose is to record it and fall through the
hierarchy, never to try harder.

`451` is a legal block, `429` is rate limiting the throttle will honour, and `503` is what
most challenge vendors return when they are not returning `200`.
"""

CHALLENGE_HEADERS: Final[tuple[str, ...]] = ("cf-mitigated", "x-akamai-bot-manager")
"""Response headers whose presence is a vendor telling you it intervened.

`cf-mitigated` is Cloudflare's own signal that a challenge was issued and is the highest-
confidence marker available — it exists precisely so a client can tell a challenge from a
page. Imperva's `x-iinfo` and DataDome's `x-datadome` are not here: they are on every answer
from a site those vendors protect, the ordinary pages included.
"""

CHALLENGE_PHRASES: Final[tuple[str, ...]] = (
    # Cloudflare, in the two forms it has shipped.
    "just a moment",
    "checking your browser",
    "enable javascript and cookies to continue",
    "attention required! | cloudflare",
    "performance & security by cloudflare",
    "ray id:",
    "cf-browser-verification",
    # The generic challenge vocabulary every other vendor converged on.
    "verify you are human",
    "verify you are a human",
    "are you a robot",
    "please complete the security check",
    "additional security check is required",
    "unusual traffic from your computer network",
    "access denied",
    "request blocked",
    "complete the captcha",
    "solve the captcha",
    "incapsula incident id",
    "ddos protection by",
    "your browser will redirect to your requested content shortly",
    # §22.1: an Arabic-language site behind a regional WAF serves an Arabic interstitial,
    # and a detector that only knew English would hand it to the model. These are the
    # standard renderings of the phrases directly above.
    "تأكد من أنك لست روبوت",
    "يرجى التحقق من أنك إنسان",
    "جارٍ التحقق من متصفحك",
    "تم رفض الوصول",
    "لحظة من فضلك",
    "يرجى تفعيل الجافا سكريبت",
)
"""Visible-text phrases that identify an interstitial, lower-cased for comparison.

**What a challenge says to its visitor, never the name of the subject.** The word "captcha" is
in the notice Google requires of every page with a protected form, and in the abstract of a
paper about one, and both can be the whole of a short page.

Ordinary prose can still contain any of these, so the phrase tier alone would produce false
positives on exactly the academic material Eulen wants. `phrase` therefore only fires on a
document short enough that the phrase is plausibly the whole page: a challenge page is a few
hundred characters of chrome, and a paper that quotes one is thousands of characters of
argument.
"""

PHRASE_TEXT_CEILING: Final = 4_000
"""How much readable text a document may hold before a challenge phrase stops meaning it is
a challenge.

Four thousand characters is roughly a page and a half of prose — far above any interstitial
and far below any article worth grounding on. Above it, a phrase match is overwhelmingly a
document *discussing* the subject rather than a document *being* a challenge, and firing
would discard real material.
"""

INTEGRITY_MARKUP_FLOOR: Final = 2_000
"""Below this many bytes of raw response, the integrity ratio is not computed.

A short document is not evidence of anything: a legitimate API response, a redirect stub or
a terse abstract page can all be small and dense in markup. The ratio is a statement about
a page that is *large* and yet says nothing, and computing it on a small one manufactures a
verdict from noise.
"""

INTEGRITY_TEXT_FLOOR: Final = 200
"""The least readable text a large document must yield to be treated as a document.

A challenge page is chrome: a heading, a sentence, a spinner. Two hundred characters is
beneath any real article and above every interstitial examined, and it is the check that
catches a vendor no phrase in this module has heard of.
"""

INTEGRITY_RATIO_FLOOR: Final = 0.01
"""The least share of a short document's bytes that must be readable text.

One percent, and it applies only below `INTEGRITY_RATIO_TEXT_CEILING`. A document that is
99% markup and script *and* says almost nothing is a shell that renders client-side, which is
a genuine escalation signal for §32.43's ladder rather than an article.

**Measured 2026-10-10, on 320 pages and 21 constructed interstitials.** Among documents with
200–999 characters of text, the densest interstitial or shell was at 0.0045 of its bytes
(a localised Cloudflare challenge) and the sparsest legitimate page was at 0.0243 (a health
service's condition page); one percent is the middle of that gap, so it stays. What was wrong
was not the figure but that it was applied at every volume of text.
"""

INTEGRITY_RATIO_TEXT_CEILING: Final = 1_000
"""At or above this much readable text, the ratio is not consulted.

**The ratio measures how much script a page carries, which says nothing about whether it is a
page.** A modern article is 0.3–1% prose because the page ships its framework, its tag
manager and its consent library inline: measured on 1.5 MB of markup, a clinical-medicine
news article with 4,590 characters of text read as 0.0030 and was discarded as "a
client-rendered shell", along with a newsroom article (0.0082), a course page (0.0065) and a
health publisher's article (0.0090). A block also escalates the fetch to a billed rung
(`fetch.needs_escalation`), so the misjudgement cost a hosted read as well as the page.

An interstitial is a sentence or two of chrome. The longest one measured carried 273
characters (an Akamai access-denied page, which its phrase catches anyway) and the longest
constructed one 257; 1,000 is four times that. Above it the extractor, not a byte count, is
the judge: a page that yields less than `boundary.MINIMUM_DOCUMENT_CHARACTERS` is `empty`,
which is honest, where a block is `error`, which is not.

Nothing was observed between the longest interstitial (273 characters) and the shortest
discarded page that still produced a document (1,055); 1,000 sits in that gap, nearer the pages
than the interstitials, because a page lost to this test is lost silently and an interstitial
that slips past it is caught by the extractor's own floor.
"""

_TAG: Final = re.compile(r"<[^>]*>")
_SCRIPTLIKE_NAMES: Final = ("script", "style", "noscript", "template", "svg", "head")
_CLOSERS: Final = {name: re.compile(rf"</{name}\s*>", re.IGNORECASE) for name in _SCRIPTLIKE_NAMES}
_WHITESPACE: Final = re.compile(r"\s+")


def _openers(names: frozenset[str], comments: bool) -> re.Pattern[str] | None:
    """Where a scriptlike element or a comment could begin, among the kinds still possible."""
    alternatives = [rf"(?P<{name}>{name})(?!\w)" for name in _SCRIPTLIKE_NAMES if name in names]
    if comments:
        alternatives.append("(?P<comment>!--)")
    if not alternatives:
        return None
    # The lookahead lets the engine dismiss a `<` that starts none of them in one comparison,
    # which matters on a page that is mostly `<`.
    initials = "".join(sorted({name[0] for name in names} | ({"!"} if comments else set())))
    return re.compile(f"<(?=[{initials}])(?:" + "|".join(alternatives) + ")", re.IGNORECASE)


def _without_scriptlike(html: str) -> str:
    """`html` with every script, style, `<noscript>`, `<template>`, SVG, head and comment
    replaced by a space, in one pass.

    What `(?is)<(script|style|noscript|template|svg|head)\\b.*?</\\1\\s*>|<!--.*?-->`
    substituted, without its cost: from every opener with no closer after it, that expression
    scanned to the end of the document, so forty thousand unclosed `<!--` took seconds and a
    five-megabyte page of them would take hours. Here an opener with no closer after it also
    proves that no *later* opener of its kind has one, so the kind leaves the search for good:
    each kind fails at most once, and every byte is read a bounded number of times. Names are
    matched without regard to case, as HTML defines them.
    """
    names = frozenset(_SCRIPTLIKE_NAMES)
    comments = True
    pattern = _openers(names, comments)
    kept: list[str] = []
    start = position = 0
    while pattern is not None:
        opener = pattern.search(html, position)
        if opener is None:
            break
        kind = opener.lastgroup
        begin, after = opener.span()
        if kind == "comment":
            end = html.find("-->", after)
            end = -1 if end == -1 else end + 3
        else:
            assert kind is not None
            closer = _CLOSERS[kind].search(html, after)
            end = -1 if closer is None else closer.end()
        if end == -1:
            if kind == "comment":
                comments = False
            else:
                names -= {kind}
            pattern = _openers(names, comments)
            position = begin
            continue
        kept.append(html[start:begin])
        start = position = end
    kept.append(html[start:])
    return " ".join(kept)


def _without_tags(text: str) -> str:
    """`text` with every `<…>` replaced by a space: `_TAG`'s substitution, made linear.

    A `<` with no `>` after it begins no tag, and the expression retried every such `<` against
    the rest of the document, so forty thousand of them took seconds. Everything after the last
    `>` is exactly that text, so the expression runs only on what precedes it, where every
    match ends at the first `>` it meets and nothing is read twice.
    """
    cut = text.rfind(">") + 1
    return _TAG.sub(" ", text[:cut]) + text[cut:]


class BlockTier(StrEnum):
    """Which of §21.4's three tiers produced a verdict.

    Recorded rather than collapsed into a boolean, because the three fail differently and
    an operator debugging lost coverage needs to know which. A run of `structural` verdicts
    on one host is rate limiting or an IP block; a run of `integrity` verdicts across many
    hosts is a fetch rung that has stopped rendering.
    """

    STRUCTURAL = "structural"
    PHRASE = "phrase"
    INTEGRITY = "integrity"


@dataclass(frozen=True, slots=True)
class BlockVerdict:
    """What the gate concluded about one response."""

    tier: BlockTier | None
    detail: str = ""

    @property
    def blocked(self) -> bool:
        return self.tier is not None


PASSED: Final = BlockVerdict(tier=None)
"""The verdict for a response that looks like a document. A shared instance because it
carries no information beyond its own emptiness."""


def readable_text(html: str) -> str:
    """The document's visible text, by a deliberately crude strip.

    **Crude on purpose, and not a substitute for `trafilatura`.** This runs *before*
    extraction, at the gate, where the question is only "how much of this is prose" — and a
    correct parse costs an order of magnitude more per fetch for an answer the boundary is
    about to compute properly anyway. Script, style, comments and `<template>` are removed
    first, because a page whose bulk is JavaScript would otherwise read as text-dense to a
    naive tag strip and defeat the tier that exists to catch exactly that page.

    **Linear in the document, whatever it holds**: it reads every response before anything
    else does, so a page built to make it slow would turn the gate itself into the attack.
    """
    return _WHITESPACE.sub(" ", _without_tags(_without_scriptlike(html))).strip()


def structural(status: int, headers: Mapping[str, str]) -> BlockVerdict:
    """Tier 1: the block announced itself (§21.4).

    Header names are compared case-insensitively because HTTP header names are, and a
    detector that matched `cf-mitigated` but not `CF-Mitigated` would pass the highest-
    confidence signal available straight through.
    """
    lowered = {name.lower(): value for name, value in headers.items()}
    for header in CHALLENGE_HEADERS:
        if header in lowered:
            return BlockVerdict(BlockTier.STRUCTURAL, f"{header} header present")
    if status in BLOCKED_STATUSES:
        return BlockVerdict(BlockTier.STRUCTURAL, f"HTTP {status}")
    return PASSED


def phrase(text: str) -> BlockVerdict:
    """Tier 2: the `200 OK` challenge, identified by what it says (§21.4).

    Bounded by `PHRASE_TEXT_CEILING` so that a paper *about* bot detection is not mistaken
    for one. See `CHALLENGE_PHRASES` — without the bound this tier's false positives would
    land precisely on the security literature, which is material a student may well ask
    about.
    """
    if len(text) > PHRASE_TEXT_CEILING:
        return PASSED
    lowered = text.casefold()
    for marker in CHALLENGE_PHRASES:
        if marker in lowered:
            return BlockVerdict(BlockTier.PHRASE, f"challenge phrase {marker!r}")
    return PASSED


def integrity(html: str, text: str) -> BlockVerdict:
    """Tier 3: a large document that says almost nothing (§21.4).

    **The tier that does not age.** Tiers 1 and 2 enumerate known vendors and known
    wording; this one measures, so a challenge page from a vendor nobody has heard of, in a
    language nobody wrote a phrase for, still fails on the ratio.

    Two conditions rather than one, because they describe different pages. An absolute floor
    catches the interstitial — a large response yielding a couple of sentences. A ratio
    floor catches the shell that says a little more than that — a challenge with a paragraph
    of chrome, a login wall — but only while the text is short enough to be chrome
    (`INTEGRITY_RATIO_TEXT_CEILING`): above that, a low ratio is a page that ships a lot of
    script, and discarding it discards the article. Either condition is a page whose content
    is not in the bytes Eulen was given.
    """
    if len(html) < INTEGRITY_MARKUP_FLOOR:
        return PASSED
    if len(text) < INTEGRITY_TEXT_FLOOR:
        return BlockVerdict(
            BlockTier.INTEGRITY,
            f"{len(text)} characters of text from {len(html)} bytes of markup",
        )
    if len(text) >= INTEGRITY_RATIO_TEXT_CEILING:
        return PASSED
    ratio = len(text) / len(html)
    if ratio < INTEGRITY_RATIO_FLOOR:
        return BlockVerdict(BlockTier.INTEGRITY, f"text is {ratio:.4f} of the response")
    return PASSED


def detect(*, status: int, headers: Mapping[str, str], html: str) -> BlockVerdict:
    """Run §21.4's three tiers in order and return the first verdict that fires.

    Cheapest first, and the ordering is also the ordering of confidence: a vendor header is
    a vendor saying so, a phrase is a strong inference, and a ratio is a measurement that
    could in principle describe an unusual real page. Returning the first match means a
    response that trips all three is recorded under the most certain reason rather than the
    last one evaluated.
    """
    verdict = structural(status, headers)
    if verdict.blocked:
        return verdict
    text = readable_text(html)
    verdict = phrase(text)
    if verdict.blocked:
        return verdict
    return integrity(html, text)


__all__ = [
    "BLOCKED_STATUSES",
    "CHALLENGE_HEADERS",
    "CHALLENGE_PHRASES",
    "INTEGRITY_MARKUP_FLOOR",
    "INTEGRITY_RATIO_FLOOR",
    "INTEGRITY_RATIO_TEXT_CEILING",
    "INTEGRITY_TEXT_FLOOR",
    "PASSED",
    "PHRASE_TEXT_CEILING",
    "BlockTier",
    "BlockVerdict",
    "detect",
    "integrity",
    "phrase",
    "readable_text",
    "structural",
]
