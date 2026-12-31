"""What an outside search must not be told: who is asking, or who they are talking to (§10.9,
§32.162).

The Privacy Policy says a search service receives *"the search words, never who you are"*. No
request carries account data. The words are another matter: a model writes some of them, after
reading a conversation that can hold the person's name, their files, and in a group the other
members' messages under their names. So the words are read here before any of them leaves.

**One place, and no source chooses to use it.** `NamesWithheld` stands in front of a source, and
the registry puts it in front of every source outside Eulen (`SourceRegistry`), which is the only
way a search reaches one. Whose names could be in the words is looked up here too. Where it cannot
be established, nothing is asked: the rung fails, and the turn goes on without it.

**Whose:** the person asking, and in a conversation everyone who wrote in it and every member of
the group it is shared with. **What:** their email address, their account's identifier, and the
name they go by (`User.display_name`).

**A word the person typed in the message being answered stays**, and so do the names of the course
and the university it is about. A student named like an author has to be able to ask about them, and
a word taken out wrongly costs an answer. Only this message counts: someone who once wrote "I am
Sara" has not asked for a search about Sara.

**What counts as a name**, where the two mistakes pull against each other:

- **Two or more words of one name**, in any order and beside each other: "Sara Ahmad", "Ahmad,
  Sara", "Sara Al-Masri" of a longer name, "SaraAhmad". Up to `BETWEEN` other words may stand
  between them where they are spelled as on the account ("Sara Khaled Ahmad"); those stay, but for
  an initial or a "bin".
- **Spelled as on the account** means whatever the case, accents, vowel marks or hamza, and with a
  last ى or ي, which are written for each other (ليلى, ليلي). Words that
  are only *like* the name's count too, where they are long enough together (`ENOUGH_SOUNDS`):
  within the Latin script another way of writing the vowels (Ahmed, Mohammad), and across the
  scripts the same consonants (Ahmad, أحمد). Arabic is spelled one way, so within it only the
  article may differ: compared by consonants, "على المعايير" is علي العمري.
- **"على" is "on"** far more often than it is Ali, so it is a word of the name only where the words
  around it say so: beside two more words of the name, after "بن", straight after another word of
  the name where no noun follows, or where the account itself writes it that way, in its order.
- **One word alone is left**, whether it is all of a name or part of it. It does not say who is
  asking, and it is far more often somebody else or an ordinary word: Omar Khayyam, Islam, Hope,
  سورة الرحمن. Taking it out would ruin a search about that subject for the whole group.
- **A name that is a handle is taken out as it stands**: one word with a digit or an underscore
  among its letters (moh_1999), which is nobody else's and no word.
"""

from __future__ import annotations

import asyncio
import itertools
import re
import time
import unicodedata
import uuid
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import cached_property
from typing import Final
from urllib.parse import unquote

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from eulen.accounts.models import User
from eulen.accounts.reference import normalise
from eulen.data.engine import Database
from eulen.knowledge.models import CapabilityState, NotCheckedReason
from eulen.knowledge.retrieval import MINIMUM_RUNG_SECONDS
from eulen.knowledge.sources import Source, SourceKind, SourceOutcome, SourceRequest, principal
from eulen.knowledge.text import is_arabic

_UUID: Final = postgresql.UUID(as_uuid=True)
_THREADS: Final = sa.table(
    "threads",
    sa.column("id", _UUID),
    sa.column("user_id", _UUID),
    sa.column("shared_thread_id", _UUID),
)
_MESSAGES: Final = sa.table(
    "messages", sa.column("thread_id", _UUID), sa.column("author_user_id", _UUID)
)
_MEMBERS: Final = sa.table(
    "study_group_members", sa.column("group_id", _UUID), sa.column("user_id", _UUID)
)
"""Read by table name, for the reason `chat.service._MEMBERS` states: they belong to packages above
this one, and this is a read."""

