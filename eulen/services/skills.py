"""Skills — the instruction bundles Eulen authors, owns and applies to a student's work (§15).

## Model Experience

**Model-visible text:** two kinds, and nothing else. **A skill's `body`**, for each skill applied
to a piece of work, folded ahead of the student's own request by `fold` exactly as though the
student had typed it (§15.2) — on that work's own requests and no other. **The skill menu**
(`MENU`, or `CHAT_MENU` for the chat router) with `selection_clause`: on a selection call
(`selection_request`, after region A and the student's request, with `SELECTION_INSTRUCTION`), and
inside the chat router's instruction (`knowledge/routing.py`) and Deep Research's planning
instruction (`agent/deep_research.py`), which pick skills on the call they already make.

**Token effect:** measured with `inference/tokens.py` (2026-11-13): a citation-style body is 468 to
550 tokens, paid on each request of the work it applies to and on none other. Teach-back's is 207
(2026-12-23) and applies to chat answers only. At most one skill per category applies, so a chat
answer carries at most two bodies (`CHAT_WORST_CASE_TOKENS`, 750) and any other work one. The
router reads `CHAT_MENU`, 27 tokens more than the menu, and 23 more of selection rule. The menu is
174 tokens and the selection rule 86 (up to 108 with a previous answer's skill named), paid on
every router call and every Deep Research plan whose student left a category free, and on none
whose student chose a skill in every category (`selectable`). A selection call's trailing message
is 276 tokens — the instruction, the menu and the rule — behind region A and the student's request
(at most `SELECTION_CONTENT_CHARACTERS`), and it answers with a short list of identifiers at the
internal reasoning level.

**KV cache effect:** none on any shared prefix. A body is folded into the work's own request,
after region A and any history, so nothing in front of it changes; the menu and the clause ride
trailing messages, which are never part of a reused prefix, and both are fixed per deployment, so
two calls that carry them carry the same bytes.

---

**The library is code, and only Eulen writes it** (founder decision 2026-11-12, §32.112). Every
skill is declared below, reviewed like any other model-visible text, and versioned with the code
that applies it; no student can create, edit or delete one, every plan has all of them, and there
is no table to seed or keep in step. A body is never sent to a client: a student sees a skill's
name and description, and Eulen's instruction stays Eulen's.

**One active skill per category, from every source, decided here alone** (§15.6). A student's
explicit choice, the model's automatic pick and a skill loaded mid-run all pass through `resolve`,
`combine` or `load`: two explicit skills in one category are refused (`SkillConflictError`), an
automatic pick never displaces an explicit one, and a later load into a taken category is refused
while the skill already there stays. No channel decides exclusivity on its own, so no channel can
decide it differently.

**A skill grants nothing** (§15.2, §32.50). Its body is ordinary user-role content in the work's
own request; nothing here touches tool selection, a reasoning level, a retrieval decision or an
entitlement, and the tool set a request is offered is the same with every skill active or none.

**Automatic selection degrades, it never fails the work.** A selection call that the provider
cannot answer, or answers with something unusable, leaves the work to run with the student's own
choices; an identifier the model invents is dropped rather than trusted. Only a credit refusal
propagates, because it refuses the work itself — except from a task run, whose own call answers
the same refusal more gently than failing, and which therefore keeps the task's own skills and
goes on (`agent.tasks`).
"""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Final

from pydantic import BaseModel, Field, StringConstraints

from eulen.accounts import errors
from eulen.accounts.copy import LocalisedText
from eulen.accounts.ledger import Purpose
from eulen.accounts.models import Language
from eulen.inference.client import HoldExhaustedError, InferenceError, InferenceRequest
from eulen.inference.metered import Turn
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import ReasoningLevels, effort_for
from eulen.inference.tokens import count_text
from eulen.inference.wire import Message

logger = logging.getLogger(__name__)


class SkillCategory(StrEnum):
    """A family of skills of which at most one is active on any piece of work (§15.6).

    The values are the API's spelling and the order below is the order a request carries its
    skills in, so a category added later is a member here, a `Category` in `CATEGORIES`, and the
    skills that belong to it.
    """

    CITATION_STYLE = "citation_style"
    STUDY_METHOD = "study_method"


@dataclass(frozen=True, slots=True)
class Category:
    """One category as a student sees it."""

    id: SkillCategory
    name: LocalisedText

    chat_only: bool = False
    """Whether its skills apply to a conversation and to nothing else. A way of studying together
    takes turns; a report, a Council answer, a draft, a card set or a task run takes none, so none
    of them is offered these skills, and a request that names one there is refused."""


@dataclass(frozen=True, slots=True)
class Skill:
    """One skill: what a student sees of it, how they reach it, and what the model is told."""

    id: str
    """The skill's stable identifier, and the slash command a client offers for it (`/apa`).
    Lower-case, so a client never has to say whether `/APA` is the same command."""

    category: SkillCategory
    name: LocalisedText
    description: LocalisedText
    """One sentence a student reads before choosing it — in the menu too, in English."""

    intents: tuple[str, ...]
    """The phrases, in either language, that `match` reads as asking for this skill. Matched as
    whole words, case- and form-insensitively (`normalise`)."""

    body: str
    """The instruction the model is given. Model-visible; never sent to a client."""


# ------------------------------------------------------------------------------ library ---

CATEGORIES: Final[tuple[Category, ...]] = (
    Category(
        id=SkillCategory.CITATION_STYLE,
        name=LocalisedText(en="Citation style", ar="أسلوب التوثيق"),
    ),
    Category(
        id=SkillCategory.STUDY_METHOD,
        name=LocalisedText(en="Study method", ar="طريقة الدراسة"),
        chat_only=True,
    ),
)

