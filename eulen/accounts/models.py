"""The identity and reference tables of §4.2's `accounts` domain.

**`users.id` is an Eulen-owned UUID, never the identity provider's subject** (§32.4,
§32.67). Every foreign key in the schema references it, and the provider's subject lives
only in `user_identities` — which is what makes changing identity provider a rewrite of
one small table rather than a re-keying of the database. Binding the primary key to the
provider's subject is convenient, and it is precisely what makes an identity provider
unswappable.

**Which columns of §4.2's `users` are here, and why the rest are not.** Each column
arrives with the phase that owns the capability it gates, because a preference's default,
its tier rule and its server-side refusal are one decision and belong to whoever is
equipped to make it. Phase 3 created identity, the email gate, the optional profile of
§5.4 and the language every user-visible string is resolved by (§22.1); Phase 5 adds
`reasoning_default` alongside §9.5's tier gate and its refusal. Phase 8 adds
`web_search_enabled` alongside §10.9's toggleable web-search rung and the separate quota
that meters it. Phase 10 adds `council_reasoning_default` alongside §13.4's own dial and
`timezone` alongside §14.2's scheduler. `sounds_enabled` follows the founders' decision D4
that interface sound is on by default and stored per account, and `reduce_motion` follows
D10 that the client's own "Reduce motion" setting is off by default and stored per account.
Adding each later is an ordinary additive migration under expand-migrate-contract (§30.4).

**Enumerated columns are native Postgres enums with explicit names.** Standard
PostgreSQL, so §32.67 is unaffected, and a named type is one Alembic can create and drop
deterministically — an unnamed one is the kind of leftover that makes the *second*
upgrade after a rollback fail.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base, UnknownEnumValue, UserScopedMixin, native_enum, read_tolerant_enum


class Role(StrEnum):
    """§5.5: who Eulen is helping, and so what its help is (founder decision, 2026-12-21).

    It decides three things and nothing else: which studies the profile holds
    (`accounts.service.REQUIRED`), how every surface's model is told to help
    (`inference.audience`), and whether the student's Courses are open to them
    (`accounts.catalogue.open_to`). No admin visibility and no quota difference: it **appears in
    no authorization module and nowhere in the metering path** — a property
    `tests/eulen/accounts/test_role.py` holds against the source tree, because it is the kind of
    rule that erodes the first time someone needs a quick admin view.
    """

    STUDENT = "student"
    """Studies courses and takes exams."""

    LECTURER = "lecturer"
    """Teaches courses, and writes, sets and corrects their exams."""

    RESEARCHER = "researcher"
    """Does research. Nothing is assumed of them: no study plan, no degree, no teaching."""


class ProfileField(StrEnum):
    """A field setup asks for, in the order it asks (§5.4)."""

    COUNTRY = "country"
    ROLE = "role"
    UNIVERSITY = "university"
    MAJOR = "major"
    ACADEMIC_YEAR = "academic_year"


class Language(StrEnum):
    """§22.1: English and MSA are equal, not primary-and-afterthought.

    Every user-visible string this backend emits exists in both and is resolved by
    `users.preferred_language`. There is no English-only error path.
    """

    EN = "en"
    AR = "ar"


DEFAULT_LANGUAGE: Final = Language.EN
"""The language for a user who has not chosen one, and for an unauthenticated caller
whose `Accept-Language` says nothing usable.

A default is unavoidable — some string has to be emitted before anyone has expressed a
preference — and English being it reflects the authoring order §6 of `EULEN_VOICE.md`
already records, not a judgement that Arabic is secondary.
"""


class PresenceMode(StrEnum):
    """How a student's presence is shown to the people they share a study group with (§16.6)."""

    AUTOMATIC = "automatic"
    """Online while a session of theirs is active, away while every one is idle, offline when
    none is connected."""

    BUSY = "busy"
    """Busy while any session of theirs is connected, offline when none is: busy says "here, but
    not to be interrupted", which is untrue of someone who is not here."""

    INVISIBLE = "invisible"
    """Offline to everyone, whatever their sessions say."""


class PictureSource(StrEnum):
    """Where a profile picture came from (§16.6). An account holds at most one of each."""

    UPLOAD = "upload"
    """A picture the student uploaded. Shown in preference to the provider's."""

    PROVIDER = "provider"
    """The picture their identity provider supplied at sign-in, fetched and re-encoded here."""