ENOUGH_SOUNDS: Final = 5
"""How many consonants words that are only like a name's need between them to be taken for it.
"Sara Ahmad" has six. "Omar Ali" has five, "Rana Zaid" four, which ordinary words reach together
too often."""

BETWEEN: Final = 2
"""How many other words may stand between two words of one name."""

RUN_TOGETHER: Final = 6
"""How many letters two words of a name written as one ("SaraAhmad") need."""

NAME_WORDS: Final = 8
"""How many words of a display name are compared. A full name has four or five, and a provider's
name may be of any length, chosen by its owner."""

LONG: Final = 20_000
"""How many characters are read apart from everything else. Fewer take milliseconds, or up to
half a second in a group of 50 where the message is little but "على" and a name."""

_LONG_READS: Final = ThreadPoolExecutor(max_workers=1, thread_name_prefix="names")
"""Where long text is read, one at a time. Reading cannot be stopped once it starts, and the threads
`asyncio.to_thread` uses are shared with uploads, storage and recall."""

_LINKS: Final = frozenset(
    {"bin", "ben", "ibn", "bint", "van", "von", "der", "den", "de", "di", "da", "la"}
    | {"بن", "ابن", "بنت"}
)
"""What joins the words of a name and identifies nobody: "van der" is also in "van der Waals"."""

_HANDLE: Final = re.compile(r"(?=.*[\d_])(?=.*[^\W\d_])\S+")

_GAP: Final = re.compile(r"[\W_]{1,3}")
"""What may stand between two words of one name."""

_WORD: Final = re.compile(
    # The words written before a name and belonging to it: عبد الرحمن, Abdul Rahman, Al-Masri.
    r"(?<![^\W_])(?P<word>(?:عبد (?=ال)|(?:abd(?:[aeu]l)?[ -])?(?:[ae]l[ -])?(?=[^\W\d_]))?"
    # The letters, with the marks and invisible characters among them, and the "’" of O’Brien.
    r"[^\W_](?:[^\W_]|['’](?!s(?![^\W_]))(?=[^\W_])|[\u0300-\u036f\u0610-\u061a\u064b-\u065f\u0670\u061c\u200b-\u200f])*)"
    r"(?:['’]s(?![^\W_]))?",
    re.IGNORECASE,
)

_LATIN_SOUNDS: Final = (
    ("x", "ks"),
    ("kh", "x"),
    ("sh", "$"),
    ("ch", "$"),
    ("gh", "j"),
    ("th", "t"),
    ("dh", "d"),
    ("ph", "f"),
)
_LATIN_LETTERS: Final = str.maketrans("eiouqcpvg", "aaaakkbfj")
_ARABIC_LETTERS: Final = str.maketrans(
    "اعءويهحخجغشسصثتطذدضزظقكبفلمنر", "aaawyhhxjj$sstttdddzzkkbflmnr"
)
_ARTICLE: Final = re.compile(r"(?:ال|[ae]l)(?=.{3})")
_JOINED: Final = re.compile(r"(?=.)[وف]?[بكل]?")
"""The article, and what Arabic joins to the front of a word: "and", "so", "by", "like", "to"."""

_REPEATED: Final = re.compile(r"(.)\1+")
_VOWELS: Final = re.compile("[awy]")
_EMPTY_PAIRS: Final = re.compile(r"\"\s*\"|“\s*”|«\s*»|\(\s*\)|\[\s*\]")
_SPACES: Final = re.compile(r"[^\S\n]+")


@dataclass(frozen=True, slots=True)
class Person:
    """Somebody whose name could be in the words, and what is known of them."""

    id: uuid.UUID
    name: str | None
    email: str