_SOURCE_RULES: Final = (
    "Two rules come before the style. Where this work quotes numbered passages it was given, "
    "follow the instructions for those passages exactly: a passage's bracketed number goes "
    "straight after the words quoted from it, because that is how each quotation is checked, "
    "and nowhere else, except that in a style whose reference list is numbered, the passage's "
    "own entry starts with it and gives the title the material shows for it. Those passages "
    "are listed for the person already, so list them yourself only if the person asks. And "
    "never invent a bibliographic detail: use only the "
    "authors, dates, titles, publishers, volumes, issues, pages, URLs and DOIs that appear in "
    "the material or that the person gave you, and where one is missing, follow the style's "
    "own rule for a missing element instead of guessing. Apply the style to how you name "
    "sources in your own sentences and to every citation, reference list or bibliography the "
    "student gives you or asks for."
)
"""What every citation style shares, and why it is stated before the style rather than left to it.

**The passage marker is a machine contract, and a style must never displace it.** A grounded
answer's `"quote" [n]` is what §10.12 verifies (`knowledge/passages.CITATION_INSTRUCTION`), and a
number written anywhere else is removed before a student reads it (`citations.strip_bare`). A
style that told the model to cite every paraphrase would produce exactly the numbers that are
stripped, so the style governs everything around the marker and never the marker itself. **The one
other place a number survives is a numbered reference list's label** (founder decision 2026-11-13,
§32.112): it is kept where it starts the line, a verified quotation carries it, and the line names
the passage's title — so the rule asks for exactly that, the title as the passage block shows it.

**Retrieved passages carry a title and a page and nothing else.** A reference list built from them
would be authors and dates the model invented, which is §2.3's fabrication rule broken in the
student's bibliography — the place they are most likely to copy it from. So a missing element is
the style's own missing-element rule (`n.d.`, a title in the author's place), never a guess."""

