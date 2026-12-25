"""Query construction for the academic rung: a student's sentence into provider-ready terms.

**Why this module exists.** Until now the request path had no query construction at all.
`SourceRequest.query` is documented as "the student's turn, as written", and `academic.py`
handed that sentence to six APIs that expect *terms*. The consequences were measured rather
than assumed — in the probe matrix (`eval/papers/free-stack-probes.json`) and in live calls
made beside it, marked *live* below, whose only committed record is
`FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §1 as first committed, in `d8c7e0a`:

- OpenAlex treats unseparated words as `AND`, so
  `ما الفرق بين داء السكري من النوع الأول والنوع الثاني` returned **0** results at every
  filter setting, while a two-term Boolean query over the same words returned 21,265 (*live*).
- DOAJ returned `x-total-count: 0` for the same sentence in *both* languages, against 186 for
  a fielded Boolean over the same words (*live*). The matrix's own DOAJ rows are all `403`s for
  a different, later-understood reason — the probe's `User-Agent` contained the substring
  `bot`, which DOAJ's edge rejects (C1, 2026-09-29) — and not because the network was blocked.
- Crossref's fuzzy `query=` answered that question with 8,618 loosely-matched records, three in
  ten of them kept, and its English form with 5,655,922, one in ten kept.
- PMC returned **2,419,911** — the exact size of its open-access subset — for an Arabic
  question, for a nonsense Arabic token (*live*), and for an empty term alike. It discards
  non-Latin input and answers with an arbitrary slice of everything.

**What this module is not.** It is not a tokenizer for one provider. The vendors differ in
semantics, ranking and query language, and forcing one rendering on all of them would throw
away exactly the differences a retrieval stack is supposed to exploit. So this module produces
a *language-neutral* analysis — normalised content terms, adjacent phrases, and a bounded
relaxation ladder — and each provider renders that analysis into its own syntax.

**Deterministic and pure.** No I/O, no model, no clock, no randomness. The same question always
produces the same plan, which is what makes a per-turn query budget meaningful and what lets
the relaxation ladder be tested without a network.

**Terms are ordered by appearance, not by length.** A length heuristic ("take the longest
words") is the obvious shortcut and it fails on real questions: it turns
`what is the difference between type 1 and type 2 diabetes mechanism` into
`difference, mechanism, diabetes, between`, whose conjunction matches nothing. Appearance order
keeps the question's own emphasis, and the ladder — not a salience score — is what buys recall.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import groupby, pairwise
from typing import Final

from eulen.knowledge.text import is_arabic

MAX_TERMS: Final = 8
"""Content terms a plan carries.

Bounded because every consumer pays for them: a longer term list lengthens the rendered query,
and the rendered query travels in a URL whose length OpenAlex caps at roughly 4 KB. Eight is
past what any provider's ranking can act on and well inside that cap.
"""

MAX_PHRASES: Final = 4
"""Adjacent multi-word phrases a plan carries.

The high-value unit in both languages and the reason the `OA_or` diagnostic in item 6 worked:
`داء السكري` is a concept, while `داء` and `السكري` are separately ambiguous. Phrases are
emitted *alongside* their own terms rather than replacing them, because a provider that cannot
match the phrase can still match the words.
"""

RELAXED_TERMS: Final = 3
"""Terms the `relaxed` rung keeps, before falling through to the `broad` rung."""

MINIMUM_TERM_CHARACTERS: Final = 2
"""Shortest token that may stand alone as a term.

Two rather than three because Arabic carries meaning in two-letter tokens that a Latin-tuned
threshold would silently drop. The bound applies to *terms*, not to phrase members: `1` is not a
search term, but it is exactly what makes `type 1` a phrase rather than two unrelated words.
"""

MAXIMUM_TERM_CHARACTERS: Final = 40
"""Longest token treated as a word at all.

A term is a word. Anything longer is a pasted blob, a base64 fragment or a word-wrapped
paragraph, and searching for it retrieves nothing while consuming the whole query budget. The
bound exists so a malformed turn degrades to "no useful terms" — which callers already handle —
rather than to an over-long request.
"""

MAX_ANALYSED_CHARACTERS: Final = 4_000
"""How much of a question is read. A plan is full long before that, and a pasted page would
otherwise be worked through to its end on the event loop."""

MAX_QUERY_CHARACTERS: Final = 400
"""Ceiling on a rendered query.