@dataclass(frozen=True, slots=True)
class _Word:
    plain: str
    """The word without case, accents, vowel marks or hamza."""

    arabic: bool
    like: str
    """What its other spellings in its own script share. Latin: its letters with every vowel
    written alike, so "Ahmad" and "Ahmed" are one. Arabic: the word itself."""

    sound: str
    """Its consonants, one letter to each whichever script it is in, and whether it opens with a
    vowel: "Ahmad" and أحمد are both `ahmd`."""

    small: str = ""
    """على, الى or حتى, where it is written so: "on", "to" and "until", which `plain` makes one with
    the names علي and حتي."""

    @property
    def names(self) -> bool:
        """Whether it can be a word of a name that says whose it is."""
        return len(self.plain) > 1 and not self.plain.isdigit() and self.plain not in _LINKS

    @property
    def links(self) -> bool:
        """Whether it is an initial, or a word that joins the others."""
        return self.plain in _LINKS or (len(self.plain) == 1 and self.plain.isalpha())


def _letters(word: str) -> str:
    # The line that stretches a word (عـلى) counts as a letter of it otherwise.
    return "".join(filter(str.isalnum, unicodedata.normalize("NFKD", word).replace("ـ", "")))


def _plain(word: str) -> str:
    return normalise(_letters(word))


_PARTICLES: Final = frozenset(
    map(
        _plain,
        ("من", "عن", "في", "هل", "لم", "لن", "لنا", "أن", "إن", "لأن", "هذا", "هذه"),
    )
)
"""Arabic words that sound like a name written in Latin letters and never are one: "من خلال" is not
Mona Khalil."""

_SMALL: Final = re.compile("[وف]?(على|الى|حتى)")
_NO_NOUN: Final = re.compile(r"[^\S\n]*(?:$|[\n،؛؟?!,;)\]»]|\.(?!\.))")
"""What may stand after "على" where nothing it could be "on" follows: the end, or a mark that ends
something. A quotation, a bracket or a blank to fill in can be what it is on."""

_NEVER_AFTER_ON: Final = frozenset(map(_plain, ("في", "عن", "لم", "لن")))


def _word(plain: str) -> _Word:
    letters = _REPEATED.sub(r"\1", plain)
    if arabic := is_arabic(None, plain):
        like, heard = plain, letters.translate(_ARABIC_LETTERS)
    else:
        for written, sound in _LATIN_SOUNDS:
            letters = letters.replace(written, sound)
        letters = letters.translate(_LATIN_LETTERS)
        heard = letters[:1] + letters[1:].replace("y", "a")
        like = _REPEATED.sub(r"\1", heard).removesuffix("h")
    heard = heard.removesuffix("h")
    return _Word(plain, arabic, like, heard[:1] + _VOWELS.sub("", heard[1:]))


def _written(word: str) -> _Word:
    letters = _letters(word)
    read = _word(normalise(letters))
    small = _SMALL.fullmatch(letters) if letters.endswith("ى") else None
    return replace(read, small=small[1]) if small else read


def _bare(word: _Word) -> _Word:
    """`word` without the article: people write Zoubi for الزعبي."""
    without = _ARTICLE.sub("", word.plain, count=1)
    return word if without == word.plain else _word(without)


def _unjoined(word: _Word) -> list[str]:
    """What an Arabic word may be without what is joined to its front."""
    if not word.arabic:
        return []
    return [
        word.plain[count:]
        for count in (1, 2)
        if len(word.plain) > count + 1 and _JOINED.fullmatch(word.plain[:count])
    ]


type _Hits = dict[int, dict[int, bool]]
"""Where in a text the words of a name stand: which of them, and whether it is spelled as on the
account."""


