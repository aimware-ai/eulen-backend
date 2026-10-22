"""§4.2's two schema conventions, asserted against the mapped schema itself.

`Base` and `UserScopedMixin` make both conventions inheritable, but inheritable is not
the same as inherited: a table that declares its own `created_at`, or that holds a
`user_id` column without taking the mixin, compiles perfectly and breaks the convention
silently. So these assertions read `Base.metadata` — what the schema actually is — rather
than the declarations that were supposed to produce it.

Both properties fail invisibly in production, which is why they are checked at all. A
table without `created_at` is discovered by whoever first needs to know when a row
appeared, long after the rows they care about were written. An unindexed `user_id` is
discovered under load, on the query every user-scoped read performs.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest
from sqlalchemy import DateTime, MetaData, Table, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from eulen.data.base import NAMING_CONVENTION, TYPE_ANNOTATION_MAP, Base, UserScopedMixin

CREATED_AT = "created_at"
USER_ID = "user_id"


def _tables() -> list[Table]:
    return sorted(Base.metadata.tables.values(), key=lambda table: table.name)


def test_the_schema_is_not_empty() -> None:
    """A guard on every other assertion in this module.

    Each test below iterates the mapped tables, and every one of them passes vacuously
    against a metadata object holding none. The day a refactor stops importing the model
    modules, this is the test that says so instead of a suite that goes green.
    """
    assert _tables()


@pytest.mark.parametrize("table", _tables(), ids=lambda table: str(table.name))
def test_every_table_carries_created_at(table: Table) -> None:
    """§4.2: `created_at timestamptz not null default now()` on every table."""
    assert CREATED_AT in table.columns, f"{table.name} has no {CREATED_AT}"

    column = table.columns[CREATED_AT]
    assert isinstance(column.type, DateTime)
    assert column.type.timezone, f"{table.name}.{CREATED_AT} is not timezone-aware"
    assert not column.nullable
    assert column.server_default is not None, (
        f"{table.name}.{CREATED_AT} has no server-side default, so a row inserted by a "
        "migration or by psql would not get one"
    )


@pytest.mark.parametrize("table", _tables(), ids=lambda table: str(table.name))
def test_every_user_id_column_is_indexed_and_not_null(table: Table) -> None:
    """§4.2: an indexed, non-null `user_id` wherever a table is user-scoped.

    Keyed on the exact column name, which is what makes `due_work.owner_user_id` a
    visible decision rather than a violation: a table that cannot honour the convention
    -- because §24.4's system-owned rows have no owner -- must not use the name that
    claims it does.
    """
    if USER_ID not in table.columns:
        return

    column = table.columns[USER_ID]
    assert not column.nullable, f"{table.name}.{USER_ID} is nullable"
    indexed = column.index or any(
        next(iter(index.columns)).name == USER_ID for index in table.indexes
    )
    assert indexed, f"{table.name}.{USER_ID} is not indexed"


@pytest.mark.parametrize("table", _tables(), ids=lambda table: str(table.name))
def test_every_user_id_column_is_a_key_to_the_account(table: Table) -> None:
    """§4.2: `user_id` means "this row is that student's data", so it is a key to `users`.

    A table whose rows cannot carry the key — the scheduler's queue, the audited export, the
    memory event outbox, whose key would deadlock against `lock_account` — names the account
    otherwise (`owner_user_id`, `subject_user_id`), so the convention's name never claims a key
    that is not there (founder decision 2026-10-22).
    """
    if USER_ID not in table.columns:
        return

    targets = {key.target_fullname for key in table.columns[USER_ID].foreign_keys}
    assert "users.id" in targets, f"{table.name}.{USER_ID} has no foreign key to users.id"


def test_the_user_scoped_mixin_produces_a_conforming_column() -> None:
    """The mixin is checked by mapping a table with it, not by reading its declaration.

    Necessary because the parametrised test above is satisfied vacuously while no
    user-scoped table exists — which is exactly the state this phase is in, and would
    stay the state until Phase 3 if nothing exercised the mixin itself.

    The probe maps onto its own `MetaData` rather than `Base`'s, so a test fixture never
    becomes a table Alembic proposes creating.
    """

    class ProbeBase(DeclarativeBase):
        metadata = MetaData(naming_convention=NAMING_CONVENTION)
        type_annotation_map = TYPE_ANNOTATION_MAP

    class Probe(ProbeBase, UserScopedMixin):
        __tablename__ = "user_scoped_probe"

        id: Mapped[uuid.UUID] = mapped_column(primary_key=True)

    table = Probe.__table__
    assert isinstance(table, Table)

    column = table.columns[USER_ID]
    assert isinstance(column.type, UUID)
    assert not column.nullable
    assert column.index
    assert {index.name for index in table.indexes} == {"ix_user_scoped_probe_user_id"}


def test_every_constraint_kind_has_a_naming_convention() -> None:
    """Deterministic names for every constraint class SQLAlchemy can emit.

    A missing entry is not cosmetic. Alembic writes the name it was given at creation
    into the downgrade, so an unnamed constraint is one `alembic downgrade` cannot find,
    and two Postgres instances given the same migration end up with differently-named
    objects — the drift that makes a schema unmovable (§32.67).
    """
    assert set(NAMING_CONVENTION) == {"ix", "uq", "ck", "fk", "pk"}
    assert Base.metadata.naming_convention == NAMING_CONVENTION


@pytest.mark.parametrize("table", _tables(), ids=lambda table: str(table.name))
def test_every_index_and_constraint_is_named(table: Table) -> None:
    for index in table.indexes:
        assert index.name, f"{table.name} has an unnamed index"
    for constraint in table.constraints:
        assert constraint.name, f"{table.name} has an unnamed constraint"


def test_timestamps_are_always_timezone_aware() -> None:
    """A naive timestamp column loses the offset before the scheduler can protect it.

    §14.2 requires an explicit timezone on every schedule and rejects DST gaps; none of
    that survives a column that discarded the offset on write.
    """
    mapped = TYPE_ANNOTATION_MAP[datetime]
    assert isinstance(mapped, DateTime)
    assert mapped.timezone


def test_strings_map_to_text_rather_than_a_guessed_length() -> None:
    """§4.2 names no column lengths, and a ceiling invented here is a migration later."""
    assert isinstance(TYPE_ANNOTATION_MAP[str], Text)


def test_uuids_map_to_the_native_postgres_type() -> None:
    """Not a 36-character string: the native type is half the bytes, and comparisons
    against it are integer comparisons rather than collation-dependent ones."""
    assert isinstance(TYPE_ANNOTATION_MAP[uuid.UUID], UUID)
