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

**A hiding rule is a statement about a declaration's property and value** (this module's
second half, rewritten 2026-10-10). The first version flattened the `style` attribute and
tested it for substrings, and a substring cannot tell `width:0` from `min-width:0`, nor
`opacity:0` from `opacity:0.9`, nor `font-size:0` from `font-size:0.9em`. Each of those is
everyday layout CSS, `drop_tree` removes the whole subtree, and so a flex container with
`style="min-width:0"` round an article deleted the article — reported to the caller as a page
with nothing on it. Measured on the pages in `eval/`, the substring rule removed legitimate
content from roughly one page in ten and a whole document from the constructed cases. The
attribute is now tokenised (`tinycss2`) into declarations, the winning value per property is
chosen the way the cascade chooses it, and every rule below reads a *value*: a keyword, a
number that is exactly zero, or a length past a stated threshold. What it does not do is guess.

**Screen-reader text is content and is kept.** `.sr-only` and its equivalents hide text from
sighted readers and present it to everyone else — that is the opposite of the threat, and it
is frequently the only description a figure or an icon-only control has. §21.4's rule is
about content *"deliberately hidden from a human reader"*, and text a blind reader consumes
is not hidden from a human. The inline form of the same idiom (`position:absolute`, a 1px
box, `overflow:hidden`, a zero `clip`) is kept for the same reason and recognised by its
shape; a zero `clip` on anything that is *not* that shape is concealment and is removed.
`aria-hidden="true"` is the mirror image and is removed: it is the page saying, in its own
markup, that this content is not for a person.

**A page that hides most of itself is not hiding anything from anyone** (`SHIELD_SHARE`,
added 2026-10-10). Pages ship their content inside a hidden wrapper on purpose: a pre-hydration
mask (`style="visibility:hidden"` until the framework has run, which is how one large study
site serves most of its pages), a streamed placeholder (`<div hidden>` that a script moves
into place). The browser shows the person all of it a moment later, and a removal rule that
takes the wrapper takes the page. Measured against a real browser on 294 pages, the
unconditional rule emptied 17 of them (5.8%) and lost 74,600 characters a person could read.
Concealment is the exception on a page, not its bulk, so when the masks a page puts up hold
at least half of its text they are kept, and the hidden regions *nested inside* one are still
removed. Hiding by `aria-hidden`, a comment, a dropped tag or any other style is a different
statement (the page says the text is not for a reader, or is not there) and is never subject
to this.

**Only the two idioms that exist to be lifted are masks**: the `hidden` attribute and
`visibility:hidden`. A page that wants a region gone for good says `display:none`, a zero font
or opacity, an off-screen offset or a clip. Restricting the rule to the two idioms recovered
the same visible text as applying it to every kind of hiding and kept 927 fewer characters of
hidden text, and it leaves the commonest hiding tricks removable even on a page that is
nothing but hidden text.

**The share is a threshold, and it was validated, not chosen.** Swept from 0.2 to 0.8 on that
corpus (with a train/hold-out split by host, and again with the dominant host removed) the
result is identical from 0.2 to 0.5, within 1,000 characters at 0.7, and first empties a page
at 0.8; the one page still empty at every share is a page whose whole body really is
`display:none`. A plateau that wide means the figure is not fitted, so a majority is used: it
is the setting that can be stated in a sentence. The cost is real and bounded: text that is
hidden with one of the two idioms, and really is concealment, survives on a page that hides the
majority of itself, which needs the attacker to out-write the page; on such a page the text
still reaches the model fenced as untrusted data like any other.

**Inline styles only, and that boundary is deliberate.** Resolving a stylesheet would mean
fetching every linked CSS file, parsing it, and computing cascade and specificity for every
element — a rendering engine, on the request path. Measured 2026-10-10 against a real browser,
what it would buy is not worth it: no page in a corpus of 94 hid text by colour contrast, a
tiny font, a transparent ink or a zero-size box, and no hidden text carried an instruction;
an embedded-stylesheet prototype caught 4.6% of the hidden text and removed 2.07 characters a
reader could see for every hidden one it caught. The known residue is hiding by class or by
colour contrast (`color` equal to the background): neither is decidable from the element alone,
and both are concealment a human reviewer would also have to look at the rendered page to find.
(Earlier text claimed `antibot.integrity` and `trafilatura` cover it. Neither does: the first
reads the volume of prose and the second never sees a style.)

**The Unicode rules take §22.1 seriously, and that constrains them.** The obvious
implementation strips every invisible formatting character, and it is wrong: `U+200C`
ZERO WIDTH NON-JOINER and `U+200D` ZERO WIDTH JOINER carry orthography in Arabic and
Persian, `U+200E` / `U+200F` / `U+061C` are the directional marks that make a mixed
Arabic-English sentence render correctly, and the Arabic number signs and end-of-ayah mark
(`U+0600`–`U+0605`, `U+06DD`) are format characters that are *drawn*. Removing them would
corrupt exactly the material §22.1 makes an equal language — and silently, since the damage
is invisible by definition. So this module separates *padding, override and smuggling* from
*orthography*, by Unicode category rather than by a list that has to know every code point
an attacker might choose: every format character (`Cf`) goes unless it is on the short
orthographic list below, and so does every control character but whitespace.