LIBRARY: Final[tuple[Skill, ...]] = (
    Skill(
        id="apa",
        category=SkillCategory.CITATION_STYLE,
        name=LocalisedText(en="APA 7", ar="نظام APA (الإصدار السابع)"),
        description=LocalisedText(
            en="Author–date citations and a References list, common in psychology, education "
            "and the social sciences.",
            ar="توثيق بالمؤلف والسنة مع قائمة مراجع، شائع في علم النفس والتربية والعلوم "
            "الاجتماعية.",
        ),
        intents=(
            "apa",
            "american psychological association",
            "جمعية علم النفس الأمريكية",
        ),
        body=(
            "Write every citation and reference in APA Style, 7th edition. In the text, cite "
            "author and year: narrative, Smith (2020) found; parenthetical, (Smith, 2020). Join "
            'two authors with "&" in parentheses and "and" in prose, (Smith & Lee, 2020); shorten '
            'three or more to the first author and "et al." from the first citation, (Smith et '
            "al., 2020). A direct quotation adds its page, (Smith, 2020, p. 14), or a paragraph "
            "number for unpaginated work, (Smith, 2020, para. 3). With no author, the title "
            "takes the author's place, italic for a work that stands alone and in quotation "
            "marks for part of one; with no date, write n.d. The reference list is headed "
            "References, alphabetical by first author's surname, with a hanging indent, and "
            "holds every source cited and no other:\n"
            "- Journal article: Smith, J. A., & Lee, K. (2020). Title of the article in sentence "
            "case. *Journal Title in Title Case*, *12*(3), 45–67. https://doi.org/10.xxxx\n"
            "- Book: Smith, J. A. (2020). *Title of the book in sentence case* (2nd ed.). "
            "Publisher.\n"
            "- Chapter: Smith, J. A. (2020). Title of the chapter. In K. Lee (Ed.), *Title of "
            "the book* (pp. 45–67). Publisher.\n"
            "- Web page: Author or Organization. (2020, May 4). *Title of the page*. Site Name. "
            "https://example.org\n\n" + _SOURCE_RULES
        ),
    ),
    Skill(
        id="mla",
        category=SkillCategory.CITATION_STYLE,
        name=LocalisedText(en="MLA 9", ar="نظام MLA (الإصدار التاسع)"),
        description=LocalisedText(
            en="Author–page citations and a Works Cited list, common in literature, languages "
            "and the humanities.",
            ar="توثيق بالمؤلف ورقم الصفحة مع قائمة الأعمال المستشهد بها، شائع في الأدب واللغات "
            "والعلوم الإنسانية.",
        ),
        intents=(
            "mla",
            "modern language association",
            "جمعية اللغة الحديثة",
            "جمعية اللغات الحديثة",
        ),
        body=(
            "Write every citation and the list of sources in MLA style, 9th edition. In the "
            "text, cite the author's surname and the page with no comma, (Smith 14), or name "
            "the author in your sentence and give the page alone, (14). Two authors: (Smith and "
            "Lee 14); three or more: (Smith et al. 14). Cite a source with no page by author "
            "alone, and one with no author by a shortened title styled as in the list. The list "
            "is headed Works Cited, alphabetical, with a hanging indent, and holds every source "
            "cited and no other. Each entry gives MLA's core elements in order, each followed by "
            "its punctuation — Author. Title of source. Title of container, Other contributors, "
            "Version, Number, Publisher, Publication date, Location. — and leaves out any "
            "element the source does not have. Three or more authors are the first followed by "
            '"et al."\n'
            '- Journal article: Smith, Jane, and Kim Lee. "Title of the Article." *Journal '
            "Title*, vol. 12, no. 3, 2020, pp. 45–67. https://doi.org/10.xxxx.\n"
            "- Book: Smith, Jane. *Title of the Book*. 2nd ed., Publisher, 2020.\n"
            '- Web page: Smith, Jane. "Title of the Page." *Site Name*, 4 May 2020, '
            "example.org/page.\n\n" + _SOURCE_RULES
        ),
    ),
    Skill(
        id="chicago",
        category=SkillCategory.CITATION_STYLE,
        name=LocalisedText(
            en="Chicago (Notes & Bibliography)", ar="نظام شيكاغو (الحواشي والببليوغرافيا)"
        ),
        description=LocalisedText(
            en="Numbered notes and a Bibliography, common in history, the arts and the humanities.",
            ar="حواشٍ مرقّمة مع ببليوغرافيا، شائع في التاريخ والفنون والعلوم الإنسانية.",
        ),
        intents=(
            "chicago style",
            "chicago manual",
            "chicago manual of style",
            "chicago citation",
            "chicago citations",
            "chicago referencing",
            "chicago notes",
            "notes and bibliography",
            "notes & bibliography",
            "أسلوب شيكاغو",
            "نمط شيكاغو",
            "نظام شيكاغو",
            "توثيق شيكاغو",
            "دليل شيكاغو",
        ),
        body=(
            "Write every citation in the notes and bibliography system of The Chicago Manual of "
            "Style, 18th edition. Cite with a note number after the clause or sentence it "
            "supports, outside its punctuation, numbered consecutively through the work. Write "
            "note numbers as superscript characters (¹ ² ³), never in square brackets, and give "
            "the notes under a Notes heading at the end. A source's first note is full; later "
            "notes for it give the author's surname, a short title of up to four words and the "
            "page. A Bibliography, alphabetical by surname with a hanging indent, lists every "
            "source cited:\n"
            "- Book, note: 1. Jane Smith, *Title of the Book* (Publisher, 2020), 45.\n"
            "- Book, bibliography: Smith, Jane. *Title of the Book*. Publisher, 2020.\n"
            '- Journal article, note: 2. Jane Smith, "Title of the Article," *Journal Title* 12, '
            "no. 3 (2020): 47, https://doi.org/10.xxxx.\n"
            '- Journal article, bibliography: Smith, Jane. "Title of the Article." *Journal '
            "Title* 12, no. 3 (2020): 45–67. https://doi.org/10.xxxx.\n"
            "- Later note: 3. Smith, *Title of the Book*, 46.\n"
            "With no date, write n.d.; leave out any other element the source does not have."
            "\n\n" + _SOURCE_RULES
        ),
    ),
    Skill(
        id="turabian",
        category=SkillCategory.CITATION_STYLE,
        name=LocalisedText(en="Turabian", ar="نظام تورابيان"),
        description=LocalisedText(
            en="Chicago's notes-and-bibliography style adapted for student papers, theses and "
            "dissertations.",
            ar="أسلوب شيكاغو للحواشي والببليوغرافيا مكيَّفًا لأوراق الطلبة والرسائل الجامعية.",
        ),
        intents=("turabian", "تورابيان"),
        body=(
            "Write every citation in Turabian style — A Manual for Writers of Research Papers, "
            "Theses, and Dissertations — using its notes-bibliography system unless the person "
            "asks for its author-date system. Cite with a note number after the clause or "
            "sentence it supports, outside its punctuation, numbered consecutively. Write note "
            "numbers as superscript characters (¹ ² ³), never in square brackets, and give the "
            "notes under a Notes heading at the end. A source's first note is full; later notes "
            "give the author's surname, a short title and the page, and never ibid. A "
            "Bibliography, alphabetical by surname with a hanging indent, lists every source "
            "cited:\n"
            "- Book, note: 1. Jane Smith, *Title of the Book* (City: Publisher, 2020), 45.\n"
            "- Book, bibliography: Smith, Jane. *Title of the Book*. City: Publisher, 2020.\n"
            '- Journal article, note: 2. Jane Smith, "Title of the Article," *Journal Title* 12, '
            "no. 3 (2020): 47.\n"
            '- Journal article, bibliography: Smith, Jane. "Title of the Article." *Journal '
            "Title* 12, no. 3 (2020): 45–67.\n"
            "- Later note: 3. Smith, *Title of the Book*, 46.\n"
            "In the author-date system, cite (Smith 2020, 45) and list the sources under "
            "References. With no date, write n.d.; leave out any other element the source does "
            "not have.\n\n" + _SOURCE_RULES
        ),
    ),
    Skill(
        id="ieee",
        category=SkillCategory.CITATION_STYLE,
        name=LocalisedText(en="IEEE", ar="نظام IEEE"),
        description=LocalisedText(
            en="Numbered citations in square brackets and a numbered reference list, common "
            "in engineering and computing.",
            ar="إحالات مرقّمة بين أقواس معقوفة مع قائمة مراجع مرقّمة، شائع في الهندسة والحوسبة.",
        ),
        intents=("ieee",),
        body=(
            "Write every citation and reference in IEEE style. Cite with a number in square "
            "brackets inside the sentence, before its punctuation, [1], numbered in the order "
            "sources are first cited and reused whenever a source is cited again; cite several "
            "as [1], [3], a run as [2]–[5], and a page as [1, p. 14]. Where this work quotes "
            "numbered passages, those passage numbers are the citation numbers. The reference "
            "list is headed References and gives the sources in numerical order, each entry "
            "starting with its number in square brackets, authors written with initials first, "
            "and the first author followed by et al. when there are more than six:\n"
            '- Journal article: [1] J. A. Smith and K. Lee, "Title of the article," *Abbrev. '
            "Journal Title*, vol. 12, no. 3, pp. 45–67, May 2020, doi: 10.xxxx.\n"
            "- Book: [2] J. A. Smith, *Title of the Book*, 2nd ed. City, Country: Publisher, "
            "2020.\n"
            '- Conference paper: [3] J. A. Smith, "Title of the paper," in *Proc. Conference '
            "Name*, City, Country, 2020, pp. 45–50.\n"
            '- Web page: [4] Author or Organization, "Title of the page." Site Name. Accessed: '
            "May 4, 2020. [Online]. Available: https://example.org\n"
            "Leave out any element the source does not have.\n\n" + _SOURCE_RULES
        ),
    ),
    Skill(
        id="harvard",
        category=SkillCategory.CITATION_STYLE,
        name=LocalisedText(en="Harvard", ar="نظام هارفارد"),
        description=LocalisedText(
            en="Author–date citations and an alphabetical reference list, used across many "
            "disciplines.",
            ar="توثيق بالمؤلف والسنة مع قائمة مراجع مرتبة أبجديًا، مستخدم في تخصصات كثيرة.",
        ),
        intents=(
            "harvard style",
            "harvard referencing",
            "harvard reference",
            "harvard references",
            "harvard citation",
            "harvard citations",
            "harvard system",
            "أسلوب هارفارد",
            "نمط هارفارد",
            "نظام هارفارد",
            "توثيق هارفارد",
        ),
        body=(
            "Write every citation and reference in the Harvard author–date style. In the text, "
            "cite surname and year: narrative, Smith (2020) argues; parenthetical, (Smith 2020), "
            "or (Smith 2020, p. 14) for a quotation or a specific point. Two authors: (Smith and "
            "Lee 2020); three or more: (Smith et al. 2020). Tell apart one author's sources from "
            "the same year with letters, (Smith 2020a). With no author use the title, and with "
            "no date write n.d. The reference list is headed References, alphabetical by "
            "surname, and holds every source cited and no other:\n"
            "- Book: Smith, J. (2020) *Title of the book*. 2nd edn. Place: Publisher.\n"
            "- Journal article: Smith, J. and Lee, K. (2020) 'Title of the article', *Journal "
            "Title*, 12(3), pp. 45–67. doi: 10.xxxx.\n"
            "- Web page: Organization (2020) *Title of the page*. Available at: "
            "https://example.org (Accessed: 4 May 2020).\n"
            "Harvard varies between institutions: where the person names their institution's "
            "version or gives an example of it, follow that.\n\n" + _SOURCE_RULES
        ),
    ),
    Skill(
        id="teach-back",
        category=SkillCategory.STUDY_METHOD,
        name=LocalisedText(en="Teach-back", ar="اشرحها بنفسك"),
        description=LocalisedText(
            en="You explain a topic in your own words, and Eulen finds what is missing.",
            ar="تشرح الموضوع بكلماتك، ويجد Eulen ما ينقص شرحك.",
        ),
        intents=(
            "teach-back",
            "teach back",
            "teach it back",
            "check my explanation",
            "explain it back",
            "explain it to you",
            "feynman technique",
            "feynman method",
            "اشرحها بنفسي",
            "أشرح لك",
            "سأشرح لك",
            "راجع شرحي",
            "صحح شرحي",
            "تقنية فاينمان",
            "طريقة فاينمان",
        ),
        body=(
            "The person is learning by teaching: they explain, and you listen for what is "
            "missing. If they have not explained it yet, ask them to, in their own words, as if "
            "to someone who has never met it, and say in one line what to cover. Do not explain "
            "it for them first. Once they have explained, say in a sentence what they got right, "
            "then take the one gap or mistake that matters most, point to their own words, and "
            "ask one question that lets them find it themselves. Ask one question at a time, and "
            "give the answer only when they ask for it or have tried twice. Where this work has "
            "numbered passages, check what they said against those and follow the instructions "
            "for quoting them. When the explanation holds, say so plainly and name anything "
            "worth going back over. Where you are told what the course's students should be able "
            "to do by the end, hold the explanation to that. "
            "Never praise what is wrong, and never call an explanation "
            "complete while something important is missing from it."
        ),
    ),
)
"""Eulen's skill library (founder decision 2026-11-12: citation styles first; the study-method
category, with teach-back alone in it, 2026-12-22).

**The examples are templates, and say so by their content.** `Smith`, `10.xxxx` and
`example.org` are placeholders a model reads as the shape of an entry; none names a real work, so
none can leak into an answer as though it were a source."""