class PictureModerationAction(StrEnum):
    """What an operator did to an account's picture (§16.6's moderation)."""

    REMOVED = "removed"
    """Every picture the account held was removed; it shows initials."""

    SUSPENDED = "suspended"
    """The account may no longer set a picture: uploads are refused, the provider's is not
    fetched."""

    RESTORED = "restored"
    """A suspension was lifted."""


class ReferenceEntityMixin:
    """The shared shape of §4.2's normalised reference entities.

    `universities` and `majors` differ only in what they name, so they share a mixin
    rather than a base class — a shared base would put them in one inheritance
    hierarchy and invite a query that returns both.
    """

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    match_key: Mapped[str] = mapped_column(unique=True, nullable=False)
    """The normalised form of the canonical name, and the entity's resolution key.

    Not in §4.2's column list, and not an architectural addition either: it is what makes
    resolution a unique-index lookup instead of a scan, and — more importantly — what
    makes the unresolved-value path race-safe. Two students typing the same unrecognised
    university at the same moment must end up on one row, and a unique constraint is the
    only thing that guarantees that.
    """

    canonical_name_en: Mapped[str] = mapped_column(nullable=False)
    """The entity's English name. For an uncurated row this is the student's own text, stored as
    they typed it; for a curated one its university publishes in Arabic only, the Arabic name
    again (`reference.english_name`), so the column is never a blank and never a translation."""

    canonical_name_ar: Mapped[str | None] = mapped_column(default=None)
    """The entity's Arabic name, where one is known. Null on an uncurated row, and the
    English name is displayed in its place rather than a blank (§22.1 requires equal
    polish, not an invented translation)."""

    aliases: Mapped[list[str]] = mapped_column(
        ARRAY(Text()), server_default=text("'{}'::text[]"), nullable=False
    )
    """Alternate normalised spellings that resolve to this entity — abbreviations,
    transliterations, former names. Stored already normalised, so resolution compares
    like with like.

    The PostgreSQL `ARRAY` rather than the generic one, because only the dialect type
    implements the containment operator resolution matches on (`@>`). §4.1 already fixes
    the database as PostgreSQL plus pgvector, so this narrows nothing §32.67 was keeping
    open.
    """

    curated: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), nullable=False)
    """Whether this row was curated or created from an unrecognised value (§4.2).

    §4.2 says free-text input "resolves to one, or is stored unresolved", and this is
    where unresolved lives: a real row, so `users.university_id` is always a real
    foreign key and no downstream consumer has two places to look. The flag is what
    keeps the curated set identifiable — and what lets curation later fold an uncurated
    row into a canonical one by adding its `match_key` to that row's aliases.

    It is never surfaced. A student is not told their university was unrecognised.
    """


class University(Base, ReferenceEntityMixin):
    """§4.2's `universities`."""

    __tablename__ = "universities"

    country: Mapped[str | None] = mapped_column(default=None)
    """ISO 3166-1 alpha-2, where known.

    On `universities` only. §4.2 lists the column once for the pair, but a major is not
    country-scoped, and a column that is null on every row of a table is schema that
    misdescribes the thing it models.
    """

    logo: Mapped[str | None] = mapped_column(default=None)
    """The key of the university's logo, which the client ships as a file of that name, or null
    where the catalogue has none and the client draws initials instead."""

    grading: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)
    """How the university marks a course, as it publishes it (`accounts.catalogue.Grading`)."""

    handbook: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None, deferred=True)
    """Its rules, dates, systems and services, each with its source (`accounts.handbook.Handbook`).

    Deferred: a university is read on every turn for its name, and this is tens of kilobytes that
    only a message about the university needs (`accounts.catalogue.handbook_of`)."""


class Major(Base, ReferenceEntityMixin):
    """§4.2's `majors`."""

    __tablename__ = "majors"


COURSE_LINKED: Final = "course_id IS NOT NULL"
"""The predicate of every `ix_<table>_user_id_course_id` index: only rows that belong to a course
are listed by one, so the index stays the size of what course pages read."""


