"""Resolving free-text university and major input onto reference entities (§4.2, §5.4).

§4.2: *free-text onboarding input resolves to one, or is stored unresolved.* Both halves
are here.

**Resolution is alias-aware and normalisation-first.** A student types what they call
their university — `JUST`, `Jordan University of Science and Technology`,
`جامعة العلوم والتكنولوجيا الأردنية`, or the same with a stray double space — and all of
them have to reach one row, because §10.5's silo selection is keyed on the id and two
ids for one university is two half-populated silos.

**The unresolved path creates a real row, flagged uncurated.** `users.university_id` is
therefore always a real foreign key and no downstream consumer has two places to look
for the same fact. Curation later folds an uncurated row into a canonical one by adding
its `match_key` to that row's aliases, and `fold` then moves everything that named the
uncurated row — students, their remembered facts, books — onto the canonical id. Every
comparison downstream is of ids (`knowledge.silos`, `memory.service.holds`), so a student left
on the old id would lose their own university's books the day it was curated.

**Normalisation is deliberately shallow, and Arabic is why.** Case folding, whitespace
collapsing, punctuation stripping, Arabic tatweel and diacritic removal, and the
alef/yeh/teh-marbuta variants that a keyboard produces interchangeably. What it does not
do is stem, transliterate, or fuzzy-match: a distance metric that merged
`Jordan University` with `Jordan University of Science and Technology` would be a silent
retrieval-scope error, and §22.1's equal-languages standard means any such rule would
have to be as reliable in Arabic as in English before it could ship.
"""

from __future__ import annotations

import logging
import re
import unicodedata
import uuid
from collections.abc import Iterable
from typing import Final, TypeVar

from sqlalchemy import or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import Language, Major, ReferenceEntityMixin, University

logger = logging.getLogger(__name__)

MAX_NAME_LENGTH: Final = 200
"""Ceiling on an accepted university or major name.

Not a schema length — §4.2 names none and columns are `TEXT` (§4.2's conventions). It is
an input bound: the longest real university name is well under this, and without one an
uncurated row is an unbounded, student-authored string in a shared reference table.
"""

_ARABIC_DIACRITICS: Final = re.compile(r"[ؐ-ًؚ-ٰٟۖ-ۭ]")
"""Harakat, tanwin, shadda, sukun and the Quranic marks.

Arabic is ordinarily written without them, so two spellings of one name differ by their
presence far more often than by anything meaningful.
"""

_TATWEEL: Final = "ـ"
"""The kashida. Purely typographic elongation — `جـــامعة` is `جامعة`."""

_ARABIC_FOLDING: Final = str.maketrans(
    {
        "آ": "ا",  # آ  alef with madda      → alef
        "أ": "ا",  # أ  alef with hamza above → alef
        "إ": "ا",  # إ  alef with hamza below → alef
        "ٱ": "ا",  # ٱ  alef wasla            → alef
        "ى": "ي",  # ى  alef maksura          → yeh
        "ة": "ه",  # ة  teh marbuta           → heh
    }
)
"""Letter variants a keyboard produces interchangeably.

Not orthographic corrections — each pair is genuinely distinct in careful writing. They
are folded because a student typing their own university's name will use whichever the
keyboard offered, and a reference lookup that treated `جامعه` and `جامعة` as different
institutions would be wrong in the ordinary case rather than the unusual one.
"""

_NON_ALPHANUMERIC: Final = re.compile(r"[^\w\s]", flags=re.UNICODE)
_WHITESPACE: Final = re.compile(r"\s+")

Entity = TypeVar("Entity", University, Major)


def normalise(value: str) -> str:
    """The comparison form of a name: the `match_key`, and every alias's stored form.

    Unicode NFKC first, so a compatibility-composed character and its canonical
    equivalent do not become two entities. Then Arabic folding, then punctuation and
    whitespace. Case folding rather than lower-casing, which is the difference that
    matters for any script with a one-to-many case mapping.
    """
    text = unicodedata.normalize("NFKC", value).strip()
    text = text.replace(_TATWEEL, "")
    text = _ARABIC_DIACRITICS.sub("", text)
    text = text.translate(_ARABIC_FOLDING)
    text = _NON_ALPHANUMERIC.sub(" ", text)
    return _WHITESPACE.sub(" ", text).strip().casefold()


JOINED: Final = r"(?:[وف]?(?:لل|[بكلع]?ه?ال|[بكل])?)"
"""What Arabic writes onto the front of a word, as a pattern over `normalise`d text: "and", then
"at", "like" or "to", then "the" (وللامتحان is "and for the exam"). Everyday Jordanian joins "on
the" and "this" as well (عالجامعة, هالفصل)."""