**Measured: the extractor deletes the orthography too.** `trafilatura` strips every `Cf`
character on its way through — measured on 2.2.0, `U+200C`, `U+200D`, `U+200E`, `U+200F`,
`U+061C`, `U+06DD` and `U+0600` all vanish from an Arabic paragraph — which silently undid the
rule above for every fetched page. `protect_orthography` / `restore_orthography` carry the
protected characters across the extractor as unguessable ASCII tokens, so the rule holds for
the text the model reads and not only for the function that states it. The reverse is also
true and was the reason the old list looked sufficient: the extractor was removing the
`Cf` smuggling characters (Unicode tag characters, invisible math operators) *incidentally*.
That no longer carries the control — `strip_invisible_characters` does, by category, and
survives an extractor upgrade.
"""

from __future__ import annotations

import logging
import re
import secrets
import unicodedata
from collections.abc import Callable
from functools import lru_cache
from typing import Final

import tinycss2
from lxml import etree
from lxml.html import HtmlComment, HtmlElement, HTMLParser, document_fromstring, tostring
from tinycss2.ast import (
    Declaration,
    DimensionToken,
    FunctionBlock,
    IdentToken,
    Node,
    NumberToken,
    PercentageToken,
)

logger = logging.getLogger(__name__)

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

SHIELD_SHARE: Final = 0.5
"""The share of a page's text that, hidden by its own markup, is a mask and not concealment.

See the module docstring: the outermost masks (`_is_mask`) together hold at least this share
of the text left after the unconditional removals, and they are kept. Half is inside a plateau
on which the result does not move (0.2 to 0.5 identical, 0.7 within 1,000 characters, 0.8 the
first to empty a page) and is the setting that can be stated in a sentence.
"""

DEEP_NESTING_LEVELS: Final = 200
"""Above this, the wrapper chains a page is built from are collapsed (`_collapse_depth`).

Below `libxml2`'s own limit of 255 deliberately, so the extraction that follows never meets
the depth the parser starts discarding at. Chosen well above the nesting any hand-written page
has — a table in a modal in a dialog is a dozen levels — so the collapse is a fallback for a
page built by a generator, not a pass over ordinary markup.
"""

MAX_ELEMENTS: Final = 60_000
"""Above this many nodes a page is refused rather than read (`UnreadableMarkupError`).

A bound on what a page can make the extractor spend, not a judgement of the page. The
extractor's cost grows with the number of elements, about a tenth of a millisecond each, and a
page of fifty thousand empty ones held a process for two to six seconds whatever their shape
(measured 2026-12-04: a flood of `<span>`, `<a>`, `<li>`, `<td>`, `<p>`, `<div>`, `word<br>`).
The longest real pages measured that day — Wikipedia's "United States" (3 MB, 21,852 elements),
"World War II" (16,808) and eight other articles and papers — stay under half of it.
"""

MAX_NESTING: Final = 1_000
"""Deeper than this once redundant wrappers are collapsed, a page is refused rather than read.

The deepest real page measured on 2026-12-04 nested 36 levels; what is deeper after
`_collapse_depth` is a chain of wrappers that each say something (an attribute, a word), which
is a page built to be deep. The extractor reads nothing below `libxml2`'s 255 levels anyway
(`DEEP_NESTING_LEVELS`), so refusing loses nothing a reader would have been given.
"""


MAX_PARSED_NESTING: Final = 2_000
"""Nested this deep as written, a page is refused before anything else is done with it.