SKILL_ID_PATTERN: Final = re.compile(r"[a-z][a-z0-9-]{1,31}")
"""An identifier's shape: what a client types after `/`, so lower-case, no spaces, short."""

DESCRIPTION_MAX_CHARACTERS: Final = 160
"""The most a description may say, in either language: it is one line of a menu, and the menu
is read by the router on every turn."""

BODY_MAX_CHARACTERS: Final = 2_500
"""The most a body may say. Every request a skill applies to pays for it, and a chat turn reserves
room for the largest body of every category before it is answered (`worst_case`)."""

SELECTION_CONTENT_CHARACTERS: Final = 4_000
"""How much of a student's request a selection call reads. Enough for any request's opening — where
a student says what they want done — and a bound on what an auxiliary call can cost."""


type SkillChoice = Annotated[
    tuple[Annotated[str, StringConstraints(min_length=1, max_length=32)], ...],
    Field(max_length=8),
]
"""A request's skills, as every route that takes them declares the field: identifiers from
`GET /v1/skills`, a handful at most. Bounded here so a body cannot carry an arbitrary list;
whether each exists and whether two collide is `checked`'s, which answers with the typed `422`s."""


class LibraryError(ValueError):
    """The library declared above breaks one of its own rules. Raised at import, so a release
    with a malformed library never starts."""


def normalise(text: str) -> str:
    """`text` as intent matching compares it: NFKC, case-folded, Arabic letter forms unified,
    marks and the tatweel removed, whitespace collapsed.

    Unifying the alef and yeh forms is what lets `أسلوب` and `اسلوب` — the same word typed with
    and without its hamza — match one phrase, which is how Arabic is commonly typed.
    """
    folded = unicodedata.normalize("NFKC", text).casefold()
    folded = _ARABIC_MARKS.sub("", folded)
    folded = _ALEF_FORMS.sub(_ALEF, folded).replace(_ALEF_MAKSURA, _YEH)
    return " ".join(folded.split())


_ARABIC_MARKS: Final = re.compile(f"[{chr(0x064B)}-{chr(0x0652)}{chr(0x0670)}{chr(0x0640)}]")
"""The short-vowel and other marks (U+064B–U+0652), the superscript alef (U+0670) and the tatweel
(U+0640): written by some and omitted by most, so never what tells two words apart here."""