class Programme(Base):
    """`programmes`: one major as one university offers it — the pair a student picks in
    onboarding, and what decides which courses are theirs (`ProgrammeCourse`).

    Catalogue data, written only by the importer (`accounts.catalogue`). A major is named once
    across universities (`Major`), so two universities' Computer Science programmes share a major
    and keep their own faculties and courses here.
    """

    __tablename__ = "programmes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["university_id"], ["universities.id"], name="fk_programmes_university_id_universities"
        ),
        ForeignKeyConstraint(["major_id"], ["majors.id"], name="fk_programmes_major_id_majors"),
        UniqueConstraint("university_id", "major_id", name="uq_programmes_university_id_major_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    university_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    major_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    faculty_en: Mapped[str | None] = mapped_column(default=None)
    faculty_ar: Mapped[str | None] = mapped_column(default=None)
    """The faculty that teaches the programme, where the catalogue names it."""


class Course(Base):
    """`courses`: one course of one university, as its catalogue names it.

    **In the language its university published it.** Many study plans name a course in one
    language only. The other name is then null, never a translation, and a reader sees the name
    there is (`name`).

    **Never deleted.** A student's files, card sets and conversations name a course
    (`course_id` on each), so a course a later import no longer lists is marked `withdrawn_at`:
    it leaves the catalogue's listings and stays readable wherever a student's own work names it.
    """

    __tablename__ = "courses"
    __table_args__ = (
        ForeignKeyConstraint(
            ["university_id"], ["universities.id"], name="fk_courses_university_id_universities"
        ),
        Index(
            "uq_courses_university_id_match_key",
            "university_id",
            "match_key",
            unique=True,
            postgresql_where=text("code IS NULL"),
        ),
        Index(
            "uq_courses_university_id_code",
            "university_id",
            "code",
            unique=True,
            postgresql_where=text("code IS NOT NULL"),
        ),
        CheckConstraint("name_en IS NOT NULL OR name_ar IS NOT NULL", name="named"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    university_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    code: Mapped[str | None] = mapped_column(default=None)
    """The university's own code for the course (`CS 101`), where it has one."""

    name_en: Mapped[str | None] = mapped_column(default=None)
    name_ar: Mapped[str | None] = mapped_column(default=None)
    match_key: Mapped[str] = mapped_column(nullable=False)
    """`reference.normalise` of the English name, or of the Arabic one where there is no other: how
    an import finds a course with no code again. Unique within a university among courses without a
    code only: two departments may each teach a "Field Training" under codes of their own."""

    search_key: Mapped[str] = mapped_column(nullable=False)
    """The names and codes it is known by, as `catalogue.search_key` writes them: what a search
    matches, so a student finds a course typing either name in either keyboard's spelling."""

    withdrawn_at: Mapped[datetime | None] = mapped_column(default=None)
    """When an import stopped listing the course, or null while it is listed."""

    credit_hours: Mapped[Decimal | None] = mapped_column(Numeric(4, 2), default=None)
    prerequisites: Mapped[list[str]] = mapped_column(
        ARRAY(Text()), server_default=text("'{}'::text[]"), nullable=False
    )
    """The codes of the courses of the same university this one builds on."""

    outline: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)
    """What the university publishes about the course: its description, topics, learning outcomes,
    textbooks and assessment (`accounts.catalogue.Outline`), or null where it publishes none."""

    def name(self, arabic: bool) -> str:
        """The course's name in the interface's language, or in the one it has."""
        first, other = (self.name_ar, self.name_en) if arabic else (self.name_en, self.name_ar)
        return first or other or ""


class Exam(Base, UserScopedMixin):
    """`exams`: a date the person saved for an exam of theirs (§32.130), on any plan.

    Their own word, never the university's timetable. The day and the time are wall-clock, in
    `timezone`, because that is what an exam is announced in; an instant would move with the
    zone's rules. In the account's export. Deleting the account hides them with everything else,
    and they are erased when its owner asks (§4.6).
    """

    __tablename__ = "exams"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_exams_user_id_users"),
        ForeignKeyConstraint(["course_id"], ["courses.id"], name="fk_exams_course_id_courses"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    course_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The course it is of, or null for an exam of something the catalogue does not hold."""

    title: Mapped[str] = mapped_column(Text(), nullable=False)
    on_date: Mapped[date] = mapped_column(nullable=False)
    at_time: Mapped[time | None] = mapped_column(default=None)
    """When it starts, or null where the person gave no time."""

    timezone: Mapped[str] = mapped_column(Text(), nullable=False)
    covers: Mapped[str | None] = mapped_column(Text(), default=None)
    """What it covers, in the person's own words, or null where they did not say. The catalogue
    knows a course's topics and never which of them an exam is on."""

    updated_at: Mapped[datetime] = mapped_column(nullable=False)
    """When it was last saved: what tells a calendar which copy of the event is newer."""


class ProgrammeCourse(Base):
    """`programme_courses`: a course of a programme's study plan, with the year and semester it
    is taken in where the catalogue gives them."""

    __tablename__ = "programme_courses"
    __table_args__ = (
        PrimaryKeyConstraint("programme_id", "course_id", name="pk_programme_courses"),
        ForeignKeyConstraint(
            ["programme_id"],
            ["programmes.id"],
            name="fk_programme_courses_programme_id_programmes",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["course_id"],
            ["courses.id"],
            name="fk_programme_courses_course_id_courses",
            ondelete="CASCADE",
        ),
        CheckConstraint("year BETWEEN 1 AND 7", name="year_in_range"),
        CheckConstraint("semester BETWEEN 1 AND 3", name="semester_in_range"),
        Index("ix_programme_courses_course_id", "course_id"),
    )

    programme_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    course_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    year: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    semester: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    elective: Mapped[bool | None] = mapped_column(Boolean, default=None)
    """Whether the plan lets the student choose it, or null where the plan does not say."""


class CatalogueImport(Base):
    """`catalogue_imports`: the catalogue last loaded from each source, by its digest, so a
    release that ships the same catalogue does not write it again (`accounts.catalogue.sync`)."""

    __tablename__ = "catalogue_imports"

    source: Mapped[str] = mapped_column(primary_key=True)
    digest: Mapped[str] = mapped_column(nullable=False)


class User(Base):
    """§4.2's `users`: one row per account.

    Created lazily on first authenticated request (§5.3), so an OAuth signup that never
    returns to the app leaves no orphan product state.
    """

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("academic_year BETWEEN 1 AND 6", name="academic_year_in_range"),
        CheckConstraint(
            "major_id IS NULL OR university_id IS NOT NULL", name="major_needs_university"
        ),
        CheckConstraint(
            "(major_id IS NULL OR role IS DISTINCT FROM 'lecturer') "
            "AND (academic_year IS NULL OR role IS NOT DISTINCT FROM 'student')",
            name="studies_fit_role",
        ),
        CheckConstraint(
            # `role IS NOT NULL` first: `IN` on a null role is null, which a check lets through.
            "NOT university_unlisted OR (university_id IS NULL "
            "AND role IS NOT NULL AND role IN ('student', 'lecturer'))",
            name="unlisted_university_alone",
        ),
        # The study-reminder sweep's own reads: the zones asked for, and the times in one (§32.142).
        Index(
            "ix_users_timezone_study_reminder_time",
            "timezone",
            "study_reminder_time",
            postgresql_where=text("study_reminder_time IS NOT NULL"),
        ),
        # Finding an account by its address, whatever its case: staff looking one up (§19.7) and
        # an institution's admin being named (`institutions._account_for`).
        Index("ix_users_email_lower", text("lower(email)")),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    """Eulen's own UUID. See the module docstring — this is the load-bearing half of
    §32.67's identity-portability claim."""

    email: Mapped[str] = mapped_column(nullable=False)
    """The address the identity provider asserted.

    Not unique, deliberately. Uniqueness here would be Eulen asserting something about
    the provider's account model that the provider does not guarantee, and the failure
    mode would be a student unable to sign in at all — a hard failure to enforce a
    property nothing in this backend needs.
    """

    email_asserted_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the provider issued the token `email` was taken from, or null where that was not
    recorded. An address is taken only from a token issued after it (migration 0105)."""

    email_verified_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the provider reported the address verified, or null (§6.2).

    Null is a **hard entitlement block on credit consumption** with its own distinct
    copy, separate from a usage-limit block. It is not a block on signing in: an
    unverified account may sign in and see the product shell.
    """

    institutional_email_detected: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    """§5.1's structural heuristic, purely informational.

    It unlocks nothing, changes no tier, grants no status, and is **never surfaced**.
    The column exists solely because Track A's `user.registered` event carries the field
    (§23.2), and a test asserts it never appears in an API response.
    """

    role: Mapped[Role | None] = mapped_column(native_enum(Role, "user_role"), default=None)
    """§5.5's role, or null until setup has asked."""

    country: Mapped[str | None] = mapped_column(default=None)
    """Where they are, as ISO 3166-1 alpha-2: one of `accounts.countries.COUNTRIES`."""

    academic_year: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    """The year of study a student is in, 1 to 6. Null for anyone else."""

    display_name: Mapped[str | None] = mapped_column(default=None)
    """What they want to be called: by Eulen, and by the people they share a group with."""

    residence: Mapped[str | None] = mapped_column(default=None)

    university_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("universities.id", name="fk_users_university_id_universities"),
        default=None,
    )
    major_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("majors.id", name="fk_users_major_id_majors"),
        default=None,
    )
    university_unlisted: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False, nullable=False
    )
    """A student or lecturer whose university is not in the catalogue said so in setup (§32.24,
    founder decision of 2026-12-22): they owe no university, and so no major, until they pick one.
    Never held beside a university, and only by those two roles."""

    context_changed_at: Mapped[datetime | None] = mapped_column(default=None)
    """When `university_id` or `major_id` last changed to a different entity, or null if it
    never has (§11.7).

    Written by `service.apply_profile_edit` and read by exactly one thing: the memory
    extraction job. That job runs after a turn and reads the profile as it stands when it
    runs, so a student who changes university between sending a message and the job picking
    it up would have a fact from the old context anchored to the new one. A message that
    predates this instant was written under a context the profile no longer names, and its
    facts cannot be anchored truthfully — so the job declines them (`chat/jobs.py::stale_turn`).

    Set on any change of either id, including setting one for the first time and clearing
    one; an edit that resolves to the entity already held is not a change and leaves it
    alone.
    """

    preferred_language: Mapped[Language] = mapped_column(
        native_enum(Language, "user_language"),
        server_default=text(f"'{DEFAULT_LANGUAGE.value}'"),
        nullable=False,
    )
    """§22.1: the language every user-visible string this backend emits is resolved by.

    Not optional, unlike the profile fields: there is no such thing as emitting a string
    in no language, so this carries a default rather than a null.
    """

    reasoning_default: Mapped[str | None] = mapped_column(default=None)
    """§9.5's reasoning level, persisted as a per-user default and carried across sessions, or
    null for a student who has not chosen one.

    **Text, not an enum, because the served model decides the set** (`accounts.reasoning`):
    a model change is a configuration change, and a column constrained to one model's levels
    would make it a migration. Null reads as the configured
    default (`ReasoningLevels.resolve`), and so does a stored level the served model no longer
    accepts — the stored value is kept, so the student's own choice returns if a later model
    accepts it again.

    **The tier gate lives in `entitlements.py`, not here.** A level above a tier's ceiling is
    *visible but locked* and refused server-side if sent (§9.5). A column constraint would
    make the refusal a database error rather than the typed, honest entitlement refusal §26.3
    requires — and would leave a Plus subscriber's stored level unreadable the moment they
    paused.
    """

    council_reasoning_default: Mapped[str | None] = mapped_column(default=None)
    """Council's own reasoning level, independent of `reasoning_default` (§13.4), or null.

    A separate stored *preference*: a student might run everyday Chat at one level and push
    Council higher, so the two columns must vary independently, but what either can hold is
    the same set, resolved the same way.
    """

    timezone: Mapped[str | None] = mapped_column(default=None)
    """The IANA timezone name §14.2's scheduler evaluates a student's tasks in, or null.

    **Never inferred from context** (§14.2) — an inferred timezone silently misfires for
    a travelling student, which is exactly the failure class §14.2's semantics exist to
    close. Null until the student sets one; a task cannot be created without a timezone
    (§14.2 makes it required on the task itself), so a null account-level default only
    ever means "no standing preference set yet", never "assume UTC".
    """

    web_search_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    """§4.10.1's one user-toggleable retrieval capability, as last written (§10.9).

    **Not the answer to whether the web may be searched**: `accounts.web_search.is_on` is, and
    nothing else reads this. It is a person's own choice where `web_search_chosen` says so, and the
    column's default otherwise.

    **The only source in §10.1.1's hierarchy a student switches on or off.** The academic
    stack and Firecrawl are native, non-toggleable infrastructure invoked by the router when
    it determines they are needed; baseline grounded retrieval is universal across every tier
    including Idle and cannot be gated at all (§10.1). Web search is the exception, and it
    is an exception about *consent to reach the open web on the student's behalf* rather
    than about capability.

    **Not a paywall.** Every tier includes web search — Idle capped, Plus higher, Pro highest —
    and the differentiation is the separate quota of §18.2, not this flag.

    **Not null**, although a person may never have chosen: a release from before
    `web_search_chosen` returns it as a boolean and may run beside this one or be rolled back to
    (§32.160).
    """

    web_search_chosen: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    """Whether the person set `web_search_enabled` themselves (§32.160).

    Set by any edit that carries it, one that changes nothing on their screen included. Without it
    a person who turned web search off could not be told from one who never touched it, and the
    default would override a choice. False for an account that turned it off before the column
    existed (migration 0116): nothing recorded that.
    """

    sounds_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("true"), nullable=False
    )
    """Whether the client plays its interface sounds for this account (founder decision D4).

    **A presentation preference the server stores and never acts on.** The backend emits no
    sound and reads this nowhere but the account body; the client applies it. It is kept here
    rather than on the device so the choice follows the student to every browser they sign in
    from.

    **On by default, the founders' decision**, so an existing row reads `true` the moment the
    column exists. Not null: a client either plays its sounds or does not, and there is no third
    state for a null to mean. No tier gate: it
    changes nothing about what a plan includes.
    """

    reduce_motion: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    """Whether the student asked Eulen itself to reduce motion (founder decision D10).

    **A presentation preference the server stores and never acts on**, exactly as
    `sounds_enabled` is: the client switches its animations to their reduced forms when this is
    on *or* the device asks for reduced motion. It can only add reduction, so `false` means
    "follow the device", never "force full motion". Kept on the account so the choice follows
    the student to every browser they sign in from.

    **Off by default, the founders' decision**, so an existing row reads `false` the moment the
    column exists. Not null: the setting is either on or following the device, and there is no
    third state for a null to mean. No tier gate: it changes nothing about what a plan includes.
    """

    study_reminder_time: Mapped[time | None] = mapped_column(default=None)
    """The time of day the student asked to be reminded to study, on the clock of `timezone`; null
    where they asked for none (founder decision, 2026-12-23, §32.142).

    **Null until they choose one**: nobody is reminded who did not ask. A wall-clock time, not an
    instant, so it stays 18:00 when the clocks change and moves with the student when their zone
    does. No tier gate: it is a time of theirs, not a thing a plan includes."""

    auto_resume: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), nullable=False)
    """Whether work the student's spent usage window refused waits and continues by itself when
    the window has something left again (founder decision, 2026-12-13; §7.9, §14.2).

    **On by default, the founder's decision**, so the experience is uninterrupted unless the
    student turns it off. On, a message refused only because a window is spent waits in the
    thread's queue until the instant the window admits it (`chat.conductor`), and a task
    occurrence skipped for the same reason is booked again at that instant
    (`agent.tasks`). Off, both are refused or skipped as before. Nothing starts from a spent
    window either way: waiting is how the limit is kept, not how it is lifted. No tier gate: it
    changes when a plan's own allowance is used, never how much of it there is.
    """

    presence_mode: Mapped[PresenceMode] = mapped_column(
        native_enum(PresenceMode, "presence_mode"),
        server_default=text(f"'{PresenceMode.AUTOMATIC.value}'"),
        nullable=False,
    )
    """How the student's presence is shown to the people they share a study group with (§16.6).

    `automatic` shows what their open sessions say (online, or away when idle); `busy` shows
    busy while they are connected; `invisible` shows them offline to everyone, whatever they are
    doing. **The system of record**: Redis holds a mirror of it for the presence computation,
    and a missing mirror reads as `invisible` until it is rewritten, never as `automatic`
    (`agent.presence`). Not null: a presence is always shown one of these three ways.
    """

    provider_picture_digest: Mapped[str | None] = mapped_column(default=None)
    """The SHA-256 of the identity provider's picture address this account last began ingesting
    (§16.6), or null where the provider never offered one.

    A digest rather than the address: the address is the provider's, may carry a signature, and
    nothing here needs to read it back — only to notice that a later sign-in offers a different
    one (`accounts.dependencies._reconcile`), which is when the picture is fetched again."""

    provider_picture_removed_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the student removed the picture their identity provider supplied, or null.

    Set by removing the picture while the provider's is the one shown. From then on no picture
    is taken from the provider for this account, whatever a later sign-in offers: a student who
    removed it chose initials, and the next sign-in is not a reason to undo that. Uploading a
    picture of their own is unaffected."""

    picture_suspended_at: Mapped[datetime | None] = mapped_column(default=None)
    """When an operator suspended this account's ability to set a picture, or null (§16.6).

    While set, an upload is refused with `picture_suspended` and the identity provider's picture
    is neither fetched nor stored; lifting it changes nothing else, so a student who had no
    picture still has none until they choose one. Who suspended it, when and on what evidence is
    in `picture_moderations`. Cleared when the account is deleted."""

    suspended_at: Mapped[datetime | None] = mapped_column(default=None)
    """When an operator suspended the account, or null (§5.8, `accounts.standing`)."""

    closed_at: Mapped[datetime | None] = mapped_column(default=None)
    """When an operator closed the account, or null (§5.8). Never set together with
    `suspended_at`. Not `deleted_at`, which is the person's own act and cannot be undone."""

    @property
    def is_shut_out(self) -> bool:
        """Whether an operator has stopped this account from being used."""
        return self.suspended_at is not None or self.closed_at is not None

    @property
    def has_left(self) -> bool:
        """Whether the account's own plan must not renew: the person deleted the account, or an
        operator closed it (`billing.departures`)."""
        return self.deleted_at is not None or self.closed_at is not None

    deleted_at: Mapped[datetime | None] = mapped_column(default=None)
    """§4.6's account soft delete.

    Soft, mirroring how message deletion works: the account and its content are hidden
    immediately from the student's own view and from Eulen's future responses, and the
    underlying data stays on the indefinite-retention posture the rest of the product
    already sets. There is no purge job anywhere in this backend: what a deleted account left is
    erased only by an operator, when the person asks (`analytics.account_erasure`), and this row
    is then emptied and kept.
    """