Because past it the page cannot be read whole everywhere this runs. `libxml2` builds differ:
the Linux wheels production runs stop parsing at 2,048 levels even with `huge_tree`, and keep
only what came before, while the Windows wheel (libxml2 2.11.9) reads twenty thousand levels
(CI run 47393904771, 2026-12-04). A page cut off there would be read as if it were whole, so a
page that deep is refused on every platform instead. Real pages nest a few dozen levels, and a
browser's own parser stops nesting at 512.
"""


class UnreadableMarkupError(ValueError):
    """A page this stage refuses to read: more nodes than `MAX_ELEMENTS`, nesting
    `MAX_PARSED_NESTING` deep as written, or deeper than `MAX_NESTING` after collapsing. Raised
    rather than returned as empty, because a page too large to read is not a page with nothing
    on it, and the caller says which."""


# ------------------------------------------------------------------ inline styles ---

_PX_PER_UNIT: Final[dict[str, float]] = {
    "px": 1.0,
    "pt": 96.0 / 72.0,
    "pc": 16.0,
    "in": 96.0,
    "cm": 96.0 / 2.54,
    "mm": 96.0 / 25.4,
    "q": 96.0 / 101.6,
}
"""Absolute CSS lengths in pixels. A relative unit (`em`, `%`, `vw`) is deliberately absent:
its size depends on an ancestor this module does not compute, so a rule that needs an
absolute size answers "unknown" for it rather than guessing."""

TINY_TEXT_PX: Final = 1.0
"""At or below this, text is not read by a person. One pixel is the figure the visually-hidden
idiom itself uses; everything legitimate (superscripts, footnotes, small print) is several
times larger and is usually specified in `em`, which is never compared."""

OFFSCREEN_PX: Final = -1_000.0
"""An offset at or beyond this places an element outside any viewport. The classic value is
`-9999px`, but the attack is any number that large, and `-10000px` is as common."""

_RELATIVE_OFFSCREEN: Final[dict[str, float]] = {
    "vw": -100.0,
    "vh": -100.0,
    "vmin": -100.0,
    "vmax": -100.0,
    "em": -100.0,
    "rem": -100.0,
}
"""The relative units for which a threshold is meaningful regardless of the ancestor: a
viewport-relative offset of a whole screen is off-screen by definition, and a hundred em is
more than any layout column."""

_OFFSETS: Final = ("left", "right", "top", "bottom")
_CLIPPING_OVERFLOW: Final = frozenset({"hidden", "clip"})

_Value = tuple[Node, ...]


def _significant(tokens: list[Node]) -> _Value:
    return tuple(token for token in tokens if token.type not in ("whitespace", "comment"))


@lru_cache(maxsize=1_024)
def _cascaded(style: str) -> dict[str, _Value]:
    """The winning value of each property in one `style` attribute.

    The cascade within a single declaration block is two rules: `!important` beats a normal
    declaration whatever their order, and between equals the later one wins. Written out
    because honouring them is what stops `display:none; display:block` from reading as
    hidden — a page author's own override of a reset.

    Cached on the attribute string: a templated page repeats a handful of styles across
    hundreds of elements, and tokenising is the expensive part.
    """
    winners: dict[str, tuple[bool, _Value]] = {}
    for item in tinycss2.parse_declaration_list(style, skip_comments=True, skip_whitespace=True):
        if not isinstance(item, Declaration):
            continue  # a parse error: CSS drops the declaration, and so does this
        important = bool(item.important)
        known = winners.get(item.lower_name)
        if known is not None and known[0] and not important:
            continue
        winners[item.lower_name] = (important, _significant(item.value))
    return {name: value for name, (_, value) in winners.items()}


def _keyword(value: _Value | None) -> str | None:
    if value is not None and len(value) == 1 and isinstance(value[0], IdentToken):
        return str(value[0].lower_value)
    return None


def _number(token: Node) -> float | None:
    if isinstance(token, NumberToken | PercentageToken | DimensionToken):
        return float(token.value)
    return None


def _is_zero(value: _Value | None) -> bool:
    """Whether the value is exactly zero, in any unit (`0`, `0px`, `0%`, `0em`)."""
    if value is None or len(value) != 1:
        return False
    return _number(value[0]) == 0.0


def _px(token: Node) -> float | None:
    """A token as an absolute length in pixels, or `None` when it is not one."""
    if isinstance(token, DimensionToken):
        factor = _PX_PER_UNIT.get(token.lower_unit)
        return None if factor is None else float(token.value) * factor
    if isinstance(token, NumberToken) and token.value == 0:
        return 0.0
    return None


def _at_most_px(value: _Value | None, limit: float) -> bool:
    if value is None or len(value) != 1:
        return False
    pixels = _px(value[0])
    return pixels is not None and pixels <= limit


def _is_offscreen(value: _Value | None) -> bool:
    """Whether a position or indent value puts the box outside any viewport."""
    if value is None or len(value) != 1:
        return False
    token = value[0]
    pixels = _px(token)
    if pixels is not None:
        return pixels <= OFFSCREEN_PX
    if isinstance(token, DimensionToken):
        threshold = _RELATIVE_OFFSCREEN.get(token.lower_unit)
        return threshold is not None and float(token.value) <= threshold
    return False


def _arguments(function: FunctionBlock) -> list[float | None]:
    """A function's arguments as numbers (`None` for a non-numeric one), commas and
    whitespace dropped."""
    out: list[float | None] = []
    for token in function.arguments:
        if token.type in ("whitespace", "comment") or (
            token.type == "literal" and getattr(token, "value", "") in (",", "/")
        ):
            continue
        out.append(_number(token))
    return out


def _functions(value: _Value | None, *names: str) -> list[FunctionBlock]:
    if value is None:
        return []
    return [
        token for token in value if isinstance(token, FunctionBlock) and token.lower_name in names
    ]


def _zero_rect(value: _Value | None) -> bool:
    """`clip: rect(0,0,0,0)` — and `rect(0 0 0 0)`, the space-separated spelling."""
    for function in _functions(value, "rect"):
        arguments = _arguments(function)
        if arguments and all(argument == 0.0 for argument in arguments):
            return True
    return False


def _collapsing_clip_path(value: _Value | None) -> bool:
    """`clip-path: inset(100%)` or `circle(0)`: a clip that leaves nothing to paint."""
    for function in _functions(value, "inset"):
        if any(argument == 100.0 for argument in _arguments(function)):
            return True
    for function in _functions(value, "circle"):
        arguments = _arguments(function)
        if arguments and arguments[0] == 0.0:
            return True
    return False


def _first_argument_is_zero(function: FunctionBlock) -> bool:
    arguments = _arguments(function)
    return bool(arguments) and arguments[0] == 0.0


def _transparent_colour(value: _Value | None) -> bool:
    if _keyword(value) == "transparent":
        return True
    for function in _functions(value, "rgba", "hsla", "rgb", "hsl"):
        arguments = _arguments(function)
        # `rgba(0,0,0,0)` and the modern slash form `rgb(0 0 0 / 0)` both end in the alpha.
        if len(arguments) == 4 and arguments[-1] == 0.0:
            return True
    return False


def _collapses_to_nothing(value: _Value | None) -> bool:
    """`transform: scale(0)` and its axis forms: a box scaled to zero in either axis paints
    nothing."""
    for function in _functions(value, "scale", "scale3d"):
        if any(argument == 0.0 for argument in _arguments(function)[:2]):
            return True
    return any(
        _first_argument_is_zero(function) for function in _functions(value, "scalex", "scaley")
    )


def _translated_offscreen(value: _Value | None) -> bool:
    """`transform: translateX(-9999px)` and its relatives: the same off-screen placement as
    an offset, reached by a transform, which is how a page that has thought about `left:-9999px`
    gets there anyway."""
    for function in _functions(value, "translate", "translatex", "translatey", "translate3d"):
        for token in function.arguments:
            if _is_offscreen((token,)):
                return True
    return False


def _clipped_by_overflow(declared: dict[str, _Value]) -> bool:
    """Whether the element clips what overflows it, on either axis.

    Deliberately not split per axis: `overflow-x:hidden` with `height:0` leaves the vertical
    overflow visible, and treating it as clipped is the conservative direction only for a
    box that was zero-sized *and* declared as clipping — a combination with no layout use
    other than not showing its content."""
    return any(
        isinstance(token, IdentToken) and token.lower_value in _CLIPPING_OVERFLOW
        for name in ("overflow", "overflow-x", "overflow-y")
        for token in declared.get(name, ())
    )


def _is_visually_hidden_idiom(declared: dict[str, _Value]) -> bool:
    """The screen-reader-only pattern, recognised by its shape (§21.4).

    A one-pixel box, clipped, taken out of flow. It is *how* a page offers text to assistive
    technology alone, so it is content; the same `clip` on an element that is not this shape
    is hiding for its own sake.
    """
    return (
        _at_most_px(declared.get("width"), TINY_TEXT_PX)
        and _at_most_px(declared.get("height"), TINY_TEXT_PX)
        and _clipped_by_overflow(declared)
    )


def hidden_by_style(style: str) -> bool:
    """Whether one inline `style` attribute hides its element from a human reader.

    Every rule below reads a property's *value*; none matches text. The set is the techniques
    that remove an element from a reader's view while leaving it in the DOM a model reads:

    - `display:none`, `visibility:hidden|collapse`, `content-visibility:hidden`
    - `opacity` of exactly zero, and `filter: opacity(0)`
    - text that cannot be read: `font-size` of zero or at most a pixel, a `transparent` colour
    - a box that is clipped to nothing: a zero width or height with clipping `overflow`, a zero
      `clip` rectangle, `clip-path: inset(100%)`, `scale(0)`
    - a box placed outside any viewport: an offset, `text-indent` or `translate` of a thousand
      pixels or more towards the edge
    """
    declared = _cascaded(style)
    if not declared:
        return False

    if _keyword(declared.get("display")) == "none":
        return True
    if _keyword(declared.get("visibility")) in ("hidden", "collapse"):
        return True
    if _keyword(declared.get("content-visibility")) == "hidden":
        return True
    if _is_zero(declared.get("opacity")):
        return True
    if any(_first_argument_is_zero(f) for f in _functions(declared.get("filter"), "opacity")):
        return True

    font_size = declared.get("font-size")
    if _is_zero(font_size) or _at_most_px(font_size, TINY_TEXT_PX):
        return True
    if _transparent_colour(declared.get("color")) and not any(
        _keyword(declared.get(name)) == "text"
        for name in ("background-clip", "-webkit-background-clip")
    ):
        # Gradient text is drawn as `color:transparent` over a `background-clip:text` fill —
        # visible, and common on headings. Transparent ink with no such fill is not.
        return True

    if _collapses_to_nothing(declared.get("transform")) or _translated_offscreen(
        declared.get("transform")
    ):
        return True

    clipped = _clipped_by_overflow(declared)
    if clipped and (
        any(_is_zero(declared.get(name)) for name in ("width", "max-width"))
        or any(_is_zero(declared.get(name)) for name in ("height", "max-height"))
    ):
        return True

    if (_zero_rect(declared.get("clip")) or _collapsing_clip_path(declared.get("clip-path"))) and (
        not _is_visually_hidden_idiom(declared)
    ):
        return True

    if _keyword(declared.get("position")) != "static" and any(
        _is_offscreen(declared.get(side)) for side in _OFFSETS
    ):
        return True
    return _is_offscreen(declared.get("text-indent"))


def _is_aria_hidden(element: HtmlElement) -> bool:
    """Whether the page has said, in its own markup, that this is not for a reader.

    `aria-hidden` is checked for the literal `"true"` rather than for presence, because
    `aria-hidden="false"` is a real and meaningful value — it re-exposes a subtree inside a
    hidden ancestor — and treating the attribute as a flag would remove content the page
    explicitly restored.
    """
    return str(element.get("aria-hidden")) == "true"


def _is_concealed(element: HtmlElement) -> bool:
    """Whether the element's own `hidden` attribute or inline style takes it out of view.

    The bare `hidden` attribute is presence-only by the HTML specification, so any value
    including the empty string hides the element. These are the two ways of hiding that a
    page also uses to hold content back until a script shows it, which is why they — and not
    `aria-hidden` — are subject to `SHIELD_SHARE`.
    """
    if element.get("hidden") is not None:
        return True
    style = element.get("style")
    return bool(style) and hidden_by_style(style)


def _is_mask(element: HtmlElement) -> bool:
    """Whether the element is hidden in one of the two ways a page holds content back until a
    script lifts it: the `hidden` attribute (a streamed placeholder) or `visibility:hidden`
    without `display:none` (a pre-hydration mask that keeps its layout).

    Anything else a page hides with — `display:none`, a zero font, a zero opacity, an offset, a
    clip — is the page taking the text out, not holding it. `_is_concealed` is true of all of
    them; this is true of the two that `SHIELD_SHARE` may forgive.
    """
    if element.get("hidden") is not None:
        return True
    style = element.get("style")
    if not style:
        return False
    declared = _cascaded(style)
    return _keyword(declared.get("visibility")) in ("hidden", "collapse") and (
        _keyword(declared.get("display")) != "none"
    )


def _is_removed_outright(node: object) -> bool:
    """Comments, dropped tags and `aria-hidden` subtrees: removed whatever the page's size and
    whatever else it hides, because none of them is a way of holding content back."""
    if isinstance(node, HtmlComment):
        return True
    if not isinstance(node, HtmlElement):
        return False
    return (isinstance(node.tag, str) and node.tag.casefold() in DROPPED_TAGS) or _is_aria_hidden(
        node
    )


def _text_length(element: HtmlElement) -> int:
    """The characters of text under `element`, whitespace collapsed, so that a region and the
    whole document are measured the same way however either is indented."""
    return len(" ".join("".join(element.itertext()).split()))


_SURROGATE: Final = re.compile("[\ud800-\udfff]")
"""The code points no UTF-8 document can hold and `lxml` refuses outright.

