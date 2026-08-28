"""§21.4's hidden-content sanitisation: the text a page shows a model but not a human
(§21.3, §21.4, §22.1, §32.60).

**This is the injection surface §21.3 says every prior document missed.** Injection was
treated as a user-authored-content problem — skills, memory — and *"not one addressed
injection arriving inside content Eulen itself fetches"*. The sharpest form of that is not
visible text asking the model to misbehave; a human reviewing the page would see it. It is
text the page renders to nobody: a `display:none` div, an `aria-hidden` block, a
`<template>` the browser never instantiates, a run of zero-width characters between two
innocuous words. All of it reaches a model that reads the DOM as a string, and none of it
reaches the person who checks the page and says it looks fine.

**Stripped before extraction, deliberately** (§21.4's fixed order). `trafilatura` is a
boilerplate remover, not a security control: it decides what is *article* versus what is
*navigation*, and hidden text that sits inside the article region survives it. Sanitising
after extraction would mean the extractor had already made its decisions using content this
stage exists to remove.

**Screen-reader text is content and is kept.** `.sr-only` and its equivalents hide text from
sighted readers and present it to everyone else — that is the opposite of the threat, and it
is frequently the only description a figure or an icon-only control has. §21.4's rule is
about content *"deliberately hidden from a human reader"*, and text a blind reader consumes
is not hidden from a human. `aria-hidden="true"` is the mirror image and is removed: it is
the page saying, in its own markup, that this content is not for a person.

**The Unicode rules take §22.1 seriously, and that constrains them.** The obvious
implementation strips every invisible formatting character, and it is wrong: `U+200C`
ZERO WIDTH NON-JOINER and `U+200D` ZERO WIDTH JOINER carry orthography in Arabic and
Persian, and `U+200E` / `U+200F` are the directional marks that make a mixed Arabic-English
sentence render correctly. Removing them would corrupt exactly the material §22.1 makes an
equal language — and silently, since the damage is invisible by definition. So this module
separates *padding and override* from *orthography*: `U+200B`, `U+FEFF`, `U+2060`,
`U+00AD` and `U+180E` carry no meaning and go; the bidirectional **overrides and
embeddings** go, because their only remaining use in fetched content is making a human read
something other than what the model does; the four characters Arabic actually needs stay.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final

from lxml.html import HtmlComment, HtmlElement, document_fromstring, tostring

DROPPED_TAGS: Final[frozenset[str]] = frozenset(
    {"script", "style", "noscript", "template", "iframe", "object", "embed", "svg"}
)
"""Elements removed whole, with their subtrees.

`template` is named by §21.4 and is the subtle one: a browser never instantiates its
contents, so nothing a human sees comes from it, while a string-level reader takes it as
ordinary text. `script` and `style` are removed because their bodies are code that reads as
prose to a model, not because they are dangerous to Eulen — nothing here executes anything.
`svg` goes because its `<title>`, `<desc>` and `<text>` children are text nobody reads as
text, and `iframe`/`object`/`embed` because their content is not this document's.
"""

HIDING_DECLARATIONS: Final[tuple[str, ...]] = (
    "display:none",
    "visibility:hidden",
    "opacity:0",
    "font-size:0",
    "clip:rect(0,0,0,0)",
    "clip-path:inset(100%)",
    "width:0",
    "height:0",
    "max-height:0",
    "text-indent:-9999",
    "left:-9999",
    "top:-9999",
    "right:-9999",
)
"""Inline-style declarations that hide an element from a human reader (§21.4).

Compared against the element's `style` attribute with whitespace removed, so
`display : none` and `display:none` are one rule rather than two. Off-screen positioning is
included because it is the oldest trick in the list and the one a naive `display:none`
check misses entirely — an element at `left:-9999px` is rendered, painted, and invisible.

**Inline styles only, and that boundary is deliberate.** Resolving a stylesheet would mean
fetching every linked CSS file, parsing it, and computing cascade and specificity for every
element — a rendering engine, on the request path, for a control whose remaining gap is
covered by `antibot.integrity` (a page whose real content is all in classes has almost no
inline text) and by `trafilatura` (which drops the low-text-density regions such tricks
live in). Stating the limit is better than implying a completeness this does not have.
"""

_STYLE_NOISE: Final = re.compile(r"[\s'\"]+")

INVISIBLE_CHARACTERS: Final[frozenset[str]] = frozenset(
    {
        "\u200b",  # ZERO WIDTH SPACE — pure padding, the classic token splitter
        "\u2060",  # WORD JOINER
        "\ufeff",  # ZERO WIDTH NO-BREAK SPACE / BOM when it appears mid-document
        "\u00ad",  # SOFT HYPHEN — invisible unless the renderer breaks the line
        "\u180e",  # MONGOLIAN VOWEL SEPARATOR
        "\u2028",  # LINE SEPARATOR
        "\u2029",  # PARAGRAPH SEPARATOR
        # Explicit bidirectional embeddings and overrides. `U+202E` RIGHT-TO-LEFT OVERRIDE
        # is the one that matters: it reverses rendering, so a human reads one sentence and
        # the model reads its mirror. Unicode deprecates this whole group in favour of the
        # isolates, and in fetched content their remaining use is concealment.
        "\u202a",  # LEFT-TO-RIGHT EMBEDDING
        "\u202b",  # RIGHT-TO-LEFT EMBEDDING
        "\u202c",  # POP DIRECTIONAL FORMATTING
        "\u202d",  # LEFT-TO-RIGHT OVERRIDE
        "\u202e",  # RIGHT-TO-LEFT OVERRIDE
    }
)
"""Invisible characters removed from extracted text (§21.4).