class UserIdentity(Base, UserScopedMixin):
    """§4.2's `user_identities`: an external identity mapped onto a Eulen account.

    One account may hold several — a student who signed up with a password and later
    linked Google has two rows and one `users.id`. This table is also the whole of what
    an identity-provider migration rewrites (§32.4): implement the interface once, and
    backfill here.
    """

    __tablename__ = "user_identities"
    __table_args__ = (
        # §4.2: unique on `(provider, provider_subject)`. This is the constraint that
        # makes lazy creation safe under concurrency — two simultaneous first requests
        # from one account race to insert, and exactly one wins.
        UniqueConstraint("provider", "provider_subject"),
        # Declared as a table-level constraint because `user_id` comes from the mixin,
        # which supplies §4.2's indexed, non-null column but deliberately knows nothing
        # about which table it is mixed into and so cannot name a foreign key.
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_user_identities_user_id_users"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    provider: Mapped[str] = mapped_column(nullable=False)
    """Which identity provider issued the subject.

    Text rather than an enum: the set of providers is deployment configuration, not a
    schema fact, and a provider migration must not need a `ALTER TYPE` before a single
    row can be backfilled.
    """

    provider_subject: Mapped[str] = mapped_column(nullable=False)
    """The provider's own stable identifier for the account — `sub` in an OIDC token."""

    linked_at: Mapped[datetime] = mapped_column(nullable=False)
    """When this identity was attached to the account.

    Distinct from `created_at`, which is the row's own instant: an identity detached and
    re-attached is the same row's second linking, and §4.2 names this column because
    that is a question about the account rather than about the record.
    """


class AccountAction(Base):
    """`account_actions`: an operator suspending, closing or reopening an account (§5.8).

    Only added to, except for what became of its email. In the account's export, and erased with it.
    """

    __tablename__ = "account_actions"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_account_actions_user_id_users"),
        Index("ix_account_actions_user_id_at", "user_id", "at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    action: Mapped[str] = mapped_column(Text(), nullable=False)
    """One of `accounts.standing.Act`. Text, so one a later release adds is readable after a
    rollback."""

    reason_en: Mapped[str | None] = mapped_column(Text(), default=None)
    reason_ar: Mapped[str | None] = mapped_column(Text(), default=None)
    """What the person was told, in each language. Null for a reopening."""

    operator: Mapped[str] = mapped_column(Text(), nullable=False)
    evidence: Mapped[str] = mapped_column(Text(), nullable=False)
    """What the operator relied on, which the person is not shown."""

    at: Mapped[datetime] = mapped_column(nullable=False)
    emailed_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the email about it was accepted for delivery, or null while it has not been."""

    emails_unanswered: Mapped[int] = mapped_column(nullable=False)
    """How many attempts to email it the provider has not answered, any of which may have gone.
    Counted before each attempt, and uncounted once it is answered."""


class Consent(Base, UserScopedMixin):
    """What one account agreed to in one version of the texts (§5.7, `accounts.consent`).

    Added and never updated. Each statement is its own column, so the row says by itself what was
    agreed to, whatever a later version asks. In the account's export.
    """

    __tablename__ = "consents"
    __table_args__ = (
        UniqueConstraint("user_id", "version"),
        CheckConstraint(
            "terms AND privacy_policy AND processing_abroad AND adult", name="all_given"
        ),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_consents_user_id_users"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    version: Mapped[date] = mapped_column(nullable=False)
    """The Terms' and the Privacy Policy's version, which is the date they print."""

    language: Mapped[Language] = mapped_column(
        native_enum(Language, "user_language"), nullable=False
    )
    """The language they were shown in, which the account's own preference may not be."""

    terms: Mapped[bool] = mapped_column(nullable=False)
    privacy_policy: Mapped[bool] = mapped_column(nullable=False)
    processing_abroad: Mapped[bool] = mapped_column(nullable=False)
    """Agreed to their data being processed outside the Kingdom, and to it being passed to those who
    help provide Eulen: one consent in the Privacy Policy, so one column."""

    adult: Mapped[bool] = mapped_column(nullable=False)
    """Said they are 18 or over."""

    accepted_at: Mapped[datetime] = mapped_column(nullable=False)
    """When, by the server's clock."""


class ProfilePicture(Base, UserScopedMixin):
    """One profile picture an account holds, re-encoded into its fixed sizes (§16.6).

    **At most one per source** (`uq_profile_pictures_user_id_source`): a student's upload and
    the picture their identity provider supplied. The upload is shown where there is one, the
    provider's otherwise, initials where there is neither (`accounts.pictures.shown`).

    **A replaced picture is a new row with a new id**, never an update: the id names the bytes,
    so a client may cache what it fetched under an id for as long as it likes, and a viewer
    holding an old id is told it is gone rather than shown the new picture under the old name.
    The objects live under `pic/`, one per size (`accounts.pictures.object_key`), and go when the
    row does — on replacement, on removal and when the account is deleted.
    """

    __tablename__ = "profile_pictures"
    __table_args__ = (
        UniqueConstraint("user_id", "source"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_profile_pictures_user_id_users"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    source: Mapped[PictureSource] = mapped_column(
        native_enum(PictureSource, "picture_source"), nullable=False
    )


class PictureModeration(Base, UserScopedMixin):
    """One operator's act on an account's picture (§16.6): a removal, a suspension, a restoration.

    Written by the administrative surface only (`agent.admin`), with the operator who acted and
    the evidence they relied on, as every operator change is. One record per change, never
    updated; an act that changes nothing (a removal with no picture, a second suspension) records
    nothing. In the account's export, and deleted with the account.
    """

    __tablename__ = "picture_moderations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_picture_moderations_user_id_users"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    action: Mapped[PictureModerationAction | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(PictureModerationAction, "picture_moderation_action"), nullable=False
    )

    operator: Mapped[str] = mapped_column(Text(), nullable=False)
    """Who acted, as the operator's tooling names them."""

    evidence: Mapped[str] = mapped_column(Text(), nullable=False)
    """What the operator relied on: the report, ticket or decision the act answers."""


class KitKey(Base, UserScopedMixin):
    """One key of the Eulen Kit (§5.9, `accounts.kit_keys`).

    Never deleted while its account stands: a revoked key keeps its name on the usage it caused."""

    __tablename__ = "kit_keys"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_kit_keys_user_id_users"),
        UniqueConstraint("secret_hash", name="uq_kit_keys_secret_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    name: Mapped[str] = mapped_column(nullable=False)
    """What its owner calls it."""

    secret_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    last_four: Mapped[str] = mapped_column(nullable=False)

    knows_me: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False, nullable=False
    )
    """Whether its answers may draw on the owner's Library, memory and profile."""

    expires_at: Mapped[datetime | None] = mapped_column(default=None)
    last_used_at: Mapped[datetime | None] = mapped_column(default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)