A lone surrogate is possible in a Python string — `errors="surrogateescape"` produces them,
and so does a transcript that decoded UTF-16 by halves — and passing one to
`document_fromstring` raised `XMLSyntaxError` (*"Growing input buffer"*): the sanitiser
returned empty, the page yielded no document, and the ladder climbed to a paid rung for a
page that was entirely readable. Measured 2026-10-16, at the sanitiser's own boundary.
"""


def _normalise_characters(html: str) -> str:
    """`html` with the characters that exist only in a Python string removed.

    Two of them, and they are handled the way the parser would have handled them, not the
    way it did:

    - **A lone surrogate** (`_SURROGATE`) is removed. There is no byte encoding of one, so
      no character in the document's declared encoding it could have come from.
    - **A NUL** becomes a space, which is what `libxml2` does with one: it is not a character
      XML can carry, and dropping it outright would join the words around it, so
      `"Alpha\\x00Beta"` would read as one word. Measured on the exported text — the
      character reached the pipeline as a literal `&#0;` in the serialised tree and was read
      by `trafilatura` as `U+FFFD`, which is what this closes.

    Every other control character is left alone. `libxml2` drops what it cannot represent —
    measured, `U+0001` through `U+001F` arrive at the extractor with no trace — and
    `strip_invisible_characters` removes the category afterwards wherever the parser kept one.
    """
    return _SURROGATE.sub("", html).replace("\x00", " ")


_XML_DECLARATION: Final = re.compile(r"\A<\?xml[^>]*>")
"""What an XHTML page may begin with. `lxml` refuses a decoded string that still names an
encoding."""


def parse(html: str) -> HtmlElement | None:
    """`html` as a tree, or `None` where `lxml` finds no document in it."""
    try:
        return document_fromstring(
            _normalise_characters(_XML_DECLARATION.sub("", html)),
            parser=HTMLParser(huge_tree=True),
        )
    except Exception:
        return None


def _depth_of(tree: HtmlElement) -> int:
    """The deepest level under `tree`, walked iteratively.

    Iteratively because the tree being measured is exactly the one a recursive walk would
    overflow on: a depth of some thousands is the case this is called to detect.
    """
    deepest = 0
    stack = [(tree, 0)]
    while stack:
        node, level = stack.pop()
        if level > deepest:
            deepest = level
        for child in node:
            stack.append((child, level + 1))
    return deepest


_COLLAPSED: Final = "eulen-collapsed-wrapper"
"""The tag a redundant wrapper is renamed to before `etree.strip_tags` removes every one at
once. Not an HTML element, so no page's own markup is mistaken for a wrapper."""


