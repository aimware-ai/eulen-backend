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

- **The whole name**, where it is more than one word, spelled as it is on the account whatever its
  case, accents, vowel marks or hamza.
- **Two or more words of a longer name, in its order**, whatever stands between them of "bin" or
  "van". This also matches another spelling and the other script (Ahmad, Ahmed, أحمد), compared by
  consonants, where the words are long enough together for that to mean anything (`SOUNDS_ALIKE`).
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
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Final

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from eulen.accounts.models import User
from eulen.accounts.reference import normalise
from eulen.data.engine import Database
from eulen.knowledge.models import CapabilityState, NotCheckedReason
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

SOUNDS_ALIKE: Final = 5
"""How many sounds (`_Word.sound`) the matched words need between them before sounding alike is
taken for being the same name. "Sara Ahmad" has six. "Omar Ali" has five, "Rana Zaid" four, which
ordinary words reach together too often."""

_LINKS: Final = frozenset(
    {"bin", "ben", "ibn", "bint", "van", "von", "der", "den", "de", "di", "da", "la"}
    | {"بن", "ابن", "بنت"}
)
"""What joins the words of a name and identifies nobody: "van der" is also in "van der Waals"."""

_HANDLE: Final = re.compile(r"(?=.*[\d_])(?=.*[^\W\d_])\S+")

_GAP: Final = re.compile(r"[^\w]{1,3}")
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
    "اعءويېهحخجغشسصثتطذدضزظقكبفلمنر", "aaawyyhhxjj$sstttdddzzkkbflmnr"
)
_ARTICLE: Final = re.compile(r"(?:ال|[ae]l)(?=.{3})")
_JOINED: Final = re.compile(r"[وف]?[بكل]?(?=.{3})")
"""The article, and what Arabic joins to the front of a word: "and", "so", "by", "like", "to"."""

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
    start: int
    end: int
    plain: str
    """The word without case, accents, vowel marks or hamza."""

    sound: str
    """Its consonants, one letter to each whichever script it is in, and whether it opens with a
    vowel: "Ahmad", "Ahmed" and أحمد are all `ahmd`."""

    bare: str
    """`sound` without the article: people write Zoubi for الزعبي."""

    @property
    def names(self) -> bool:
        """Whether it can be a word of a name that says whose it is."""
        return len(self.plain) > 1 and not self.plain.isdigit() and self.plain not in _LINKS


def _words(text: str) -> list[_Word]:
    return [
        _word(_plain(match["word"]), match.start(), match.end()) for match in _WORD.finditer(text)
    ]


def _word(plain: str, start: int = 0, end: int = 0) -> _Word:
    return _Word(start, end, plain, _sound(plain), _sound(_ARTICLE.sub("", plain, count=1)))


def _plain(word: str) -> str:
    letters = "".join(filter(str.isalnum, unicodedata.normalize("NFKD", word)))
    # `normalise` makes one letter of ى and ي, for a name typed from memory. Here that would make
    # the name علي of the word على, "on".
    return normalise(letters.replace("ى", "ې"))


def _sound(plain: str) -> str:
    once = re.sub(r"(.)\1", r"\1", plain)
    if is_arabic(None, once):
        heard = once.translate(_ARABIC_LETTERS)
    else:
        for written, sound in _LATIN_SOUNDS:
            once = once.replace(written, sound)
        heard = once.translate(_LATIN_LETTERS)
    heard = heard.removesuffix("h")
    return heard[:1] + re.sub("[awy]", "", heard[1:])


def _typed(word: _Word, kept: Iterable[_Word]) -> bool:
    """Whether the person wrote this word themselves, in whatever spelling or script. Two sounds are
    enough to say so across the scripts; within one, "all" would keep "Ali"."""
    forms = _forms(word)
    for own in kept:
        for form, other in itertools.product(forms, _forms(own)):
            if form.plain == other.plain:
                return True
            across = is_arabic(None, form.plain) != is_arabic(None, other.plain)
            if form.bare == other.bare and len(form.bare) >= (2 if across else 3):
                return True
    return False


def _forms(word: _Word) -> tuple[_Word, ...]:
    """An Arabic word as it stands, and without what is joined to its front."""
    without = _JOINED.sub("", word.plain, count=1)
    return (word,) if without == word.plain else (word, _word(without))


