"""What a request for agentic work is refused for before anything is read: §29.2's non-optional
verification, "Deep Research without `confirmed: true` is refused server-side" (§12.2), and a
request that asks nothing.

No database needed: `start` checks `confirmed` before touching the session at all,
which is what makes the precondition a *server-enforced* one rather than a courtesy —
refusing here costs nothing, not even a query.
"""

from __future__ import annotations

import uuid

import pytest
from pydantic import BaseModel, ValidationError

from eulen.accounts import errors
from eulen.agent import deep_research
from eulen.agent.schemas import CouncilRequest, DeepResearchRequest, TaskUpdate


async def test_an_unconfirmed_request_is_refused_before_any_session_access() -> None:
    with pytest.raises(errors.ApiError) as excinfo:
        await deep_research.start(
            None,  # type: ignore[arg-type]
            user=None,  # type: ignore[arg-type]
            subscription=None,  # type: ignore[arg-type]
            thread_id=uuid.uuid4(),
            query="What does the literature say about spaced repetition?",
            confirmed=False,
            credit_service=None,  # type: ignore[arg-type]
            client=None,  # type: ignore[arg-type]
            settings=None,  # type: ignore[arg-type]
        )
    assert excinfo.value.code is errors.ErrorCode.CONFIRMATION_REQUIRED


async def test_the_confirmation_error_names_the_right_typed_code() -> None:
    error = errors.confirmation_required()
    assert error.code is errors.ErrorCode.CONFIRMATION_REQUIRED
    assert error.status_code == 400


@pytest.mark.parametrize(
    ("body", "field", "rest"),
    [
        (DeepResearchRequest, "query", {}),
        (CouncilRequest, "question", {}),
        (TaskUpdate, "instruction", {"schedule_kind": "deadline", "timezone": "UTC"}),
    ],
)
def test_a_request_with_nothing_in_it_to_see_is_refused(
    body: type[BaseModel], field: str, rest: dict[str, str]
) -> None:
    """It would hold credits and spend an occurrence, or the week's one run, on no question."""
    assert getattr(body.model_validate({field: " ما الفرق؟ ", **rest}), field) == "ما الفرق؟"
    for nothing in ("", " \n", "\u200f"):
        with pytest.raises(ValidationError):
            body.model_validate({field: nothing, **rest})