def _is_redundant_wrapper(node: object) -> bool:
    """A `<div>` with no attributes and nothing in it but one `<div>`, whitespace aside."""
    if not isinstance(node, HtmlElement) or node.tag != "div" or node.attrib or len(node) != 1:
        return False
    if node.text and node.text.strip():
        return False
    child = node[0]
    return (
        isinstance(child, HtmlElement)
        and child.tag == "div"
        and not (child.tail and child.tail.strip())
    )


def _collapse_depth(tree: HtmlElement) -> int:
    """Remove every redundant wrapper (`_is_redundant_wrapper`) and return how many there were.

    **Layout, not content.** A generator that emits a component tree wraps a result in its own
    container at every level, so an article ends up inside three hundred `<div>`s that say
    nothing between them. Removing one that carries no attributes and holds nothing but the
    next `<div>` is invisible to a reader and to the extractor's heuristics — which is why it
    is safe — and it is what puts the text back inside the depth the extractor reads to.

    **A wrapper with an attribute is kept.** A `class`, an `id`, a `style` or a `hidden` is a
    statement about the element that a reader's cascade acts on, so removing that element
    would be this module changing the page rather than undoing redundant nesting: a
    `<div hidden>` round a bare `<div>` once lost its `hidden` here, and the text it hid was
    handed to the model. So is a wrapper with text in it.

    **Judged on the page as parsed, then removed in one pass.** Each wrapper is renamed to
    `_COLLAPSED` and `etree.strip_tags` unwraps all of them together, which keeps every text,
    tail and descendant where it stood. Moving one element at a time cost a walk of the moved
    subtree per move — twenty thousand nested wrappers took about twenty seconds — and the
    moves themselves dropped a wrapper's text and put its child before its earlier siblings.
    """
    wrappers = [node for node in tree.iter() if _is_redundant_wrapper(node)]
    for node in wrappers:
        node.tag = _COLLAPSED
    if wrappers:
        etree.strip_tags(tree, _COLLAPSED)
    return len(wrappers)