_ALEF_FORMS: Final = re.compile(f"[{chr(0x0622)}{chr(0x0623)}{chr(0x0625)}]")
"""Alef with madda, with hamza above and with hamza below — typed as a bare alef as often as not."""

_ALEF: Final = chr(0x0627)
_ALEF_MAKSURA: Final = chr(0x0649)
_YEH: Final = chr(0x064A)

_CONJUNCTIONS_AND_PREPOSITIONS: Final = "".join(map(chr, (0x0648, 0x0641, 0x0628, 0x0644, 0x0643)))
_ARABIC_PROCLITICS: Final = (
    f"(?:[{_CONJUNCTIONS_AND_PREPOSITIONS}]{{0,2}}(?:{chr(0x0627)}{chr(0x0644)})?)"
)
"""What Arabic writes onto the front of a word — and, then, by, for, like (و ف ب ل ك), up to two
of them, then the article (ال) — so `بأسلوب` (in the style of) still contains the phrase's
`أسلوب`."""


def _intent_pattern(phrase: str) -> re.Pattern[str]:
    """`phrase` as a whole-word pattern over `normalise`d text, each Arabic word allowed the
    prefixes Arabic attaches to it. "IEEE" with three digits after it is a standard (IEEE 754),
    unless they count words."""
    words = (
        (_ARABIC_PROCLITICS if _is_arabic(word) else "") + re.escape(word)
        for word in normalise(phrase).split(" ")
    )
    number = r"[\s-](?:std\.? )?\d{3}(?!\d|[\s-]?(?:word|كلم))"
    standard = f"|{number}" if normalise(phrase) == "ieee" else ""
    return re.compile(rf"(?<!\w){r'\s+'.join(words)}(?!\w{standard})")


def _is_arabic(word: str) -> bool:
    return chr(0x0600) <= word[0] <= chr(0x06FF)


def _validated(
    categories: tuple[Category, ...], library: tuple[Skill, ...]
) -> tuple[Category, ...]:
    """Check the library's rules and return the categories in use."""
    declared = [category.id for category in categories]
    if len(declared) != len(set(declared)) or set(declared) != set(SkillCategory):
        raise LibraryError("every category is declared exactly once")
    identifiers = [skill.id for skill in library]
    if len(identifiers) != len(set(identifiers)):
        raise LibraryError("skill identifiers are unique")
    phrases: dict[str, str] = {}
    for skill in library:
        if SKILL_ID_PATTERN.fullmatch(skill.id) is None:
            raise LibraryError(f"{skill.id!r} is not a valid identifier")
        texts = (skill.name.en, skill.name.ar, skill.description.en, skill.description.ar)
        if not all(text.strip() for text in texts):
            raise LibraryError(f"{skill.id!r} has an empty name or description")
        if max(len(skill.description.en), len(skill.description.ar)) > (DESCRIPTION_MAX_CHARACTERS):
            raise LibraryError(f"{skill.id!r}'s description is too long")
        if not skill.body.strip() or len(skill.body) > BODY_MAX_CHARACTERS:
            raise LibraryError(f"{skill.id!r}'s body is empty or too long")
        if not skill.intents:
            raise LibraryError(f"{skill.id!r} has no intent phrases")
        for phrase in skill.intents:
            key = normalise(phrase)
            if not key or phrases.setdefault(key, skill.id) != skill.id:
                raise LibraryError(f"intent {phrase!r} is empty or names two skills")
    populated = {skill.category for skill in library}
    for category in categories:
        if category.id not in populated:
            raise LibraryError(f"category {category.id.value!r} has no skills")
    return categories


_CATEGORY_ORDER: Final[Mapping[SkillCategory, int]] = {
    category.id: position for position, category in enumerate(_validated(CATEGORIES, LIBRARY))
}
_BY_ID: Final[Mapping[str, Skill]] = {skill.id: skill for skill in LIBRARY}
_CHAT_ONLY: Final = frozenset(category.id for category in CATEGORIES if category.chat_only)

WORK_SKILLS: Final[tuple[Skill, ...]] = tuple(
    skill for skill in LIBRARY if skill.category not in _CHAT_ONLY
)
"""The skills any piece of work may follow: the library without its chat-only categories."""


def _offered(*, chat: bool) -> tuple[Skill, ...]:
    """The skills a conversation (`chat`) or any other piece of work may follow."""
    return LIBRARY if chat else WORK_SKILLS


def _grouped() -> dict[SkillCategory, tuple[Skill, ...]]:
    grouped: dict[SkillCategory, list[Skill]] = {category.id: [] for category in CATEGORIES}
    for skill in LIBRARY:
        grouped[skill.category].append(skill)
    return {category: tuple(found) for category, found in grouped.items()}


_MEMBERS: Final[Mapping[SkillCategory, tuple[Skill, ...]]] = _grouped()
_INTENTS: Final[tuple[tuple[re.Pattern[str], Skill], ...]] = tuple(
    (_intent_pattern(phrase), skill) for skill in LIBRARY for phrase in skill.intents
)


# ------------------------------------------------------------------------ resolution ---


class UnknownSkillError(ValueError):
    """A request named a skill the library does not have."""

    def __init__(self, identifiers: Sequence[str]) -> None:
        self.identifiers = tuple(identifiers)
        super().__init__(f"No skill is named {', '.join(map(repr, self.identifiers))}.")


class SkillConflictError(ValueError):
    """A request named two skills of one category, of which only one may be active (§15.6)."""

    def __init__(self, category: SkillCategory, identifiers: Sequence[str]) -> None:
        self.category = category
        self.identifiers = tuple(identifiers)
        super().__init__(
            f"Only one {category.value} skill can be active; the request named "
            f"{' and '.join(map(repr, self.identifiers))}."
        )


