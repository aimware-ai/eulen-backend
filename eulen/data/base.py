"""The declarative base and the two schema conventions of §4.2.

§4.2 states both conventions in one sentence: *every table carries
`created_at timestamptz not null default now()`; every user-scoped table carries an
indexed `user_id uuid not null`.* Neither is self-enforcing, and both fail silently when
broken — a table without `created_at` is only noticed when someone needs to know when a
row appeared, and an unindexed `user_id` is only noticed under load, on the query that
every user-scoped read performs.

So each is implemented as something a table inherits rather than something an author
remembers, and `tests/eulen/data/test_conventions.py` asserts the result against
`Base.metadata` — the mapped schema itself, not the declarations that produced it. A
table that opts out of `TimestampedBase` is caught there.

Three further choices here exist for portability (§32.67), and each is load-bearing:

1. **A naming convention on the `MetaData`**, so every index, unique constraint, check,
   foreign key and primary key gets a deterministic name. Without it, Alembic emits
   whatever name the backend invented, `alembic downgrade` cannot find the constraint it
   created, and the same migration produces differently-named objects on two Postgres
   instances — which is exactly the drift that makes a schema unmovable.
2. **Primary keys are generated in Python, not by the database.** `gen_random_uuid()`
   would be one more thing that must exist on the target, and §32.67 rules out a
   database function standing in for application logic. Generating the id application-
   side also means the value is known before the `INSERT`, which is what lets a row and
   the object-storage key or outbox event that references it be written in one
   transaction.
3. **`str` maps to `TEXT`, never `VARCHAR(n)`.** Postgres stores them identically, and a
   length ceiling picked at design time is a migration later. §4.2 names no lengths.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, Literal, overload

from sqlalchemy import DateTime, Dialect, Enum, MetaData, Text, TypeDecorator, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING_CONVENTION: Final[dict[str, str]] = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
"""Deterministic names for every constraint and index the schema creates.

`column_0_N_name` rather than `column_0_name` so a multi-column index is named after all
of its columns; two indexes on overlapping column sets would otherwise collide.
"""

TYPE_ANNOTATION_MAP: Final[dict[Any, Any]] = {
    datetime: DateTime(timezone=True),
    uuid.UUID: UUID(as_uuid=True),
    str: Text(),
}
"""How Python annotations become column types.

