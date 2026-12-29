"""The room a Council session asks of the 31-day ceiling before it starts (§13.5, §32.108)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from config import Environment, load_settings
from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import Purpose
from eulen.accounts.models import Language
from eulen.accounts.pricing import holds
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice, default_catalog
from eulen.agent.council import review_message, reviews_bound
from eulen.inference.client import InferenceRequest
from eulen.inference.metered import request_bound
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import effort_for
from eulen.inference.wire import Message as WireMessage
from eulen.services import skills as skill_library
from eulen.services.skills import Skill
from tests.eulen.inference.conftest import build_client

SERVED = ModelKey(provider="deepseek", model="deepseek-flash", service_tier="standard")
AT = datetime(2026, 11, 9, tzinfo=UTC)
QUESTION = "Is P equal to NP?"


class Metering:
    """What the room reads from metering, answered by the served model's real record."""

    def __init__(self, **overrides: Any) -> None:
        self.settings = load_settings(Environment.TEST).model_copy(update=overrides)

    def model_price(self, _at: datetime) -> ModelPrice:
        return default_catalog().model_price(SERVED, AT)

    def predicted_output(self, purpose: str, level: str, *, cap: int, at: datetime) -> int:
        return holds.predicted_output(self.model_price(at), purpose, level, cap=cap)


def reviews(
    question: str = QUESTION, *, skills: tuple[Skill, ...] = (), **overrides: Any
) -> Decimal:
    return reviews_bound(
        cast("CreditService", Metering(**overrides)),
        build_client(),
        language=Language.EN,
        question=question,
        dial="high",
        at=AT,
        skills=skills,
    )


APA = (skill_library.get("apa"),)
"""A citation style the student chose — which fills the only category, so nothing is selected."""


def test_a_session_needs_room_for_all_its_reviews_at_once() -> None:
    """They go out together and each may write to its cap, so a student whose 31-day ceiling had
    less room than that would pay for takes nobody could then review (§32.108)."""
    metering, client = cast("CreditService", Metering()), build_client()
    effort = effort_for(Purpose.COUNCIL_REVIEW, "high", client.levels)
    written = metering.predicted_output(
        Purpose.COUNCIL_TAKE.value, effort, cap=client.max_output_tokens(effort), at=AT
    )
    review = InferenceRequest(
        messages=(
            region_a(Language.EN),
            WireMessage.user(QUESTION),
            WireMessage.user(review_message("mass " * 3 * written)),
        ),
        purpose=Purpose.COUNCIL_REVIEW,
        effort=effort,
    )

    panelists = metering.settings.council_panelist_count
    assert reviews() >= panelists * request_bound(metering, client, review, AT)


def test_the_room_for_reviews_counts_the_instruction_they_carry() -> None:
    shorter = (skill_library.get("harvard"),)
    assert reviews(skills=APA) > reviews(skills=shorter)


def test_a_free_category_asks_room_for_the_longest_instruction_it_could_pick() -> None:
    """With the category free, the session may yet select a skill (§15.5): the room covers the
    costliest instruction it could pick, never less than a chosen skill's."""
    assert reviews() >= reviews(skills=APA)


def test_a_long_question_asks_room_for_what_every_review_rereads() -> None:
    assert reviews("evidence " * 20_000) > reviews()


def test_a_larger_panel_asks_more_room() -> None:
    assert reviews(council_panelist_count=5) > reviews()