class _Read:
    """A text's words, and where each way of writing one stands."""

    def __init__(self, text: str) -> None:
        self.text = text
        matches = list(_WORD.finditer(text))
        self.spans = [match.span() for match in matches]
        known: dict[str, _Word] = {}
        self.words = [
            known.get(match["word"]) or known.setdefault(match["word"], _written(match["word"]))
            for match in matches
        ]
        self.plain: dict[str, list[int]] = {}
        self.joined: dict[str | tuple[bool, str], list[int]] = {}
        self.like: dict[tuple[bool, str], list[int]] = {}
        self.sound: dict[tuple[bool, str], list[int]] = {}
        self.bare_like: dict[tuple[bool, str], list[int]] = {}
        self.bare_sound: dict[tuple[bool, str], list[int]] = {}
        for at, word in enumerate(self.words):
            bare = _bare(word)
            self.plain.setdefault(word.plain, []).append(at)
            self.like.setdefault((word.arabic, word.like), []).append(at)
            self.bare_like.setdefault((word.arabic, bare.like), []).append(at)
            if word.plain not in _PARTICLES:
                self.sound.setdefault((word.arabic, word.sound), []).append(at)
                self.bare_sound.setdefault((word.arabic, bare.sound), []).append(at)
            for form in map(_word, _unjoined(word)):
                self.joined.setdefault(form.plain, []).append(at)
                if form.plain not in _PARTICLES:
                    self.joined.setdefault((word.arabic, form.sound), []).append(at)

    def together(self, one: int, other: int) -> bool:
        """Whether nothing but spaces and marks stands between these words and those between."""
        return all(
            _GAP.fullmatch(self.text, self.spans[at][1], self.spans[at + 1][0])
            for at in range(one, other)
        )

    def beside(self, at: int, step: int) -> int:
        """The place of the next word in that direction, past the initials and links."""
        at += step
        while 0 <= at < len(self.words) and self.words[at].links:
            at += step
        return at

    def surely_ali(self, at: int, hits: _Hits) -> bool:
        """Whether this "على", after another word of the name, cannot be "on"."""
        if self.words[at].small != "على" or at == 0:
            return False
        if self.words[at - 1].plain == "بن":
            return True
        if not any(hits.get(at - 1, {}).values()) or not self.together(at - 1, at):
            return False
        if _NO_NOUN.match(self.text, self.spans[at][1]):
            return True
        after = self.words[at + 1] if at + 1 < len(self.words) else None
        return after is not None and (after.small != "" or after.plain in _NEVER_AFTER_ON)


def _named(read: _Read, name: Sequence[_Word]) -> set[int]:
    """Which of the words read are `name`, by the rule in the module docstring."""
    telling = [place for place, word in enumerate(name) if word.names]
    if len(telling) < 2:
        return _whole(read, name, telling)
    found = {
        at
        for one, other in itertools.permutations(telling, 2)
        if len(one_word := name[one].plain + name[other].plain) >= RUN_TOGETHER
        for at in read.plain.get(one_word, ())
    }
    found |= _as_written(read, name)
    hits, opening = _hits(read, name)
    doubtful = {at for at in hits if read.words[at].small and not read.surely_ali(at, hits)}

    run: list[int] = []
    for at in sorted(hits.keys() - doubtful):
        if run and (at in opening or not _continues(read, run[-1], at, hits)):
            found |= _run(read, run, hits, name)
            run = []
        run.append(at)
    found |= _run(read, run, hits, name)
    if len(telling) > 2:
        # Two other words of the name stand with it, after it or on both its sides.
        found |= {
            at
            for at in doubtful
            if read.words[at].small == "على" and at + 1 in found and read.together(at, at + 1)
        }
    return found


def _hits(read: _Read, name: Sequence[_Word]) -> tuple[_Hits, set[int]]:
    """Where the words of `name` stand, and which of those places have something joined in front."""
    hits: _Hits = {}
    telling = [place for place, word in enumerate(name) if word.names]
    for place in telling:
        word, bare = name[place], _bare(name[place])
        same, across = word.arabic, not word.arabic
        for at in read.plain.get(word.plain, ()):
            hits.setdefault(at, {})[place] = True
        alike = [read.like.get((same, word.like)), read.sound.get((across, word.sound))]
        if place > 0:
            alike.append(read.bare_like.get((same, bare.like)))
            alike.append(read.bare_sound.get((across, bare.sound)))
        for at in itertools.chain.from_iterable(filter(None, alike)):
            hits.setdefault(at, {}).setdefault(place, False)
    opening: _Hits = {}
    for place in telling:
        word = name[place]
        for at in read.joined.get((not word.arabic, word.sound), ()):
            opening.setdefault(at, {}).setdefault(place, False)
        for at in read.joined.get(word.plain, ()):
            opening.setdefault(at, {})[place] = True
    # What is joined to a name is joined to its first word: "سارة وأحمد" is two people.
    opening = {at: places for at, places in opening.items() if at not in hits}
    hits |= opening
    return hits, set(opening)