`datetime` is always `timestamptz`. A naive timestamp column is the bug that §14.2's
timezone rules exist to prevent, arriving one layer lower: a schedule stored without an
offset is a schedule that misfires for a travelling student, and no amount of care in
the scheduler recovers a value the database already lost.
"""


class Base(DeclarativeBase):
    """The declarative base every Eulen table inherits.

    Carries `created_at` directly, so §4.2's first convention costs a table author
    nothing and cannot be forgotten. `server_default=func.now()` puts the default in the
    DDL rather than in Python, which means a row inserted by a migration, by `psql`, or
    by a future service gets the same treatment as one inserted through the ORM.
    """

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = TYPE_ANNOTATION_MAP

    created_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        nullable=False,
    )


class UserScopedMixin:
    """§4.2's second convention: an indexed, non-null `user_id` on a user-scoped table.

    Mixed in rather than inherited from a second base, because "user-scoped" is a
    property of some tables and not of all of them. A table that holds one user's data
    takes this; a platform table does not, and its absence is then a visible decision
    rather than an omission.

    The index is not an optimisation to add later. Authorization is enforced in
    application code rather than by RLS (§32.21), which means **every** read of a
    user-scoped table filters on this column — it is the most-used predicate in the
    schema, on every table that has it.
    """

    user_id: Mapped[uuid.UUID] = mapped_column(index=True, nullable=False)


def native_enum(python_type: type[StrEnum], name: str) -> Enum:
    """A native Postgres enum storing the members' *values*, not their names.

    `values_callable` is the whole reason this helper exists: without it SQLAlchemy
    stores `STUDENT` where §4.2 says `student`, and the difference is invisible until
    something reads the column with anything other than this ORM.
    """
    return Enum(
        python_type,
        name=name,
        native_enum=True,
        values_callable=lambda enum_type: [member.value for member in enum_type],
    )


@dataclass(frozen=True, slots=True)
class UnknownEnumValue:
    """A value read from a native enum column that this release's Python enum does not have.

    What `ReadTolerantEnum` returns in place of raising. Its own type rather than a string, so
    no caller can mistake it for a member: `kind is SomeKind.X` is false for it, and a reader
    that needs to say what it is must ask for `value`, the label exactly as Postgres stored it.
    """

    value: str


class ReadTolerantEnum[E: StrEnum](TypeDecorator[E | UnknownEnumValue]):
    """`native_enum`, except that reading a value this release does not know is not an error.

    **Why it exists: a rollback past a new enum value.** Postgres cannot drop a value from an enum
    type (migration 0047's and 0079's notes), so once a later release has added one and written a
    row with it, rolling the code back leaves that row in place. `native_enum`'s `Enum` raises
    `LookupError` on reading it, and every query that returns the row fails — for an append-only
    history, that is the whole history, for as long as the rollback lasts. This type reads the row
    and gives the value back as an `UnknownEnumValue`, so the reader can show it for what it is.

    **Writes are unchanged and stay strict.** A bound value must be a member of `enum_type` (or a
    string naming one); an `UnknownEnumValue` or any other value is refused before it reaches the
    database, so this release can never write a value it does not know.

    **It protects from the release that ships it onward.** A release built before a column used
    this type still raises on a later value; nothing here can reach back into it.

    **Only for a column nothing branches on** (the founders' decision of 2026-12-14): a history,
    audit or display column. An `UnknownEnumValue` makes every `is` / `in` test on the value
    quietly false, and mypy cannot force those tests to face it, so a column a business rule
    reads stays `native_enum` and fails closed instead. Every native enum column is one or the
    other, and `tests/eulen/data/test_enum_tolerance.py` holds the strict list with its reasons.

    The schema is identical to `native_enum`'s: same Postgres type, same labels, so a column can
    move between the two without a migration.
    """

    impl = Enum
    cache_ok = True

    def __init__(self, enum_type: type[E], name: str) -> None:
        super().__init__(
            enum_type,
            name=name,
            native_enum=True,
            values_callable=lambda members: [member.value for member in members],
        )
        self.enum_type = enum_type
        self.name = name

    @property
    def python_type(self) -> type[E]:
        """The enum this release knows. A read can also return an `UnknownEnumValue`; this is the
        type a write must be."""
        return self.enum_type

    def process_bind_param(self, value: object, dialect: Dialect) -> E | None:
        if value is None:
            return None
        if isinstance(value, UnknownEnumValue):
            raise ValueError(
                f"{value.value!r} is not a {self.enum_type.__name__} this release knows, so it "
                "cannot be written."
            )
        if not isinstance(value, str):
            raise ValueError(f"{value!r} is not a {self.enum_type.__name__}.")
        # A member, or a string naming one; any other string raises `ValueError` here.
        return self.enum_type(value)

    def process_result_value(self, value: object, dialect: Dialect) -> E | UnknownEnumValue | None:
        if value is None:
            return None
        label = str(value)
        try:
            return self.enum_type(label)
        except ValueError:
            return UnknownEnumValue(label)

    def result_processor(
        self, dialect: Dialect, coltype: object
    ) -> Callable[[Any], E | UnknownEnumValue | None]:
        # Deliberately not the impl's processor followed by ours, which is what `TypeDecorator`
        # does by default: `Enum`'s result processor *is* the lookup that raises on a value it
        # does not know. Postgres drivers hand an enum column back as its label, a `str`, and
        # `process_result_value` maps that itself.
        process_value = self.process_result_value

        def process(value: Any) -> E | UnknownEnumValue | None:
            return process_value(value, dialect)

        return process


def read_tolerant_enum[E: StrEnum](python_type: type[E], name: str) -> ReadTolerantEnum[E]:
    """`native_enum` for a column whose rows must stay readable after a rollback past a new
    value (`ReadTolerantEnum`)."""
    return ReadTolerantEnum(python_type, name)


UNKNOWN: Final = "unknown"
"""What a response shows in place of a value this release does not know (`shown`)."""


@overload
def shown[E: StrEnum](value: E | UnknownEnumValue) -> E | Literal["unknown"]: ...
@overload
def shown[E: StrEnum](value: E | UnknownEnumValue | None) -> E | Literal["unknown"] | None: ...
def shown[E: StrEnum](value: E | UnknownEnumValue | None) -> E | Literal["unknown"] | None:
    """A read-tolerant column's value as a response carries it: the member, or `unknown` for a
    value this release does not know, whose stored label `unknown_label` gives beside it.

    Only for showing a value. A response field typed `SomeEnum | Literal["unknown"]` keeps its
    schema a closed set a client can switch on, where the raw label would be any string.
    """
    return UNKNOWN if isinstance(value, UnknownEnumValue) else value


def unknown_label(value: StrEnum | UnknownEnumValue | None) -> str | None:
    """The stored label of a value this release does not know; `None` for a member or no value."""
    return value.value if isinstance(value, UnknownEnumValue) else None