def get(identifier: str) -> Skill:
    """The skill named `identifier`, or `UnknownSkillError`."""
    skill = _BY_ID.get(identifier)
    if skill is None:
        raise UnknownSkillError((identifier,))
    return skill


def members(category: SkillCategory) -> tuple[Skill, ...]:
    """The skills of one category, in library order — what a menu lists under its heading."""
    return _MEMBERS[category]


def _ordered(chosen: Mapping[SkillCategory, Skill]) -> tuple[Skill, ...]:
    return tuple(sorted(chosen.values(), key=lambda skill: _CATEGORY_ORDER[skill.category]))


def resolve(requested: Sequence[str]) -> tuple[Skill, ...]:
    """The skills a student chose, as skills (§15.6).

    `requested` is held to the rule strictly: an identifier the library does not have is
    `UnknownSkillError`, and two in one category are `SkillConflictError` — a client that let a
    student pick both has a bug the student should not be answered around. The same identifier
    twice is one choice. What the model picks joins them through `combine`, which drops a pick in
    a category the student filled, because an explicit choice always outranks an inferred one.

    Returned in category order, so the same set always folds into the same bytes.
    """
    unknown = [identifier for identifier in requested if identifier not in _BY_ID]
    if unknown:
        raise UnknownSkillError(unknown)
    chosen: dict[SkillCategory, Skill] = {}
    for identifier in dict.fromkeys(requested):
        skill = _BY_ID[identifier]
        held = chosen.get(skill.category)
        if held is not None:
            raise SkillConflictError(skill.category, (held.id, skill.id))
        chosen[skill.category] = skill
    return _ordered(chosen)


def checked(requested: Sequence[str], *, chat: bool = False) -> tuple[Skill, ...]:
    """`resolve(requested)` at an API boundary: the student's choice as skills, or the typed
    `422` every route answers a bad choice with (`unknown_skill`, `skill_conflict`, §26.3).

    A chat-only skill is `unknown_skill` everywhere but in a conversation (`chat`)."""
    try:
        chosen = resolve(requested)
        if elsewhere := [skill.id for skill in chosen if skill not in _offered(chat=chat)]:
            raise UnknownSkillError(elsewhere)
        return chosen
    except UnknownSkillError as unknown:
        raise errors.unknown_skill(unknown.identifiers) from unknown
    except SkillConflictError as conflict:
        raise errors.skill_conflict(conflict.category.value, conflict.identifiers) from conflict


def recall(stored: Iterable[str]) -> tuple[Skill, ...]:
    """The skills a stored row names, read back leniently.

    For identifiers written earlier — a queued turn, a task, a resumed run — rather than sent now:
    a skill Eulen has since retired is skipped and logged rather than failing work the student
    already asked for, and a category named twice keeps its first. A request arriving now goes
    through `resolve`, which refuses both.
    """
    chosen: dict[SkillCategory, Skill] = {}
    for identifier in stored:
        skill = _BY_ID.get(identifier)
        if skill is None:
            logger.warning(
                "A stored skill is no longer in the library", extra={"skill": identifier}
            )
            continue
        chosen.setdefault(skill.category, skill)
    return _ordered(chosen)


def automatic(named: Iterable[str], *, chat: bool = False) -> tuple[Skill, ...]:
    """What a model named, as skills: unknown names dropped, the first per category kept, and a
    chat-only skill dropped from any other work.

    The model's answer is a suggestion read against the library, never trusted as an identifier —
    an invented name, a different case or stray whitespace must not make the work fail or apply
    something nobody wrote.
    """
    chosen: dict[SkillCategory, Skill] = {}
    for name in named:
        skill = _BY_ID.get(name.strip().casefold().lstrip("/"))
        if skill is not None and skill in _offered(chat=chat):
            chosen.setdefault(skill.category, skill)
    return _ordered(chosen)


def combine(chosen: Sequence[Skill], picked: Sequence[Skill]) -> tuple[Skill, ...]:
    """A piece of work's skills once the model has spoken: `chosen` — the student's, already
    checked or read back (`checked`, `recall`) — then what the model `picked`, already read
    against the library (`automatic`, `select`), for any category still free (§15.6).
    The one merge every channel makes, so none can rank the two sources differently."""
    held: dict[SkillCategory, Skill] = {}
    for skill in (*chosen, *picked):
        held.setdefault(skill.category, skill)
    return _ordered(held)


def identifiers(skills: Iterable[Skill]) -> list[str]:
    """The identifiers of `skills`, in their order — what a row stores and a response returns."""
    return [skill.id for skill in skills]


class LoadStatus(StrEnum):
    """What asking for a skill mid-run did (§15.6)."""

    LOADED = "loaded"
    ALREADY_ACTIVE = "already_active"
    CATEGORY_TAKEN = "category_taken"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class LoadOutcome:
    status: LoadStatus
    active: tuple[Skill, ...]
    """The skills active after the request — unchanged unless `status` is `LOADED`."""

    skill: Skill | None = None
    """The skill asked for, where the library has it."""

    occupant: Skill | None = None
    """The skill already holding the category, when `status` is `CATEGORY_TAKEN`."""


def load(active: Sequence[Skill], identifier: str) -> LoadOutcome:
    """Add one skill to work already running, under the one-per-category rule (§15.6).

    The skill already active in a category stays: it has been applied to everything written so
    far, and swapping it mid-run would leave work half in one style and half in another. No run
    is a conversation, so a chat-only skill is unknown to it.
    """
    current = _ordered({skill.category: skill for skill in active})
    skill = _BY_ID.get(identifier.strip().casefold().lstrip("/"))
    if skill is None or skill not in WORK_SKILLS:
        return LoadOutcome(LoadStatus.UNKNOWN, current)
    if skill in current:
        return LoadOutcome(LoadStatus.ALREADY_ACTIVE, current, skill)
    held = {active_skill.category: active_skill for active_skill in current}
    occupant = held.get(skill.category)
    if occupant is not None:
        return LoadOutcome(LoadStatus.CATEGORY_TAKEN, current, skill, occupant)
    held[skill.category] = skill
    return LoadOutcome(LoadStatus.LOADED, _ordered(held), skill)