def _named(text: str, words: Sequence[_Word], name: Sequence[_Word]) -> set[_Word]:
    """The words of `text` that are `name`, by the rule in the module docstring."""
    found: set[_Word] = set()
    for first in range(len(words)):
        run = [first]
        pairs: list[tuple[_Word, _Word]] = []
        following = 0
        for index in range(first, len(words)):
            word = words[index]
            if index > first and not _GAP.fullmatch(text, words[index - 1].end, word.start):
                break
            # What Arabic joins to the front of a word is in front of the name's first.
            joined = "" if index > first else "[وف]?[بكل]?"
            place = next(
                (
                    place
                    for place in range(following, len(name))
                    if re.fullmatch(f"{joined}{re.escape(name[place].plain)}", word.plain)
                    or (word.sound and word.sound == name[place].sound)
                    or (place > 0 and word.bare and word.bare == name[place].bare)
                ),
                None,
            )
            if place is not None:
                pairs.append((word, name[place]))
                run = list(range(first, index + 1))
                following = place + 1
            elif not pairs or word.plain not in _LINKS:
                break
        if _is_name(pairs, name):
            found.update(words[index] for index in run)
    return found


def _is_name(pairs: Sequence[tuple[_Word, _Word]], name: Sequence[_Word]) -> bool:
    spelled = all(word.plain.endswith(own.plain) for word, own in pairs)
    telling = [own for _, own in pairs if own.names]
    if spelled and telling and len(pairs) == len(name) > 1:
        return True
    sounds = sum(max(len(word.sound), len(own.sound)) for word, own in pairs if own.names)
    return len(telling) > 1 and (spelled or sounds >= SOUNDS_ALIKE)


def _without(text: str, people: Sequence[Person], typed: str, about: str) -> str:
    """`text` without what identifies any of `people`, but for the words `typed` or `about` hold."""
    if text == typed:
        return text
    left = text
    for person in people:
        literals = [person.email, str(person.id), person.id.hex]
        if _HANDLE.fullmatch(name := (person.name or "").strip()):
            literals.append(name)
        for literal in literals:
            if literal.casefold() not in typed.casefold():
                left = re.sub(
                    rf"(?<![\w.+-]){re.escape(literal)}(?![\w-])", "", left, flags=re.IGNORECASE
                )
    words = _words(left)
    named: set[_Word] = set()
    for person in people:
        named |= _named(left, words, _words(person.name or ""))
    kept = _words(f"{typed} {about}") if named else []
    for word in sorted(named, key=lambda word: word.start, reverse=True):
        if not _typed(word, kept):
            left = left[: word.start] + left[word.end :]
    if left == text:
        return text
    return "\n".join(
        _SPACES.sub(" ", line).strip() for line in _EMPTY_PAIRS.sub("", left).split("\n")
    )


def without_names(request: SourceRequest, people: Sequence[Person]) -> SourceRequest | None:
    """`request` as an outside source may be asked it, or `None` where taking the names out left
    nothing to look for. What it is about (`about`, `place`) is never changed, and never asked
    alone: it would find pages about a course's title."""
    typed = request.typed or ""
    about = " ".join(filter(None, (request.about, request.place)))

    def clean(text: str) -> str:
        return _without(text, people, typed, about)

    query = clean(request.query)
    hint = clean(request.hint) if request.hint is not None else None
    # Together, because they are asked together: a first name and a family name can be two terms.
    terms = tuple(filter(None, clean("\n".join(request.translated_terms)).split("\n")))
    if (query, hint, terms) == (request.query, request.hint, request.translated_terms):
        return request
    asked = next((each for each in (query, hint, " ".join(terms)) if each and _words(each)), None)
    if asked is None:
        return None
    return replace(request, query=asked, hint=hint or None, translated_terms=terms)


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
        async with asyncio.timeout(request.deadline_seconds):
            people = await self._people(request)
        asked = without_names(request, people)
        if asked is None:
            return SourceOutcome(
                source=self.kind,
                rung=0,
                state=CapabilityState.NOT_CHECKED,
                not_checked_reason=NotCheckedReason.NO_PROVIDER_SELECTED,
            )
        left = request.deadline_seconds - (time.monotonic() - started)
        return await self._source.search(replace(asked, deadline_seconds=max(0.0, left)))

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
        async with self._database.session() as session:
            rows = await session.execute(
                sa.select(User.id, User.display_name, User.email).where(
                    sa.or_(User.id == user_id, User.id.in_(wrote.union(members)))
                )
            )
            return [Person(id=row.id, name=row.display_name, email=row.email) for row in rows]


__all__ = ["NamesWithheld", "Person", "without_names"]