def _as_written(read: _Read, name: Sequence[_Word]) -> set[int]:
    """The words of an account that itself writes علي as "على", where they stand in its order, with
    or without the article but for the first."""
    words = [word for word in name if not word.links]
    found: set[int] = set()
    for one, other in itertools.combinations(words, 2):
        if not (one.small or other.small):
            continue
        stand = {*read.plain.get(one.plain, ()), *read.joined.get(one.plain, ())}
        if one is not words[0]:
            stand.update(read.bare_like.get((one.arabic, _bare(one).like), ()))
        for at in stand:
            after = read.beside(at, 1)
            if (
                after < len(read.words)
                and _bare(read.words[after]).plain == _bare(other).plain
                and read.together(at, after)
            ):
                found |= set(range(at, after + 1))
    return found


def _whole(read: _Read, name: Sequence[_Word], telling: Sequence[int]) -> set[int]:
    """`name` where only one of its words tells whose it is ("Sara A."): all of it, in order."""
    if not telling or len(name) == 1:
        return set()
    plain = [word.plain for word in name]
    return {
        at
        for hit in read.plain.get(plain[telling[0]], ())
        if (first := hit - telling[0]) >= 0
        and [word.plain for word in read.words[first : first + len(name)]] == plain
        and (not read.words[hit].small or name[telling[0]].small)
        and read.together(first, first + len(name) - 1)
        for at in range(first, first + len(name))
    }


def _continues(read: _Read, one: int, other: int, hits: _Hits) -> bool:
    between = read.words[one + 1 : other]
    if len(between) > BETWEEN:
        return False
    spelled = any(hits[one].values()) and any(hits[other].values())
    return (spelled or all(word.links for word in between)) and read.together(one, other)


def _run(read: _Read, run: Sequence[int], hits: _Hits, name: Sequence[_Word]) -> set[int]:
    """The words of one run, with the initials and links inside it, or none where it is too little
    of the name."""
    used: dict[int, bool] = {}
    sounds = 0
    for at in run:
        free = [place for place in hits[at] if place not in used]
        if free:
            place = max(free, key=hits[at].__getitem__)
            used[place] = hits[at][place]
            sounds += max(len(read.words[at].sound), len(name[place].sound))
    if sum(used.values()) < 2 and (len(used) < 2 or sounds < ENOUGH_SOUNDS):
        return set()
    return {at for at in range(run[0], run[-1] + 1) if at in hits or read.words[at].links}


class _Kept:
    """The words that stay: the person's own, and the course's and the university's."""

    def __init__(self, text: str, names: Sequence[Sequence[_Word]]) -> None:
        self._plain: set[str] = set()
        self._like: set[tuple[bool, str]] = set()
        self._sound: set[tuple[bool, str]] = set()
        words = {_written(each) for each in {m["word"].casefold() for m in _WORD.finditer(text)}}
        small = {word for word in words if word.small}
        # "On" is in most messages, and is not the person writing the name Ali.
        words -= small - (_as_names(_Read(_around_small(text)), names) if small else set())
        for word in words:
            for form in (word, *map(_word, _unjoined(word))):
                bare = _bare(form)
                self._plain.add(form.plain)
                self._like.add((form.arabic, bare.like))
                self._sound.add((form.arabic, bare.sound))

    def holds(self, word: _Word) -> bool:
        """Whether this word is among them, in whatever spelling or script."""
        for form in (word, *map(_word, _unjoined(word))):
            bare = _bare(form)
            if (
                form.plain in self._plain
                or (form.arabic, bare.like) in self._like
                # Of one consonant, half the words of the other script would do.
                or (len(bare.sound) > 1 and (not form.arabic, bare.sound) in self._sound)
            ):
                return True
        return False