def worst_case(requested: Sequence[Skill], *, chat: bool = False) -> tuple[Skill, ...]:
    """`requested` plus, for every category it leaves free and this work may use, that category's
    longest body in tokens.

    What a piece of work must have room for before automatic selection has run: the most it can
    carry once it has. Used to size a hold and to check a chat turn's floor (§8.4) before the
    router has spoken, so a pick the router makes can never be what pushes a turn past it.
    Longest in *tokens*, because tokens are what a floor and a hold measure — the longest body in
    characters is not the most expensive one (APA's is shorter than Turabian's and costs more).
    """
    chosen: dict[SkillCategory, Skill] = {skill.category: skill for skill in requested}
    filled = frozenset(chosen)
    for skill in _offered(chat=chat):
        if skill.category in filled:
            continue
        held = chosen.get(skill.category)
        if held is None or _BODY_TOKENS[skill.id] > _BODY_TOKENS[held.id]:
            chosen[skill.category] = skill
    return _ordered(chosen)


_BODY_TOKENS: Final[Mapping[str, int]] = {skill.id: count_text(skill.body) for skill in LIBRARY}
"""Each body's token count, measured once at import with the request path's own tokenizer."""


def fold(skills: Sequence[Skill], content: str) -> str:
    """`content` with each skill's instruction ahead of it — as though the student had typed it
    (§15.2). With no skills, `content` exactly."""
    if not skills:
        return content
    return "\n\n".join((*(skill.body for skill in skills), content))


WORST_CASE_TOKENS: Final = count_text(fold(worst_case(()), ""))
"""The most skill text any request outside a conversation can carry, in tokens: the longest body of
every category it may use, folded. What a hold adds for a call whose skills are not yet known when
it is sized — a Deep Research report, a Council deliberation, a draft — so a skill chosen later is
never what the hold fails to cover."""

CHAT_WORST_CASE_TOKENS: Final = count_text(fold(worst_case((), chat=True), ""))
"""The same for a chat answer, which may follow a chat-only skill as well."""


# ---------------------------------------------------------------------- the menu ---


def _menu(*, chat: bool) -> str:
    lines = ["Skills you can apply, one per category at most (identifier — what it is):"]
    for category in CATEGORIES:
        if category.chat_only and not chat:
            continue
        lines.append(f"{category.name.en}:")
        lines.extend(
            f"- {skill.id} — {skill.name.en}: {skill.description.en}"
            for skill in _MEMBERS[category.id]
        )
    return "\n".join(lines)


MENU: Final = _menu(chat=False)
"""Every skill a piece of work may follow, as a model chooses between them. Fixed per deployment,
in library order."""

CHAT_MENU: Final = _menu(chat=True)
"""`MENU` with the chat-only categories after it: what the router chooses from."""

CHAT_MENU_DIGEST: Final = hashlib.sha256(CHAT_MENU.encode("utf-8")).hexdigest()[:16]
"""A short fingerprint of `CHAT_MENU`, for a cache key that must not outlive a library change."""

_SELECTION_RULE: Final = (
    "Name a skill only when the person asks for what it does: for a citation style, when they "
    "name that style, or ask for citations, references or a bibliography in a style they have "
    "named. Never guess a style they have not asked for, and name none for a greeting, thanks or "
    "small talk. Name at most one skill from each category, by its identifier, and leave the "
    "list empty when none applies."
)


_STUDY_METHOD_RULE: Final = (
    "Name teach-back when they want to explain something themselves and have it checked, never "
    "when they ask for an explanation."
)


def selection_clause(previous: Sequence[Skill] = (), *, chat: bool = False) -> str:
    """How to pick skills from `MENU`, or in a conversation from `CHAT_MENU`, with the previous
    answer's skills where it had any.

    The previous answer's skills are named so that a student who asked for a style once is not
    made to ask again on every message of the same piece of work; whether this message continues
    that work is still the model's judgement, never a carry-over the code makes.
    """
    rule = f"{_SELECTION_RULE} {_STUDY_METHOD_RULE}" if chat else _SELECTION_RULE
    if not previous:
        return rule
    named = ", ".join(skill.id for skill in previous)
    return (
        f"{rule} The previous answer followed {named}; name it again when this "
        "message continues the same piece of work."
    )


SELECTION_INSTRUCTION: Final = (
    "Do not carry out the request above. Decide only which skills it calls for."
)


class SkillSelection(BaseModel):
    """A selection call's answer: the identifiers it names, unchecked until `automatic` reads
    them. Defaulted, so an answer that omits the key is an empty selection rather than a failed
    call (§9.6)."""

    skills: list[str] = Field(default_factory=list)


def selectable(chosen: Sequence[Skill], *, chat: bool = False) -> bool:
    """Whether a selection could add anything to `chosen`: a category is still free. A student who
    chose a skill in every category leaves the model nothing to pick, and a call that cannot
    change the answer is not made."""
    free = {skill.category for skill in _offered(chat=chat)}
    return not free <= {skill.category for skill in chosen}


def selection_request(
    *,
    language: Language,
    content: str,
    levels: ReasoningLevels,
    output_bound: int,
    context: Sequence[Message] = (),
) -> InferenceRequest:
    """The selection call for a piece of work whose own call carries no menu (§15.6).

    Region A first and unchanged, then `context` — the conversation a Council session carries as
    region C, where it carries one, in which a student may have named their style already — then
    the student's request, then one trailing instruction: the router's shape (§9.4 rule 1), so the
    prefix is the one the work's own calls read from cache next. Runs at the internal reasoning
    level: choosing from a short list is classification, not reasoning, and the student's dial does
    not buy a better one.
    """
    return InferenceRequest(
        messages=(
            region_a(language),
            *context,
            Message.user(content[:SELECTION_CONTENT_CHARACTERS]),
            Message.user("\n\n".join((SELECTION_INSTRUCTION, MENU, selection_clause()))),
        ),
        purpose=Purpose.SKILL_SELECTION,
        effort=effort_for(Purpose.SKILL_SELECTION, levels.internal, levels),
        max_output_tokens=output_bound,
    )


