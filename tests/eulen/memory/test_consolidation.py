"""The store's occasional review, without a database (`memory.consolidation`, §11.3).

What a review is asked, what answer it may give, and when one is due. Carrying an answer out
against the rows is `test_consolidation_store.py`'s.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import ValidationError

from eulen.memory import consolidation
from eulen.memory.consolidation import RetireReason, ReviewJudgement
from eulen.memory.models import MemoryCategory, MemoryStatus, UserMemory

NOW = datetime(2026, 12, 12, 9, tzinfo=UTC)


def _fact(
    content: str = "studies statics",
    *,
    said_days_ago: int = 1,
    reviewed_days_ago: int | None = None,
    own: bool = False,
) -> UserMemory:
    """A fact as the review reads it: Eulen's, learned from a turn, unless `own`."""
    return UserMemory(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        content=content,
        category=MemoryCategory.PROFILE_FACT,
        status=MemoryStatus.ACTIVE,
        source_turn_id=None if own else uuid.uuid4(),
        edited_by_student_at=None,
        updated_at=NOW - timedelta(days=said_days_ago),
        reviewed_at=None if reviewed_days_ago is None else NOW - timedelta(days=reviewed_days_ago),
    )


# ---------------------------------------------------------------------- when due ---


def test_an_empty_store_is_never_due() -> None:
    assert not consolidation.due([], NOW)


def test_enough_unread_facts_make_a_review_due() -> None:
    facts = [_fact(f"fact {n}") for n in range(consolidation.REVIEW_BATCH)]

    assert consolidation.due(facts, NOW)
    assert not consolidation.due(facts[:-1], NOW)


def test_a_fact_left_unread_long_enough_makes_a_review_due() -> None:
    days = consolidation.REVIEW_INTERVAL.days

    assert consolidation.due([_fact(said_days_ago=days)], NOW)
    assert not consolidation.due([_fact(said_days_ago=days - 1)], NOW)


def test_a_store_read_long_ago_is_due_again_so_what_has_lapsed_is_found() -> None:
    days = consolidation.REVIEW_INTERVAL.days
    read = [_fact(f"fact {n}", said_days_ago=90, reviewed_days_ago=days) for n in range(3)]

    assert consolidation.due(read, NOW)
    recent = [_fact(f"fact {n}", said_days_ago=90, reviewed_days_ago=days - 1) for n in range(3)]
    assert not consolidation.due(recent, NOW)


def test_a_store_of_the_students_own_facts_is_never_due() -> None:
    """Nothing in it could be retired, so a review would cost a call and change nothing."""
    facts = [_fact(f"fact {n}", said_days_ago=400, own=True) for n in range(20)]

    assert not consolidation.due(facts, NOW)


def test_a_corrected_fact_is_the_students_own() -> None:
    corrected = _fact(said_days_ago=400)
    corrected.edited_by_student_at = NOW - timedelta(days=300)

    assert not consolidation.due([corrected], NOW)


# --------------------------------------------------------------- what it is shown ---


def test_the_review_reads_each_fact_with_its_id_its_day_and_whose_it_is() -> None:
    theirs = _fact("prefers worked examples", said_days_ago=3, own=True)
    ours = _fact("has a statics exam on 2026-12-01", said_days_ago=20)

    shown = consolidation.render_review([ours, theirs], date(2026, 12, 12))

    assert shown.startswith("Today is 2026-12-12 for the student.")
    assert f"- ({ours.id}) [said 2026-11-22; eulen] has a statics exam on 2026-12-01" in shown
    assert f"- ({theirs.id}) [said 2026-12-09; student] prefers worked examples" in shown


def test_the_instruction_follows_the_facts_and_names_every_field_it_asks_for() -> None:
    message = consolidation.review_message([_fact()], date(2026, 12, 12))

    assert message.endswith(consolidation.REVIEW_INSTRUCTION)
    for field in (*ReviewJudgement.model_fields, *consolidation.Retirement.model_fields):
        assert field in consolidation.REVIEW_INSTRUCTION
    for reason in RetireReason:
        assert reason.value in consolidation.REVIEW_INSTRUCTION
    assert consolidation.OWN in consolidation.REVIEW_INSTRUCTION
    assert consolidation.EULENS in consolidation.REVIEW_INSTRUCTION


@pytest.mark.parametrize(
    ("zone", "expected"),
    [
        ("Asia/Amman", date(2026, 12, 13)),
        (None, date(2026, 12, 12)),
        ("Not/A_Zone", date(2026, 12, 12)),
    ],
)
def test_the_date_is_the_students_where_their_account_names_a_zone(
    zone: str | None, expected: date
) -> None:
    late = datetime(2026, 12, 12, 22, 30, tzinfo=UTC)

    assert consolidation.local_today(late, zone) == expected


# ------------------------------------------------------------ what it may answer ---


def test_most_reviews_retire_nothing() -> None:
    assert ReviewJudgement.model_validate_json("{}").retire == []
    assert ReviewJudgement.model_validate_json('{"retire": []}').retire == []


def test_a_review_names_what_it_retires_and_what_stays() -> None:
    kept, dropped, lapsed = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    judgement = ReviewJudgement.model_validate(
        {
            "retire": [
                {"target_id": str(dropped), "reason": "duplicate", "kept_id": str(kept)},
                {"target_id": str(lapsed), "reason": "lapsed"},
            ]
        }
    )

    assert [(entry.target_id, entry.reason, entry.kept_id) for entry in judgement.retire] == [
        (dropped, RetireReason.DUPLICATE, kept),
        (lapsed, RetireReason.LAPSED, None),
    ]


def _entry(
    target: uuid.UUID, reason: str = "lapsed", kept: uuid.UUID | None = None
) -> dict[str, str]:
    entry: dict[str, str] = {"target_id": str(target), "reason": reason}
    if kept is not None:
        entry["kept_id"] = str(kept)
    return entry


A, B, C = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


@pytest.mark.parametrize(
    "retire",
    [
        pytest.param([_entry(A, "duplicate")], id="a duplicate that names nothing to keep"),
        pytest.param([_entry(A, "outdated")], id="an outdated fact that names nothing newer"),
        pytest.param([_entry(A, "duplicate", A)], id="a fact kept in its own place"),
        pytest.param([_entry(A), _entry(A)], id="one fact retired twice"),
        pytest.param(
            [_entry(A, "duplicate", B), _entry(B, "duplicate", C)],
            id="a kept fact that another entry retires",
        ),
        pytest.param(
            [_entry(uuid.uuid4()) for _ in range(consolidation.MAX_RETIREMENTS + 1)],
            id="more than the bound",
        ),
        pytest.param([{"target_id": str(A), "reason": "boring"}], id="a reason it was not given"),
    ],
)
def test_an_answer_that_cannot_be_carried_out_whole_is_refused(
    retire: list[dict[str, str]],
) -> None:
    """Refused, it goes back through §9.6's retry rather than being half-applied."""
    with pytest.raises(ValidationError):
        ReviewJudgement.model_validate({"retire": retire})