def _around_small(text: str) -> str:
    """The small words of `text` with the three words on either side, which is all that tells what
    they are: a long message is not read a second time for them."""
    spans = []
    near: set[int] = set()
    for at, match in enumerate(_WORD.finditer(text)):
        spans.append(match.span())
        if "ى" in match["word"] and _SMALL.fullmatch(_letters(match["word"])):
            near.update(range(at - 3, at + 4))
    parts: list[str] = []
    last = -1
    for at in sorted(near):
        if 0 <= at < len(spans):
            # What stood between two words stays; what was left out is too wide to be a name's gap.
            parts.append(text[spans[last][1] : spans[at][0]] if at == last + 1 > 0 else "\n" * 4)
            parts.append(text[slice(*spans[at])])
            last = at
    return "".join(parts)


def _as_names(read: _Read, names: Sequence[Sequence[_Word]]) -> set[_Word]:
    """The small words of a message that are a word of one of `names` there: after "بن", or beside
    another word of the same name."""
    found = set()
    for name in names:
        hits, _ = _hits(read, name)
        for at in hits:
            if read.words[at].small and (
                (at > 0 and read.words[at - 1].plain == "بن")
                or any(
                    hits.get(near, {}).keys() - hits[at].keys()
                    and read.together(min(at, near), max(at, near))
                    for near in (read.beside(at, -1), read.beside(at, 1))
                )
            ):
                found.add(read.words[at])
    return found


def _literal(text: str) -> re.Pattern[str]:
    """Finds `text` as it stands, or percent-encoded as in an address."""
    letters = "".join(
        letter if letter.isalnum() else f"(?:{re.escape(letter)}|%{ord(letter):02x})"
        for letter in text
    )
    return re.compile(rf"(?<![\w.+-]){letters}(?![\w-])", re.IGNORECASE)


class Names:
    """What identifies the people one question could be about, and what of it the person asking
    wrote themselves. Made once for a walk, for all its sources (`Withheld`)."""

    def __init__(self, people: Sequence[Person], request: SourceRequest) -> None:
        self._typed = request.typed or ""
        self._about = " ".join(filter(None, (request.about, request.place)))
        self._names = []
        self._literals: list[str] = []
        for person in people:
            name = (person.name or "").strip()
            words = itertools.islice(_WORD.finditer(name), NAME_WORDS)
            self._names.append([_written(match["word"]) for match in words])
            self._literals += [person.email, str(person.id), person.id.hex]
            if _HANDLE.fullmatch(name):
                self._literals.append(name)

    @cached_property
    def _kept(self) -> _Kept:
        return _Kept("\n\n\n\n".join((self._typed, self._about)), self._names)

    def without(self, request: SourceRequest) -> SourceRequest | None:
        """`request` as an outside source may be asked it, or `None` where taking the names out
        left nothing to look for. What it is about (`about`, `place`) is never changed, and never
        asked alone: it would find pages about a course's title."""
        query = self._clean(request.query)
        hint = self._clean(request.hint) if request.hint is not None else None
        # Together, because they are asked together: a first and a family name can be two terms.
        terms = tuple(
            filter(_WORD.search, self._clean("\n".join(request.translated_terms)).split("\n"))
        )
        if (query, hint, terms) == (request.query, request.hint, request.translated_terms):
            return request
        asked = next(
            (each for each in (query, hint, " ".join(terms)) if each and _WORD.search(each)), None
        )
        if asked is None:
            return None
        return replace(request, query=asked, hint=hint or None, translated_terms=terms)

    def _clean(self, text: str) -> str:
        """`text` without what identifies anybody here, but for the words that stay."""
        if text == self._typed:
            return text
        left = text
        folded = unquote(text).casefold()
        for literal in self._literals:
            if literal.casefold() in folded:
                pattern = _literal(literal)
                if not pattern.search(self._typed):
                    left = pattern.sub("", left)
        read = _Read(left)
        named = set[int]().union(*(_named(read, name) for name in self._names))
        for at in sorted(named, reverse=True):
            if not self._kept.holds(read.words[at]):
                start, end = read.spans[at]
                left = left[:start] + left[end:]
        if left == text:
            return text
        return "\n".join(
            _SPACES.sub(" ", line).strip() for line in _EMPTY_PAIRS.sub("", left).split("\n")
        )