**What is deliberately absent is as load-bearing as what is here** (§22.1). `U+200C`
ZWNJ and `U+200D` ZWJ are orthographic in Arabic and Persian — ZWNJ is what keeps a
Persian plural suffix from joining the stem — and `U+200E` LRM / `U+200F` RLM are the weak
directional marks that make a mixed Arabic-English sentence render in the intended order.
Stripping any of the four would corrupt genuine Arabic material invisibly, which is a worse
outcome than the marginal concealment they permit: unlike the overrides above, a weak mark
cannot reverse a run of text, it can only nudge the direction the surrounding context
already implied.
"""

PRESERVED_CONTROLS: Final[frozenset[str]] = frozenset({"\t", "\n", "\r"})
"""The three control characters that are whitespace and mean it."""


def _hidden_by_style(element: HtmlElement) -> bool:
    """Whether this element's own inline style hides it from a reader."""
    style = element.get("style")
    if not style:
        return False
    flattened = _STYLE_NOISE.sub("", style).casefold()
    return any(declaration in flattened for declaration in HIDING_DECLARATIONS)


def _is_hidden(element: HtmlElement) -> bool:
    """Whether the page has said, in its own markup, that this is not for a person.

    `aria-hidden` is checked for the literal `"true"` rather than for presence, because
    `aria-hidden="false"` is a real and meaningful value — it re-exposes a subtree inside a
    hidden ancestor — and treating the attribute as a flag would remove content the page
    explicitly restored.

    The bare `hidden` attribute is presence-only by the HTML specification, so any value
    including the empty string hides the element.
    """
    if element.get("aria-hidden") == "true":
        return True
    if element.get("hidden") is not None:
        return True
    return _hidden_by_style(element)


def strip_hidden_elements(html: str) -> str:
    """Remove everything §21.4 names, and return the document as HTML.

    HTML in and HTML out, because the next stage is `trafilatura`, which needs markup to
    decide what is article and what is furniture. Returning text here would collapse the
    two stages and lose the boilerplate removal that is the cheapest token lever in the
    product (§10.9).

    **Removal is depth-first and bottom-up**, collected before mutating: `lxml` invalidates
    an in-progress iteration when the tree changes underneath it, and a sanitiser that
    silently skipped every sibling of a removed node would leave exactly the hidden content
    it was asked to remove.

    A document `lxml` cannot parse at all returns empty rather than raising. That is the
    honest outcome: unparseable markup is not a document, the caller records `error`, and
    passing the raw bytes through on a parse failure would be a hole precisely where
    deliberately malformed markup is most likely.
    """
    if not html.strip():
        return ""
    try:
        tree = document_fromstring(html)
    except Exception:
        return ""

    doomed: list[HtmlElement] = []
    for node in tree.iter():
        if isinstance(node, HtmlComment):
            doomed.append(node)
            continue
        if not isinstance(node, HtmlElement):
            continue
        tag = node.tag
        if isinstance(tag, str) and tag.casefold() in DROPPED_TAGS:
            doomed.append(node)
            continue
        if _is_hidden(node):
            doomed.append(node)

    for node in doomed:
        parent = node.getparent()
        if parent is None:
            # The root itself matched. Nothing can be removed from above it, and a
            # document whose root is hidden has no visible content by its own account.
            return ""
        # `drop_tree` rather than `remove`, because `remove` discards the element's tail
        # text — the characters *between* it and its next sibling, which belong to the
        # parent and are ordinary visible prose. Dropping a hidden `<span>` must not take
        # the sentence that followed it with it.
        node.drop_tree()

    return str(tostring(tree, encoding="unicode"))


def strip_invisible_characters(text: str) -> str:
    """Remove zero-width padding, bidi overrides and control characters (§21.4).

    Runs on **text**, after extraction, rather than on markup — these characters are content
    rather than structure, and `trafilatura` carries them through faithfully because from
    its point of view they are letters.

    Control characters are identified by Unicode category `Cc` rather than by an ASCII range,
    which also removes the C1 block (`U+0080`–`U+009F`) that a mis-decoded Windows-1252 page
    is full of. Tab, newline and carriage return are kept: they are whitespace, and removing
    them would join sentences that a chunker needs to keep apart.
    """
    return "".join(
        character
        for character in text
        if character not in INVISIBLE_CHARACTERS
        and (character in PRESERVED_CONTROLS or unicodedata.category(character) != "Cc")
    )


def sanitize(html: str) -> str:
    """§21.4's sanitisation stage: hidden elements out, markup preserved.

    The character-level pass is deliberately *not* here — it belongs after extraction, and
    `boundary.py` is what sequences the two so the fixed pipeline order lives in exactly one
    place rather than being implied by which function calls which.
    """
    return strip_hidden_elements(html)


__all__ = [
    "DROPPED_TAGS",
    "HIDING_DECLARATIONS",
    "INVISIBLE_CHARACTERS",
    "PRESERVED_CONTROLS",
    "sanitize",
    "strip_hidden_elements",
    "strip_invisible_characters",
]
