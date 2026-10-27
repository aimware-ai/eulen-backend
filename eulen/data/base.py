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
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import DateTime, Enum, MetaData, Text, func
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