A guard, not a tuning knob: the ladder is bounded by term and phrase counts already, so a query
that reaches this is one this module failed to analyse. Truncation happens at a member boundary
so the rendered query is never a half-word.
"""

_TATWEEL: Final = "\u0640"
"""Arabic tatweel, a purely decorative elongation with no phonetic value."""

_ARABIC_MARKS: Final = re.compile(r"[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed]")
"""Arabic diacritics: harakat, tanwin, shadda, sukun, and the Qur'anic mark ranges.

Stripped before a query leaves Eulen, because the marks change a token's bytes without changing
which word it is, and an index that does not fold them would treat a vowelised spelling as a
different term from the plain one.
"""

_NUMERIC: Final = re.compile(r"^[\d.]+$")
"""A token that is only a number, in ASCII or Arabic-Indic digits.

Excluded from `terms` because `type 1` and `type 2` are distinguished by the digit but a
standalone `1` retrieves nothing; kept *inside* phrases for exactly that reason.
"""

_PUNCTUATION: Final = re.compile(r"[^\w\s'.]|(?<!\w)'|'(?!\w)|(?<!\d)\.|\.(?!\d)", re.UNICODE)
"""Everything that is not a word character, whitespace, an apostrophe inside a word or the point
inside a number.

**That apostrophe is part of the word**, as in `Parkinson's` and `Qur'an`. Read as punctuation it
leaves a lone letter behind, and `s disease` is a phrase no abstract holds. **So is that point:**
Europe PMC holds 44,531 works on `PM2.5`, and 1,091 on `PM2 5`. No provider reads either as
syntax, and each index treats them in a question as it did in the texts it holds.

Deliberately *not* written as an allow-list of Arabic ranges. An earlier version kept
`U+0600-U+06FF` to preserve Arabic letters, and that range also contains the Arabic comma,
semicolon and question mark — so `؟؟؟` survived normalisation as a search term and went to a
provider as a query. Python's `\\w` already matches Arabic letters (category `Lo`) while
excluding that punctuation, which is the distinction that was actually wanted.