class NamesWithheld:
    """A source outside Eulen, asked only what does not say who is asking."""

    def __init__(self, source: Source, *, database: Database) -> None:
        self._source = source
        self._database = database

    @property
    def kind(self) -> SourceKind:
        return self._source.kind

    def available(self) -> bool:
        return self._source.available()

    async def search(self, request: SourceRequest) -> SourceOutcome:
        started = time.monotonic()
        limit = asyncio.timeout(request.deadline_seconds)
        try:
            # One source at a time, so that the first does for all of them what is done once.
            async with limit, request.withheld.lock:
                names = request.withheld.names
                if names is None:
                    names = Names(await self._people(request), request)
                    request.withheld.names = names
                # On a thread: a long message takes longer to read than the loop may be held. One
                # still waiting for its turn when the time is up is never read.
                long = len(request.query) + len(request.typed or "") > LONG
                asked = await asyncio.get_running_loop().run_in_executor(
                    _LONG_READS if long else None, names.without, request
                )
        except TimeoutError:
            if not limit.expired():
                raise
            return self._not_asked(NotCheckedReason.BUDGET_EXHAUSTED)
        if asked is None:
            return self._not_asked(NotCheckedReason.NO_PROVIDER_SELECTED)
        left = request.deadline_seconds - (time.monotonic() - started)
        if left < MINIMUM_RUNG_SECONDS:
            return self._not_asked(NotCheckedReason.BUDGET_EXHAUSTED)
        return await self._source.search(replace(asked, deadline_seconds=left))

    def _not_asked(self, reason: NotCheckedReason) -> SourceOutcome:
        return SourceOutcome(
            source=self.kind, rung=0, state=CapabilityState.NOT_CHECKED, not_checked_reason=reason
        )

    async def _people(self, request: SourceRequest) -> list[Person]:
        """Whose names the words of this request could hold.

        A deleted account is among them: its messages are still in the conversation, under its
        name. A request that is nobody's (the evaluation harness, a sweep) can name no one.
        """
        if request.shared and request.thread_id is None:
            raise ValueError("A shared question has to say which thread it is asked in.")
        user_id = principal(request)
        if user_id is None:
            return []
        wrote = (
            sa.select(sa.func.coalesce(_MESSAGES.c.author_user_id, _THREADS.c.user_id))
            .join(_THREADS, _THREADS.c.id == _MESSAGES.c.thread_id)
            .where(_MESSAGES.c.thread_id == request.thread_id)
        )
        members = (
            sa.select(_MEMBERS.c.user_id)
            .join(_THREADS, _THREADS.c.shared_thread_id == _MEMBERS.c.group_id)
            .where(_THREADS.c.id == request.thread_id)
        )
        whose = sa.union(sa.select(sa.literal(user_id, _UUID)), wrote, members)
        async with self._database.session() as session:
            rows = await session.execute(
                sa.select(User.id, User.display_name, User.email).where(User.id.in_(whose))
            )
            return [Person(id=row.id, name=row.display_name, email=row.email) for row in rows]


__all__ = ["Names", "NamesWithheld", "Person"]