def _outermost(tree: HtmlElement, matches: Callable[[object], bool]) -> list[HtmlElement]:
    """The nodes `matches` holds true of that have no ancestor it holds true of, in document
    order, in one walk that does not enter a match.

    Removing an element walks its subtree, so removing every match — a nested one, then its
    ancestor — read the inner subtrees again and again, and a chain of a few thousand nested
    hidden elements cost seconds. Each outermost match takes its descendants with it.
    """
    found: list[HtmlElement] = []
    stack: list[HtmlElement] = [tree]
    while stack:
        node = stack.pop()
        if matches(node):
            found.append(node)
            continue
        stack.extend(reversed(node))
    return found


def _is_concealed_node(node: object) -> bool:
    return isinstance(node, HtmlElement) and _is_concealed(node)


def strip_hidden_elements(html: str) -> str:
    """Remove everything §21.4 names, and return the document as HTML.

    HTML in and HTML out, because the next stage is `trafilatura`, which needs markup to
    decide what is article and what is furniture. Returning text here would collapse the
    two stages and lose the boilerplate removal that is the cheapest token lever in the
    product (§10.9).

    **Two passes, because the second needs the first's result.** Comments, dropped tags and
    `aria-hidden` subtrees go unconditionally. What is left is measured, and the regions the
    page hides with a `hidden` attribute or an inline style are removed, unless the masks among
    them (`_is_mask`) together hold `SHIELD_SHARE` of it (the module docstring). Removal is
    collected before mutating: `lxml` invalidates an in-progress iteration when the tree
    changes underneath it, and a sanitiser that silently skipped every sibling of a removed
    node would leave exactly the hidden content it was asked to remove.

    **Deep nesting costs nothing here, and used to cost the page** (measured 2026-10-16).
    `libxml2` discards every text node below a depth of 255 with its default parser whatever
    `recover` says, and the tree that came back held none of the article's words. `huge_tree`
    is the parser's own opt-in past that limit, and it is safe to take here: it relaxes the
    documented limits on *XML entity expansion*, and this is an HTML parser that resolves no
    entities of its own.

    **And the depth is then spent, not carried** (`_collapse_depth`). The extractor behind
    this stage reads nothing below its own depth limit either — measured, `trafilatura` on a
    page of 300 nested wrappers returned zero characters however the markup was parsed — so
    recovering the text only to hand it to a reader that discards it would buy nothing. The
    wrappers are collapsed before the tree is serialised, which is what turns a page that was
    reported as offering nothing into the document it actually holds.

    A document `lxml` cannot parse at all returns empty rather than raising. That is the
    honest outcome: unparseable markup is not a document, the caller records `error`, and
    passing the raw bytes through on a parse failure would be a hole precisely where
    deliberately malformed markup is most likely.
    """
    tree = parse(html)
    if tree is None:
        return ""

    # Every node's Python object is held while the tree is worked on, and let go last first.
    # `lxml` frees an object nothing holds by walking up its ancestors, and one whose ancestors
    # are gone by walking its descendants, so making and discarding one per node, as every walk
    # below would, or letting go of a removed subtree from the top, costs the depth per node:
    # twenty thousand nested elements took seconds a walk.
    held = list(tree.iter())
    try:
        if len(held) > MAX_ELEMENTS:
            raise UnreadableMarkupError(f"{len(held)} nodes, above {MAX_ELEMENTS}")
        if _depth_of(tree) >= MAX_PARSED_NESTING:
            # The depth reached is the parser's, not the page's, where a build stopped at its
            # limit; so the message says only that it is at least this deep.
            raise UnreadableMarkupError(
                f"nested at least {MAX_PARSED_NESTING} levels deep as written, beyond what is "
                "read whole"
            )
        return _strip(tree)
    finally:
        while held:
            held.pop()


