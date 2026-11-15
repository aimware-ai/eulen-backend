"""What a Council session holds before its first call (§13.5, §32.108)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from config import Environment, load_settings
from eulen.accounts.credits import CreditService
from eulen.accounts.models import Language
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice, default_catalog
from eulen.accounts.pricing.holds import HoldPolicy
from eulen.accounts.pricing.units import hold_credits
from eulen.agent.council import opening_hold
from eulen.services import skills as skill_library
from eulen.services.skills import Skill
from tests.eulen.inference.conftest import build_client

SERVED = ModelKey(provider="deepseek", model="deepseek-flash", service_tier="standard")
AT = datetime(2026, 11, 9, tzinfo=UTC)
QUESTION = "Is P equal to NP?"


class Metering:
    """What the hold reads from metering, answered by the served model's real record."""

    def __init__(self, **overrides: Any) -> None:
        self.settings = load_settings(Environment.TEST).model_copy(update=overrides)
        self.holds = HoldPolicy(self.settings)

    def model_price(self, _at: datetime) -> ModelPrice:
        return default_catalog().model_price(SERVED, AT)

    def predicted_session(self, action: str, level: str, _at: datetime) -> Decimal | None:
        return self.holds.predicted_session(self.model_price(AT), action, level)

    def predicted_input(self, purpose: str, level: str, _at: datetime) -> int | None:
        return self.holds.predicted_input(self.model_price(AT), purpose, level)

    def predicted_output(self, purpose: str, level: str, *, cap: int, at: datetime) -> int:
        return self.holds.predicted_output(self.model_price(at), purpose, level, cap=cap)


def held(
    question: str = QUESTION,
    *,
    dial: str = "high",
    skills: tuple[Skill, ...] = (),
    **overrides: Any,
) -> Decimal:
    return opening_hold(
        cast("CreditService", Metering(**overrides)),
        build_client(),
        language=Language.EN,
        question=question,
        dial=dial,
        at=AT,
        skills=skills,
    )


APA = (skill_library.get("apa"),)
"""A citation style the student chose — which fills the only category, so nothing is selected."""


def test_an_ordinary_question_holds_the_costliest_measured_session_and_its_skill() -> None:
    """The measured sessions followed no skill; a session that follows one rereads its instruction
    in every call (§15.7), so the hold adds that, and nothing else when nothing is left to
    select."""
    metering = Metering()
    session = metering.predicted_session("council:4", "high", AT)
    assert session is not None

    chosen = held(skills=APA)

    assert chosen >= hold_credits(session)
    # At most 550 tokens of instruction, reread by nine calls at $0.30 per million.
    assert chosen - hold_credits(session) <= Decimal(2)


def test_a_free_category_holds_the_selection_call_and_the_longest_instruction() -> None:
    """With the category free, the session may yet select a skill (§15.5): the hold covers that
    call and the costliest instruction it could pick, never less than a chosen skill's hold."""
    assert held() > held(skills=APA)


def test_an_ordinary_session_fits_the_window_of_the_plan_that_has_council() -> None:
    assert held() <= Decimal(str(load_settings(Environment.TEST).credits_max_5h))


def test_a_long_question_adds_what_every_call_rereads() -> None:
    extra = held("evidence " * 20_000) - held()

    # 20,000 words, at least a token each, read by nine calls at $0.30 per million uncached.
    assert extra >= Decimal(50)


def test_a_panel_no_session_was_measured_with_is_built_call_by_call() -> None:
    assert held(council_panelist_count=5) > Decimal(0)
    assert Metering(council_panelist_count=5).predicted_session("council:5", "high", AT) is None


def test_a_panel_of_another_size_is_built_call_by_call() -> None:
    assert held(council_panelist_count=2) != held()
