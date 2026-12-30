"""Chinese characters a week's facts do not hold, in the paragraph that phrases them (§32.154).

No database: `_phrase` is given a stand-in for the platform's metered path. What is held is that
the paragraph is repaired before it is stored, by calls made as the phrasing call is (platform
work, waiting for admission under the page's deadline), that a course named in Chinese passes,
and that a repair the page has no time left for keeps the paragraph it already paid for.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from typing import Any, cast

from eulen.accounts.ledger import Purpose
from eulen.accounts.models import Language
from eulen.chat import script_guard
from eulen.inference.client import Completion, InferenceRequest, Usage
from eulen.inference.metered import AdmissionDeadlineError
from eulen.inference.wire import Message
from eulen.retention import recap as recaps
from eulen.retention.jobs import RetentionJobs, _phrase
from tests.eulen.inference.conftest import LEVELS

DEADLINE = 1_000.0


def _facts(*courses: str) -> recaps.Facts:
    return recaps.Facts(
        week_start=date(2026, 12, 21),
        week_end=date(2026, 12, 27),
        days_studied=4,
        turns=17,
        streak_days=9,
        topics=("Thermodynamics week 3",),
        task_results=(),
        milestones=(),
        courses=courses,
    )


class _Platform:
    """The platform's metered path: answers from `answers` in order, keeping each request and the
    deadline it was to be admitted by. An exception among the answers is raised instead."""

    def __init__(self, *answers: str | Exception) -> None:
        self.answers = list(answers)
        self.sent: list[tuple[InferenceRequest, float | None]] = []
        self.client = SimpleNamespace(levels=LEVELS)

    @asynccontextmanager
    async def platform(self, *, on_behalf_of: uuid.UUID) -> AsyncIterator[_Platform]:
        yield self

    async def complete(
        self, request: InferenceRequest, *, admit_by: float | None = None
    ) -> Completion:
        self.sent.append((request, admit_by))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Completion(
            message=Message.assistant(answer),
            usage=Usage(input_tokens=1, cached_input_tokens=0, output_tokens=1),
            finish_reason="stop",
            provider_request_id=None,
        )


async def _phrased(platform: _Platform, facts: recaps.Facts) -> str | None:
    jobs = cast(RetentionJobs, SimpleNamespace(metered=cast(Any, platform)))
    return await _phrase(jobs, uuid.uuid4(), facts, Language.EN, deadline=DEADLINE)


async def test_chinese_the_facts_do_not_hold_is_written_again_before_the_recap_is_kept() -> None:
    platform = _Platform(
        "You studied on four days 所以 kept a nine-day streak.", "and kept a nine-day streak."
    )

    assert await _phrased(platform, _facts()) == (
        "You studied on four days and kept a nine-day streak."
    )
    [(_, _), (again, admit_by)] = platform.sent
    # Platform work like the phrasing, under its purpose, and no freer to wait than it was.
    assert again.purpose is Purpose.AGENT_TASK
    assert again.messages[0].content == script_guard.REWRITE_INSTRUCTION
    assert admit_by == DEADLINE


async def test_a_course_named_in_chinese_is_one_of_the_facts() -> None:
    platform = _Platform("You studied 高等数学 on four days.")

    assert await _phrased(platform, _facts("高等数学")) == "You studied 高等数学 on four days."
    assert len(platform.sent) == 1


async def test_a_repair_the_page_has_no_time_for_keeps_the_paragraph_it_paid_for() -> None:
    written = "You studied on four days 所以 kept a nine-day streak."
    platform = _Platform(written, AdmissionDeadlineError())

    assert await _phrased(platform, _facts()) == written
