"""§29.2's non-optional verification: "Deep Research without `confirmed: true` is
refused server-side" (§12.2).

No database needed: `start` checks `confirmed` before touching the session at all,
which is what makes the precondition a *server-enforced* one rather than a courtesy —
refusing here costs nothing, not even a query.
"""

from __future__ import annotations

import uuid

import pytest

from eulen.accounts import errors
from eulen.agent import deep_research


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