async def select(turn: Turn, request: InferenceRequest) -> tuple[Skill, ...]:
    """The skills the model picks for a piece of work, on the work's own metered turn.

    Charged to the work it selects for, like the router is to a turn (§18.6). A provider failure
    or an unusable answer selects nothing; a credit refusal is re-raised, because it refuses the
    work, not the selection.
    """
    try:
        result = await turn.parse(request, SkillSelection)
    except HoldExhaustedError:
        raise
    except InferenceError:
        logger.warning("Skill selection unavailable; continuing without it", exc_info=True)
        return ()
    return automatic(result.value.skills)


@dataclass(frozen=True, slots=True)
class Selection:
    """One piece of work's automatic selection, settled before its hold is sized (§15.6).

    The one sequence every channel with no call of its own to choose on follows — Council, a
    Writer draft, a flashcard set, a task run: size the work at `held`, hold `request` beside it
    where there is one, then run with what `applied` returns.
    """

    chosen: tuple[Skill, ...]
    """The student's own skills, already checked or read back."""

    request: InferenceRequest | None
    """The selection call, or `None` where none is made: no category is free, or the student
    wrote nothing to select from."""

    @property
    def held(self) -> tuple[Skill, ...]:
        """The skills to size the work's hold at: with a selection to come, the most it could
        add (`worst_case`); with none, `chosen` exactly."""
        return worst_case(self.chosen) if self.request is not None else self.chosen

    async def applied(self, turn: Turn) -> tuple[Skill, ...]:
        """The skills the work follows: `chosen`, then the model's pick for any category still
        free, made on the work's own `turn` (`select`)."""
        if self.request is None:
            return self.chosen
        return combine(self.chosen, await select(turn, self.request))


def selection(
    chosen: Sequence[Skill],
    *,
    language: Language,
    content: str | None,
    levels: ReasoningLevels,
    output_bound: int,
    context: Sequence[Message] = (),
) -> Selection:
    """The selection a piece of work makes: a call over `content` where `chosen` leaves a
    category free (`selectable`) and the student wrote something to select from, none otherwise."""
    if not content or not selectable(chosen):
        return Selection(tuple(chosen), None)
    return Selection(
        tuple(chosen),
        selection_request(
            language=language,
            content=content,
            levels=levels,
            output_bound=output_bound,
            context=context,
        ),
    )


# ------------------------------------------------------------------- intent matching ---

MATCH_WINDOW_CHARACTERS: Final = 12_000
"""How much of each end of a draft `match` reads. A student names a style where they say what
they want done — ahead of the text they pasted, or after it — so both ends are read and a long
middle is not: the route runs on every pause in typing, and what it costs must not grow with the
draft."""


def match(text: str) -> tuple[Skill, ...]:
    """The skills `text` asks for by name, found without a model call.

    What a composer offers while a student is still typing (`POST /v1/skills/match`): whole-word
    phrases in either language, compared after `normalise`. The first mention in a category wins,
    and the result is in the order the student mentioned them. Deterministic and free, so it can
    run on every pause in typing; the model's own judgement on submit is `select` and the router.

    **A draft of any length is read, at a bounded cost.** Up to twice `MATCH_WINDOW_CHARACTERS`
    it is read whole; past that, its opening and its closing window are read separately — so no
    phrase is assembled across the cut — and the opening's mentions come first.
    """
    if len(text) <= 2 * MATCH_WINDOW_CHARACTERS:
        mentions = _mentioned(text)
    else:
        mentions = [
            *_mentioned(text[:MATCH_WINDOW_CHARACTERS]),
            *_mentioned(text[-MATCH_WINDOW_CHARACTERS:]),
        ]
    taken: set[SkillCategory] = set()
    matched: list[Skill] = []
    for skill in mentions:
        if skill.category not in taken:
            taken.add(skill.category)
            matched.append(skill)
    return tuple(matched)


def _mentioned(text: str) -> list[Skill]:
    """Every skill one stretch of text names, in the order it first names each."""
    normalised = normalise(text)
    found: list[tuple[int, Skill]] = []
    for pattern, skill in _INTENTS:
        hit = pattern.search(normalised)
        if hit is not None:
            found.append((hit.start(), skill))
    return [skill for _, skill in sorted(found, key=lambda pair: pair[0])]


__all__ = [
    "BODY_MAX_CHARACTERS",
    "CATEGORIES",
    "CHAT_MENU",
    "CHAT_MENU_DIGEST",
    "CHAT_WORST_CASE_TOKENS",
    "DESCRIPTION_MAX_CHARACTERS",
    "LIBRARY",
    "MATCH_WINDOW_CHARACTERS",
    "MENU",
    "SELECTION_CONTENT_CHARACTERS",
    "SELECTION_INSTRUCTION",
    "WORK_SKILLS",
    "WORST_CASE_TOKENS",
    "Category",
    "LibraryError",
    "LoadOutcome",
    "LoadStatus",
    "Selection",
    "Skill",
    "SkillCategory",
    "SkillChoice",
    "SkillConflictError",
    "SkillSelection",
    "UnknownSkillError",
    "automatic",
    "checked",
    "combine",
    "fold",
    "get",
    "identifiers",
    "load",
    "match",
    "members",
    "normalise",
    "recall",
    "resolve",
    "select",
    "selectable",
    "selection",
    "selection_clause",
    "selection_request",
    "worst_case",
]