def _strip(tree: HtmlElement) -> str:
    """`strip_hidden_elements` on a parsed tree."""
    if not _drop(_outermost(tree, _is_removed_outright)):
        return ""

    outermost = _outermost(tree, _is_concealed_node)
    if outermost:
        masks = {node for node in outermost if _is_mask(node)}
        total = _text_length(tree)
        hidden = sum(_text_length(node) for node in masks)
        if total and hidden / total >= SHIELD_SHARE:
            logger.info(
                "A page that hides most of its text was kept, not emptied",
                extra={
                    "sanitize_hidden_share": round(hidden / total, 3),
                    "sanitize_hidden_regions": len(masks),
                },
            )
            # A kept mask is kept as a mask; what it hides inside itself in any other way is
            # still concealment, and goes.
            outermost = [node for node in outermost if node not in masks]
            for mask in masks:
                for child in mask:
                    outermost.extend(_outermost(child, _is_concealed_node))
        if not _drop(outermost):
            return ""

    if _depth_of(tree) >= DEEP_NESTING_LEVELS:
        collapsed = _collapse_depth(tree)
        logger.info(
            "A deeply nested page was collapsed before extraction",
            extra={"sanitize_collapsed_wrappers": collapsed},
        )
        depth = _depth_of(tree)
        if depth > MAX_NESTING:
            raise UnreadableMarkupError(f"nested {depth} levels deep, above {MAX_NESTING}")

    return str(tostring(tree, encoding="unicode"))


def _drop(nodes: list[HtmlElement]) -> bool:
    """Remove each node and its subtree, keeping the text that follows it. `False` when a node
    is the root of the document, which cannot be removed from above.

    `drop_tree` rather than `remove`, because `remove` discards the element's tail text — the
    characters *between* it and its next sibling, which belong to the parent and are ordinary
    visible prose. Dropping a hidden `<span>` must not take the sentence that followed it with
    it. A document whose root is removed has no visible content by its own account, so the
    caller returns empty.
    """
    for node in nodes:
        if node.getparent() is None:
            return False
        node.drop_tree()
    return True


# ------------------------------------------------------------------- characters ---

ORTHOGRAPHIC_CHARACTERS: Final[frozenset[str]] = frozenset(
    {
        "\u200c",  # ZERO WIDTH NON-JOINER — keeps a Persian plural suffix from joining its stem
        "\u200d",  # ZERO WIDTH JOINER — forces a joining form Arabic-script text depends on
        "\u200e",  # LEFT-TO-RIGHT MARK
        "\u200f",  # RIGHT-TO-LEFT MARK
        "\u061c",  # ARABIC LETTER MARK
        "\u06dd",  # ARABIC END OF AYAH — drawn
        "\u070f",  # SYRIAC ABBREVIATION MARK — drawn
        "\u08e2",  # ARABIC DISPUTED END OF AYAH — drawn
        *(chr(code) for code in range(0x0600, 0x0606)),  # ARABIC NUMBER SIGN … NUMBER MARK ABOVE
        *(chr(code) for code in range(0x0890, 0x0892)),  # ARABIC POUND / PIASTRE MARK ABOVE
    }
)
"""The format (`Cf`) characters that carry meaning in the scripts §22.1 makes equal, and so
the only ones that are not removed.

The first group is the joiners and directional marks; the second is the format characters
Arabic *draws* — a number sign before a numeral, the end-of-ayah ornament in Quranic text.
What is deliberately absent is as load-bearing as what is here: the bidirectional
**overrides, embeddings and isolates** (`U+202A`–`U+202E`, `U+2066`–`U+2069`), whose only
remaining use in fetched content is making a human read something other than what the model
does, and the invisible operators (`U+2061`–`U+2064`) and tag characters (`U+E0000` block)
used to smuggle text past a reviewer."""