def names_in(text: str, names: Iterable[str]) -> set[str]:
    """Those of `names` that `text` holds as whole words, all of them `normalise`d.

    **Each word is read once, and the longest name first.** "Jordan University" is not named by
    "Jordan University of Science and Technology".

    **A name counts behind the letters joined to it** (`JOINED`): "بجامعة اليرموك" is "at Yarmouk
    University". A single Arabic word with a letter in front is as likely another word, so it counts
    there only where its own article does: "بالطب" is medicine, but "بتاريخ" dates an exam rather
    than naming history, and "كفن" is a shroud.
    """
    # Few of the names are in the text at all, and only those need their pattern built.
    held = sorted(
        (name for name in names if name.removeprefix("ال") in text), key=len, reverse=True
    )
    if not held:
        return set()
    each = "|".join(f"({_written(name)})" for name in held)
    return {
        name
        for found in re.finditer(rf"(?<!\S)(?:{each})(?!\S)", text)
        for name, part in zip(held, found.groups(), strict=True)
        if part is not None
    }


def _written(name: str) -> str:
    bare = name.removeprefix("ال")
    if " " in name or name.isascii():
        return JOINED + bare
    if name == bare:
        return name
    return rf"[وف]?(?:[بكع]?ه?ال|لل|ل(?=ل)){bare}"


class ReferenceNameTooLongError(ValueError):
    """A submitted university or major name exceeds `MAX_NAME_LENGTH`."""

    def __init__(self, length: int) -> None:
        self.length = length
        super().__init__(
            f"A university or major name may be at most {MAX_NAME_LENGTH} characters; "
            f"this one is {length}."
        )


class ReferenceResolver:
    """Resolves free text onto a reference entity within a caller-supplied session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _find(self, entity: type[Entity], key: str) -> Entity | None:
        # `aliases.contains([key])` is Postgres' `@>` on a text array — the array
        # containment operator, not a substring test. It is written this way rather than
        # as `.any(key)` because on a `Mapped[list[str]]` that name belongs to the
        # relationship comparator, which is a different operator that happens to compile.
        found = await self._session.execute(
            select(entity)
            .where(or_(entity.match_key == key, entity.aliases.contains([key])))
            # Curated first: an uncurated row that a curation pass has since folded into
            # a canonical one by aliasing its key would otherwise keep winning, and every
            # student who typed that spelling would stay on the orphan.
            .order_by(entity.curated.desc())
            .limit(1)
        )
        return found.scalars().first()

    async def same(
        self, entity: type[Entity], previous_id: uuid.UUID | None, resolved: Entity
    ) -> bool:
        """Whether `resolved` is the entity a student already holds, however it is spelled.

        Two rows can be one institution: curation folds an uncurated row into a canonical
        one by adding its `match_key` to the canonical row's aliases, and a student holds the
        uncurated id until `fold` has run. So an edit that resolves to a different id is
        not always a change — re-saving the spelling they typed a year ago now reaches the
        curated row, and reading that as a move to a new university would announce a
        change that did not happen and set aside everything tied to the old one (§11.7).

        Same when the ids match, or when either row's key is an alias of the other's. No
        fuzzy matching, for the reason the module docstring gives.
        """
        if previous_id is None:
            return False
        if previous_id == resolved.id:
            return True
        previous = await self._session.get(entity, previous_id)
        if previous is None:  # pragma: no cover — a held id is a real foreign key
            return False
        return previous.match_key in resolved.aliases or resolved.match_key in previous.aliases

    async def superseded(
        self, entity: type[Entity], held_id: uuid.UUID | None, resolved: Entity | None
    ) -> bool:
        """Whether a student holds an uncurated row that `resolved`, a curated one, has taken in."""
        if held_id is None or resolved is None or held_id == resolved.id or not resolved.curated:
            return False
        return await self.same(entity, held_id, resolved)

    async def resolve(self, entity: type[Entity], value: str) -> Entity:
        """Return the entity `value` names, creating an uncurated row if none matches.

        The insert is `ON CONFLICT DO NOTHING` on `match_key` followed by a re-read, not
        an insert-and-hope: two students typing the same unrecognised name at the same
        moment must end up on one row, and the unique index is the only thing that
        actually guarantees that. The re-read is what turns a lost race into the winner's
        row rather than into an error.
        """
        trimmed = value.strip()
        if len(trimmed) > MAX_NAME_LENGTH:
            raise ReferenceNameTooLongError(len(trimmed))

        key = normalise(trimmed)
        found = await self._find(entity, key)
        if found is not None:
            return found

        await self._session.execute(
            insert(entity)
            .values(match_key=key, canonical_name_en=trimmed, curated=False)
            .on_conflict_do_nothing(index_elements=[entity.match_key])
        )
        created = await self._find(entity, key)
        if created is None:  # pragma: no cover — the row was just inserted or already there
            raise RuntimeError(f"{entity.__tablename__} row for {key!r} vanished after insert")

        logger.info(
            "Uncurated reference entity in use",
            extra={"reference_table": entity.__tablename__, "reference_id": str(created.id)},
        )
        return created


_REFERENCES: Final = text(
    """
    SELECT target.relname,
           quote_ident(namespace.nspname) || '.' || quote_ident(source.relname),
           quote_ident(attribute.attname)
      FROM pg_constraint AS reference
      JOIN pg_class AS target ON target.oid = reference.confrelid
      JOIN pg_class AS source ON source.oid = reference.conrelid
      JOIN pg_namespace AS namespace ON namespace.oid = source.relnamespace
      JOIN pg_attribute AS attribute
        ON attribute.attrelid = reference.conrelid AND attribute.attnum = reference.conkey[1]
     WHERE reference.contype = 'f'
       AND reference.confrelid IN (to_regclass('universities'), to_regclass('majors'))
       AND cardinality(reference.conkey) = 1
     ORDER BY source.relname <> 'users', 2, 3
    """
)
"""Every column that names a university or a major, as the database itself declares them: the table
it names, its own table, and its name.