Applied after normalisation so a term never carries the question's punctuation into a query
string, where it would be read as syntax — exactly the failure DOAJ's Elasticsearch grammar
invites.
"""

_STOPS: Final = re.compile(
    r"(?!(?<=\b[A-Z])(?<!\n[A-E])\. [a-z])[,;:.!?)\]،؛؟…](?=\s|$)"
    r"|\s[(\[](?![^\Wa-z]\w{0,2}[)\]])|\s[–—-](?!\s?\d{1,3}\b)|\n"
)
"""Where one clause ends and the next begins, which no phrase crosses. A mark inside a word or a
number (`7.4`, `CRISPR-Cas9`, `Fe(III)`) is not one, nor is an initial's full stop (`E. coli`, but
not the `A.` that begins a line of options), nor what sets off a letter or a number that belongs to
the word before it (`type (2)`, `COVID - 19`)."""

_WANTING: Final = (
    r"(?:(?:would|really|just|also)\s+)*"
    r"(?:want|need|know|understand|like|do\s+not|don.?t|can.?t|cannot)"
)

_ASKING: Final = re.compile(
    rf"""
    ^(?:(?-i:[Hh]i)(?!-)|hey|hello)\b
    | \b(?:thanks|thank\s+you|مرحبا|شكرا|السلام\s+عليكم|لو\s+سمحت\w*)\b
    | \b(?:(?:can|could|will|would|should|do|did)\s+(?:i|you)
        | (?:i|we)(?:['’]d)?(?=\s+{_WANTING}\b) | help\s+(?:me|with) | need\s+help)
      (?:\s+(?:{_WANTING}|me|you|to|help))*\b
    """,
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)
"""Someone speaking to whoever answers, in words that are a subject anywhere else: `could you help
me understand`, but not `need for achievement`, `help-seeking`, `Attention Is All You Need` or
`what does photosystem I do`."""

_POSSESSIVE: Final = re.compile(r"'s\b", re.IGNORECASE)

_WHITESPACE: Final = re.compile(r"\s+")


def _words(block: str) -> frozenset[str]:
    """A whitespace-separated word list as a set.

    The lists below are written as prose so that a reader can see what is in them. Formatting
    them as collection literals instead would put one word on each line, because that is what the
    formatter does with any collection too long for one line.
    """
    return frozenset(block.split())


FUNCTION_WORDS: Final[frozenset[str]] = _words(
    """
    a an the and or but if then than that this these those there here such
    is are was were be been being am do does did doing done
    of in on at to for from by with about into onto over under after before
    between among during through within without across against per
    what which who whom whose how why when where
    it its as so not no yes any all both each other another same also too
    only just very more most less least much many some
    me my we our your they them their whats
    can could should would may might must will shall have has had having
    don't doesn't didn't isn't aren't wasn't weren't haven't hasn't hadn't
    can't couldn't won't wouldn't shouldn't mustn't
    i'm i've i'll i'd we're we've we'll we'd you're you've they're they've

    ال وال بال لل
    ما ماذا ماهو ماهي من في على عن إلى الى هل كيف لماذا متى أين اين أي اي أنى
    شو وشو ايش أيش ليش وين مين قديش كم مش عشان هاي هاد
    هي هو هم هن أنا انا أنت انت نحن
    و أو او ثم لكن بل لا لم لن إن ان أن قد لقد ألا إلا غير سوى
    كان كانت يكون تكون هذا هذه ذلك تلك هؤلاء
    التي الذي اللذان اللتان الذين اللواتي اللي
    مع بين بعد قبل عند لدى كل بعض عبر
    نحو خلال حتى إذا اذا حيث كما لكي كي لأن
    عليه عليها له لها به بها منه منها فيه فيها لهم لنا
    ولا وما ومن وهو وهي فهي فإن بأن جدا أيضا أيضاً ايضا هناك هنالك كذلك إذ اذ
    """
)
"""Grammatical words, dropped before any term is chosen.

**An explicit list rather than a stop-word filter from a library**, because the two languages
need different entries and a shared list would be either too aggressive in one or too weak in
the other. The cost of a word being here is real — a term dropped here cannot be recovered by
any later stage — which is why the list holds grammar and not vocabulary.
"""

SCAFFOLDING: Final[frozenset[str]] = _words(
    """
    difference differences compare comparison compared versus vs
    explain explanation explains explained summarise summarize summary overview
    meaning definition define defined importance important significance
    role effect effects example examples describe description discuss discussion
    tell give list name state outline mention identify happens happen
    always usually often sometimes never really actually simply generally
    typically commonly mainly primarily particularly especially different
    main key basic simple general common answer question please briefly shortly

    الفرق فروق فرق قارن قارنوا المقارنة المقارنه مقارنة مقارنه بالمقارنة بالمقارنه
    شرح اشرح اشرحلي وضح وضحوا فسر فهمني ملخص لخص لخصلي تعريف عرف معنى يعني
    أهمية اهمية اهميه أهم اهم مهم دور تأثير تاثير آثار أثر اثر
    اذكر عدد ناقش أعط اعط أعطني اعطني اعطيني اكتب اكتبلي صف علل حلل
    مثال أمثلة امثلة امثله معلومات معلومة معلومه باختصار مختصر
    نبذة نبذه نظرة نظره عامة عامه عادة عاده دائما أحيانا احيانا غالبا فعلا
    بسيط أساسي اساسي رئيسي مختلف
    أريد اريد بدي ممكن أحتاج احتاج أعرف اعرف أفهم افهم ساعدني
    """
)
"""Question scaffolding: the words that describe the *ask*, or modify without naming.

**Dropped from terms *and* from phrases, because both matter.** The first version of this module
excluded scaffolding from `terms` only, and emitted `difference between` and `between type` as
search phrases for a comparison question — phrases that appear in no abstract ever written. A
scaffolding word now breaks phrase adjacency exactly as a grammatical word does.

**Deliberately excludes the words for "type", "kind", "form", "way" and "thing"**, in both
languages, though they read as generic. `type 1 diabetes` and `type 2 diabetes` are different
conditions, `النوع الأول` is "the first type", and a list that dropped them turned the first
query set's `en-01` into `diabetes AND mechanism` with nothing to distinguish the two. A generic
word that carries the distinction in a real question is a content word.

Measured: the Arabic question that opens this module's docstring retrieves on `داء السكري` /
`النوع الأول` / `النوع الثاني`. Adding `الفرق` to that conjunction only makes the conjunction
harder to satisfy.
"""

_NAME_BEGINS: Final[frozenset[str]] = _words("common general effect explained")
"""Scaffolding that is part of a name where the subject begins with it, as in `common law`,
`effect size` and `explained variance`. After a word of the subject it asks: `asthma common
triggers`."""

_NAME_ENDS: Final[frozenset[str]] = _words("effect key list state عامة عامه معلومات")
"""Scaffolding that is part of a name where the subject ends with it, as in `the greenhouse
effect`, `a linked list` and `صحة عامة`. Where the subject goes on it asks: `caffeine effect on
sleep`, `photosynthesis key points`."""

_FOLDING: Final[dict[int, str]] = {
    0x0622: "\u0627",  # آ  -> ا
    0x0623: "\u0627",  # أ  -> ا
    0x0625: "\u0627",  # إ  -> ا
    0x0649: "\u064a",  # ى  -> ي
    0x0629: "\u0647",  # ة  -> ه
}
"""Alef, alef-maqsura and ta-marbuta variants, collapsed to one representative each.

**Used for comparison inside Eulen, never for an outbound query.** Folding raises internal
match rates and is standard practice for Arabic identifiers, but the vendors' indexes each
apply their own analysis, and a query folded by Eulen would be folded twice — the same argument
`SourceRequest.query` already makes about stemming.
"""


def normalise(text: str) -> str:
    """`text` with the variations that do not change which word it is, removed.

    Compatibility-normalised, tatweel and Arabic diacritics stripped, punctuation dropped, and
    whitespace collapsed. Applied before anything is tokenised, so every downstream stage sees
    one spelling of a word rather than several.
    """
    decomposed = unicodedata.normalize("NFKC", text).replace("\N{RIGHT SINGLE QUOTATION MARK}", "'")
    without_tatweel = decomposed.replace(_TATWEEL, "")
    without_marks = _ARABIC_MARKS.sub("", without_tatweel)
    without_punctuation = _PUNCTUATION.sub(" ", without_marks)
    return _WHITESPACE.sub(" ", without_punctuation).strip()


def fold(text: str) -> str:
    """`normalise(text)` with the Arabic letter variants collapsed and the English `'s` dropped.

    For comparing two strings Eulen already holds — a cache key, a duplicate check — and not
    for anything sent to a provider. See `_FOLDING`.
    """
    return _POSSESSIVE.sub("", normalise(text)).translate(_FOLDING)


def _tokens(text: str) -> tuple[str, ...]:
    return tuple(normalise(text).split())


def _is_content(token: str) -> bool:
    """Whether a token may appear inside a phrase.

    No minimum length: `1` is not a search term, but it is what turns `type 1` into a phrase
    rather than two unrelated words. Grammatical words and scaffolding both break adjacency —
    see `SCAFFOLDING` for why the second class had to join the first. `'s` is not judged, because
    it ends both kinds of word: `what's` is grammar and `Parkinson's` is not.
    """
    folded = _POSSESSIVE.sub("", token.casefold())
    return (
        len(token) <= MAXIMUM_TERM_CHARACTERS
        and folded not in FUNCTION_WORDS
        and folded not in SCAFFOLDING
    )


def _is_term(token: str) -> bool:
    """Whether a content word may stand alone as a search term."""
    return len(token) >= MINIMUM_TERM_CHARACTERS and not _NUMERIC.match(token)


def _runs(text: str) -> Iterator[list[str]]:
    """The words of the subject, in the runs in which they stand next to each other.

    A run ends at a stop, at the words of someone asking, and at a word that is not content. It
    holds the scaffolding that begins or ends a name (`_NAME_BEGINS`, `_NAME_ENDS`).
    """
    for clause in _STOPS.split(_ASKING.sub("\n", text[:MAX_ANALYSED_CHARACTERS])):
        run: list[str] = []
        for token, after in pairwise((*_tokens(clause), "")):
            word = token.casefold()
            begins = not run and word in _NAME_BEGINS and after and _is_content(after)
            if _is_content(token) or begins:
                run.append(token)
                continue
            if run and word in _NAME_ENDS and (not after or after.casefold() in SCAFFOLDING):
                run.append(token)
            yield run
            run = []
        yield run


def _pairs(text: str) -> Iterator[str]:
    """Every phrase of `text`: two words of one run, the first of them not a bare numeral."""
    for run in _runs(text):
        for first, second in pairwise(run):
            if not _NUMERIC.match(first):
                yield f"{first} {second}"


def _key(member: str) -> str:
    """What two spellings of one word or phrase have in common."""
    return fold(member).casefold()


def _distinct(members: Iterable[str], limit: int) -> tuple[str, ...]:
    """The first `limit` of `members`, each once however it is spelled."""
    kept: dict[str, str] = {}
    for member in members:
        kept.setdefault(_key(member), member)
        if len(kept) == limit:
            break
    return tuple(kept.values())


def content_terms(text: str) -> tuple[str, ...]:
    """The question's standalone search terms, in the order the student wrote them.

    Function words, question scaffolding and bare numerals are gone; duplicates keep their first
    position. A question made entirely of function words yields nothing here, which callers must
    handle rather than treat as an empty query — see `QueryPlan.empty`.
    """
    return _distinct((word for run in _runs(text) for word in run if _is_term(word)), MAX_TERMS)


def phrases(text: str) -> tuple[str, ...]:
    """Adjacent multi-word phrases, at most `MAX_PHRASES` of them, in appearance order.

    A phrase is two consecutive tokens that are both content words *and* were adjacent in the
    question. Adjacency is why this reads the runs (`_runs`) rather than the filtered
    term list: dropping `and` from `type 1 and type 2 diabetes` must not manufacture the phrase
    `1 type`, which appears in no abstract ever written. Nor do two words with a stop between
    them: "Thanks. Next question: how does CRISPR work?" does not ask for `Thanks Next`.

    A phrase may not begin with a bare numeral. `type 1` is a concept; `1 type` is noise, and
    the rule is cheap because numerals are exactly where adjacency-after-filtering goes wrong.
    """
    return _distinct(_pairs(text), MAX_PHRASES)


@dataclass(frozen=True, slots=True)
class Rung:
    """One step of the relaxation ladder, as a selection over the analysis.

    `operator` joins the members; a provider renders the members into its own syntax. Which
    rungs a provider walks, and how many it may walk, is the provider's decision — that is the
    provider-specific part, and putting it here would force one vendor's budget on all of them.
    """

    name: str
    members: tuple[str, ...]
    operator: str

    def __post_init__(self) -> None:
        if not self.members:
            raise ValueError(f"the {self.name!r} rung carries no members")
        if self.operator not in ("AND", "OR"):
            raise ValueError(f"the {self.name!r} rung has an unknown operator {self.operator!r}")


@dataclass(frozen=True, slots=True)
class QueryPlan:
    """One question, analysed once and reused by every provider."""

    terms: tuple[str, ...]
    phrases: tuple[str, ...]
    translated: tuple[str, ...]
    """The router's English terms, where the caller supplied them (`_translated`).

    Kept apart from `terms` rather than merged, because a provider whose corpus is English-only
    should be asked in English terms while a provider with an Arabic corpus should be asked in
    Arabic ones — and a merged list would ask both providers both questions.
    """

    @property
    def empty(self) -> bool:
        """Whether the analysis found nothing searchable.

        A caller must treat this as "this provider cannot be asked a useful question", not as
        "send the original sentence" — sending the sentence is the defect this module removes.
        """
        return not self.terms and not self.phrases and not self.translated

    def ladder(self) -> tuple[Rung, ...]:
        """The relaxation ladder, strictest first.

        `strict` requires everything, which is the highest-precision and lowest-recall rung.
        `relaxed` keeps the leading members. `broad` accepts any member, which is what reaches a
        corpus whose vocabulary does not overlap the student's.

        Every rung is expressed over phrases *and* terms: a phrase is a stronger signal than
        either of its words, so a rung that dropped the phrases while relaxing would give up
        precision for recall it did not need to spend.
        """
        members = self.phrases + self.terms
        if not members:
            members = self.translated
        if not members:
            raise ValueError("an empty plan has no ladder")

        rungs = [Rung(name="strict", members=members, operator="AND")]

        # A question of one word can still be asked in several of another language's.
        relaxed_members = self.phrases[:2] or self.terms[:RELAXED_TERMS]
        if relaxed_members and (
            set(relaxed_members) != set(members) or len(self.translated) > RELAXED_TERMS
        ):
            rungs.append(Rung(name="relaxed", members=relaxed_members, operator="AND"))

        if len(members) > 1 or len(self.translated) > 1:
            rungs.append(Rung(name="broad", members=members, operator="OR"))
        return tuple(rungs)

    def members_for(self, language: str, *, question_language: str) -> tuple[str, ...]:
        """Every phrase and term to search for when asking a provider that works in `language`.

        The student's own, and in English the router's for an Arabic question or for one with none
        of its own (`can you explain more?`). Empty where there is nothing to ask in `language`.

        **A translated term set has no phrases but its names** (`_translated`). The phrases were
        derived from the adjacency of the student's own words, and a term list a model produced has
        no adjacency to derive from; pairing two translated terms into a phrase would invent a
        collocation nobody wrote.
        """
        own = self.phrases + self.terms
        if is_arabic(language) or not self.translated:
            return own
        return self.translated if is_arabic(question_language) or not own else own


def _translated(terms: tuple[str, ...]) -> tuple[str, ...]:
    """The words of another language's terms, after the names a letter or short number belongs to.

    Word by word `vitamin D` is only `vitamin`, and `type 2 diabetes` any diabetes. A year names
    nothing: `politics 1287` stands in no abstract.
    """
    text = "\n".join(terms)
    names = (
        pair
        for pair in _pairs(text)
        if any(len(word) < 4 and not _is_term(word) for word in pair.split())
    )
    return _distinct(names, MAX_PHRASES) + content_terms(text)


def _subject(message: str, named: Iterable[str]) -> str:
    """The words of a message too long for one plan that stand in `named` too, side by side only
    where they were.

    Empty for a message that fits, and where fewer than two are shared: one word is not a subject.
    """
    runs = list(_runs(message))
    if len(_distinct((w for run in runs for w in run if _is_term(w)), MAX_TERMS + 1)) <= MAX_TERMS:
        return ""
    names = {_key(word) for text in named for run in _runs(text) for word in run}
    shared = "\n".join(
        " ".join(words)
        for run in runs
        for known, words in groupby(run, lambda word: _key(word) in names)
        if known
    )
    return shared if len(content_terms(shared)) > 1 else ""


def build(query: str, *, topic: str | None = None, translated: tuple[str, ...] = ()) -> QueryPlan:
    """Analyse `query` once for the whole rung.

    `topic` is what the router says the question is about, where it says. It comes first and on a
    line of its own, so it makes no phrase with the question.

    **A message with more words than a plan holds is searched for by those the router used too**,
    in `topic` or in `translated`. Its first eight are as likely what the student is writing for
    as what they ask, and the strictest search asks for a work that holds every one (§32.148).

    `translated` is the caller's other-language terms — the router's, where it supplied any (see
    `RoutingDecision.retrieval_terms`). They are themselves run through the same term rules, so
    a model that answered with a whole sentence contributes its content words rather than the
    sentence: the expansion is an input to this analysis, never a bypass of it.
    """
    asked = _subject(query, (topic or "", *translated)) or "\n".join(filter(None, (topic, query)))
    return QueryPlan(
        terms=content_terms(asked),
        phrases=phrases(asked),
        translated=_translated(translated),
    )


def render(members: tuple[str, ...], operator: str) -> str:
    """`members` joined by `operator`, each multi-word member quoted.

    Quoting is not cosmetic: every provider here gives a bare word a different meaning from a
    quoted phrase (`type 1` versus `type` and `1`), and the providers that support Boolean
    operators all document the same convention.
    """
    if not members:
        raise ValueError("cannot render an empty member list")
    rendered = [f'"{member}"' if " " in member else member for member in members]
    joined = f" {operator} ".join(rendered)
    if len(joined) <= MAX_QUERY_CHARACTERS:
        return joined
    # Over the ceiling means the analysis produced something longer than a question: keep whole
    # members from the front until the next one would not fit, so the result is never a
    # half-word or a dangling operator.
    kept: list[str] = []
    separator = f" {operator} "
    for candidate in rendered:
        # Measured with the separator the result is joined with. Measuring with a single space
        # undercounted every join by the operator's length, so an over-long query came back
        # past the ceiling it was being cut to fit (524 characters against 400, measured).
        if len(separator.join([*kept, candidate])) > MAX_QUERY_CHARACTERS:
            break
        kept.append(candidate)
    if not kept:
        return rendered[0][:MAX_QUERY_CHARACTERS]
    return separator.join(kept)


__all__ = [
    "FUNCTION_WORDS",
    "MAXIMUM_TERM_CHARACTERS",
    "MAX_PHRASES",
    "MAX_QUERY_CHARACTERS",
    "MAX_TERMS",
    "MINIMUM_TERM_CHARACTERS",
    "RELAXED_TERMS",
    "SCAFFOLDING",
    "QueryPlan",
    "Rung",
    "build",
    "content_terms",
    "fold",
    "normalise",
    "phrases",
    "render",
]