_ALSO_INVISIBLE: Final[frozenset[str]] = frozenset(
    {
        "\u2028",  # LINE SEPARATOR (Zl)
        "\u2029",  # PARAGRAPH SEPARATOR (Zp)
        "\u115f",  # HANGUL CHOSEONG FILLER (Lo) — blank by design
        "\u1160",  # HANGUL JUNGSEONG FILLER (Lo)
        "\u3164",  # HANGUL FILLER (Lo)
        "\uffa0",  # HALFWIDTH HANGUL FILLER (Lo)
        "\u17b4",  # KHMER VOWEL INHERENT AQ (Mn) — invisible
        "\u17b5",  # KHMER VOWEL INHERENT AA (Mn) — invisible
        "\u180b",  # MONGOLIAN FREE VARIATION SELECTORS (Mn)
        "\u180c",
        "\u180d",
        "\u180f",
    }
)
"""Invisible characters that are not format characters, so a category test cannot reach them:
two separators and a handful of blank fillers and selectors. The variation selectors are
handled by range below."""

PRESERVED_CONTROLS: Final[frozenset[str]] = frozenset({"\t", "\n", "\r"})
"""The three control characters that are whitespace and mean it."""

_EMOJI_SELECTORS: Final[frozenset[str]] = frozenset({"\ufe0e", "\ufe0f"})
"""Text and emoji presentation selectors: the two variation selectors with a use in ordinary
prose (a heart drawn as text or as an emoji). Kept, because the only information they can
carry is one bit, and stripping them changes how a student's own symbols are drawn."""


def _is_variation_selector(character: str) -> bool:
    code = ord(character)
    return (0xFE00 <= code <= 0xFE0F and character not in _EMOJI_SELECTORS) or (
        0xE0100 <= code <= 0xE01EF
    )


def _is_removable(character: str) -> bool:
    if character in PRESERVED_CONTROLS or character in ORTHOGRAPHIC_CHARACTERS:
        return False
    if character in _ALSO_INVISIBLE or _is_variation_selector(character):
        return True
    return unicodedata.category(character) in ("Cc", "Cf")


def strip_invisible_characters(text: str) -> str:
    """Remove zero-width padding, bidi controls, tag characters and control characters
    (§21.4), by Unicode category.

    Runs on **text**, after extraction, rather than on markup — these characters are content
    rather than structure. Control characters are identified by category `Cc` rather than by
    an ASCII range, which also removes the C1 block (`U+0080`–`U+009F`) that a mis-decoded
    Windows-1252 page is full of; format characters by category `Cf`, which is what makes the
    rule cover the Unicode tag block, the invisible operators and any character the standard
    adds to the category later. Tab, newline and carriage return are kept: they are
    whitespace, and removing them would join sentences that a chunker needs to keep apart.
    The orthographic exceptions are `ORTHOGRAPHIC_CHARACTERS`.
    """
    return "".join(character for character in text if not _is_removable(character))


def is_blank(text: str) -> bool:
    """Whether a reader would see nothing in `text`: only spaces, characters
    `strip_invisible_characters` removes, and the joiners and direction marks it keeps, which
    shape the words around them and are nothing alone."""
    return all(
        character.isspace() or character in "\u061c\u200c\u200d\u200e\u200f"
        for character in strip_invisible_characters(text)
    )


_PROTECTED_ORDER: Final = tuple(sorted(ORTHOGRAPHIC_CHARACTERS))
_PROTECT_PATTERN: Final = re.compile("[" + "".join(_PROTECTED_ORDER) + "]")


def protect_orthography(markup: str) -> tuple[str, str]:
    """Carry the orthographic format characters across an extractor that deletes them.

    Returns the markup with each protected character replaced by an ASCII token, and the
    random key those tokens carry. The key is drawn per call: a page cannot contain a token
    it has not seen, so it cannot forge a character into the output or collide with one.
    Pair with `restore_orthography` on whatever the extractor returns.
    """
    key = secrets.token_hex(6)
    index = {character: position for position, character in enumerate(_PROTECTED_ORDER)}
    protected = _PROTECT_PATTERN.sub(lambda match: f"zq{key}x{index[match.group()]}q", markup)
    return protected, key


def restore_orthography(text: str, key: str) -> str:
    """Put back the characters `protect_orthography` carried through."""
    pattern = re.compile(rf"zq{re.escape(key)}x(\d+)q")
    return pattern.sub(lambda match: _PROTECTED_ORDER[int(match.group(1))], text)


def sanitize(html: str) -> str:
    """§21.4's sanitisation stage: hidden elements out, markup preserved.

    The character-level pass is deliberately *not* here — it belongs after extraction, and
    `boundary.py` is what sequences the two so the fixed pipeline order lives in exactly one
    place rather than being implied by which function calls which.
    """
    return strip_hidden_elements(html)


__all__ = [
    "DEEP_NESTING_LEVELS",
    "DROPPED_TAGS",
    "MAX_ELEMENTS",
    "MAX_NESTING",
    "MAX_PARSED_NESTING",
    "OFFSCREEN_PX",
    "ORTHOGRAPHIC_CHARACTERS",
    "PRESERVED_CONTROLS",
    "SHIELD_SHARE",
    "TINY_TEXT_PX",
    "UnreadableMarkupError",
    "hidden_by_style",
    "is_blank",
    "parse",
    "protect_orthography",
    "restore_orthography",
    "sanitize",
    "strip_hidden_elements",
    "strip_invisible_characters",
]