Read from the catalogue rather than listed here: the tables belong to packages above this one
(`user_memories`, `corpus_documents`), and a table added later is moved without anyone
remembering to add it.

`users` first, because whoever writes what belongs to an account locks the account before it
(`ledger.lock_account`). In the other order a fold holding a student's fact and a request holding
their account would each wait for the other."""

_FOLDED: Final = """
    SELECT uncurated.id AS held, (array_agg(canonical.id))[1] AS canonical
      FROM {table} AS uncurated
      JOIN {table} AS canonical
        ON canonical.curated AND uncurated.match_key = ANY (canonical.aliases)
     WHERE NOT uncurated.curated
     GROUP BY uncurated.id
    HAVING count(*) = 1
"""
"""Each uncurated row and the one curated row that claims its name. A name two curated rows claim
is a curation mistake and is left where it is: moving it would be a guess."""


async def fold(session: AsyncSession) -> int:
    """Move everything that names a folded-in uncurated row onto its canonical one, and return
    how many references moved.

    **One transaction, and every reference in it.** A student's profile, the facts tied to that
    university or major (§11.7) and the books scanned for it move together, so no read can see a
    student at one id and their memory at another. It is not a change of context: nothing is
    announced and `context_changed_at` is not touched, because the student is where they were.

    Idempotent, and safe beside live traffic. The uncurated row stays, so a write that resolved
    it a moment earlier still satisfies its foreign key, and the next run moves that one too.
    """
    moved = 0
    references = await session.execute(_REFERENCES)
    for table, source, column in references.all():
        # `source` and `column` are quoted identifiers from the database's own catalogue, and
        # `table` is one of the two `_REFERENCES` names: no value here comes from a caller.
        result = await session.execute(
            text(
                f"UPDATE {source} AS source SET {column} = folded.canonical "
                f"FROM ({_FOLDED.format(table=table)}) AS folded "
                f"WHERE source.{column} = folded.held RETURNING 1"
            )
        )
        moved += len(result.all())
    if moved:
        logger.info("References moved onto curated entities", extra={"moved": moved})
    return moved


def display_name(entity: ReferenceEntityMixin, arabic: bool) -> str:
    """The entity's name in the reader's language, falling back rather than blanking.

    An uncurated row has no Arabic name, and neither does a curated one whose Arabic
    form has not been supplied yet. Showing the English name is the honest fallback;
    showing an empty string, or machine-translating on the fly, would each be worse in a
    different way — one loses the fact, the other invents it (§22.1).
    """
    if arabic and entity.canonical_name_ar:
        return entity.canonical_name_ar
    return entity.canonical_name_en


def display_language(entity: ReferenceEntityMixin, arabic: bool) -> Language:
    """The language `display_name` returns for the same arguments.

    Arabic where the reader's language is Arabic and the row has an Arabic name, or where Arabic
    is the only name it has; the English name otherwise, including as the fallback for an Arabic
    reader. What a response's
    `Content-Language` names, so it says what the body holds rather than what was asked for.
    """
    if entity.canonical_name_ar and (arabic or english_name(entity) is None):
        return Language.AR
    return Language.EN


def english_name(entity: ReferenceEntityMixin) -> str | None:
    """The entity's English name, or `None` for one its university names in Arabic only, whose
    `canonical_name_en` repeats the Arabic (`models.ReferenceEntityMixin`)."""
    if entity.canonical_name_en == entity.canonical_name_ar:
        return None
    return entity.canonical_name_en
