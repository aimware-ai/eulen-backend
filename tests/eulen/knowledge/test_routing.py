"""§10.2's routing layer: what it asks, what it caches, and what it does when it cannot
answer (§10.2, §12.4, §32.10).

Three properties carry the section:

- **The escalation clause is never sent to a tier that cannot act on it** (§12.4), and any
  score that arrives anyway is discarded — so the rule holds at the point it is *read*
  rather than only at the point it is asked for.
- **A classification that fails degrades to "retrieve"**, because §10.1 makes baseline
  grounded retrieval universal and non-tier-gatable: a router that failed closed would
  convert a classifier outage into an ungrounded product.
- **The cache key is (thread, normalised turn, source menu)**, so a resend does not re-pay
  and a deployment that gained a source does not keep serving classifications made before
  it existed.
"""

from __future__ import annotations

import ast
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest

from eulen.accounts.entitlements import DeepResearchAccess
from eulen.accounts.pricing import holds
from eulen.inference.client import InferenceError
from eulen.inference.tokens import count_text
from eulen.knowledge import routing
from eulen.knowledge.external.language import LanguageResolver
from eulen.knowledge.routing import Router, RoutingDecision
from eulen.knowledge.sources import SourceKind
from eulen.services import skills
from tests.conftest import REPOSITORY_ROOT
from tests.eulen.inference.conftest import LEVELS

REGISTERED = (SourceKind.BOOK_LIBRARY, SourceKind.PERSONAL_MATERIAL, SourceKind.ACADEMIC)

FULLWIDTH = "".join(chr(ord(letter) - 0x20 + 0xFF00) for letter in "MITOSIS")
"""The same word typed on a full-width keyboard.

Built rather than written out, so this file stays ASCII: NFKC folds these onto their
ordinary Latin counterparts, which is correct for a cache key and would be wrong for
anything displayed.
"""


# ------------------------------------------------------------- the escalation gate ---


def test_every_field_the_classifier_is_asked_for_is_read_by_the_product() -> None:
    """A field in the response schema is output the highest-volume call pays for on every turn,
    so one that nothing reads is a cost with no use. `detected_dialect` was one: asked for and
    returned on every turn while nothing read it, until it was removed (§22.2, 2026-11-16).

    Held structurally, as `test_reasoning_decoupling.py` holds its rule: every field must be read
    as an attribute somewhere in the product outside this module, which a field added without a
    consumer fails at once.
    """
    root = REPOSITORY_ROOT / "eulen"
    module = root / "knowledge" / "routing.py"
    read = {
        node.attr
        for path in root.rglob("*.py")
        if path != module
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
    }

    assert [field for field in RoutingDecision.model_fields if field not in read] == []


def test_the_escalation_clause_is_omitted_for_a_tier_that_cannot_escalate() -> None:
    """§12.4 makes Deep Research unavailable on Idle, and asking a classifier to score an
    escalation nothing can escalate to is paying tokens on the highest-volume call in the
    product for a number that is discarded."""
    assert not routing.escalation_applies(DeepResearchAccess.NONE)
    assert routing.escalation_applies(DeepResearchAccess.LIMITED)
    assert routing.escalation_applies(DeepResearchAccess.FULL)


def test_the_instruction_carries_the_clause_only_when_it_applies() -> None:
    assert routing.ESCALATION_CLAUSE in routing.instruction(REGISTERED, escalation=True)
    assert routing.ESCALATION_CLAUSE not in routing.instruction(REGISTERED, escalation=False)


def test_only_registered_sources_are_offered() -> None:
    """ "Configuration is not availability" applied to what the model is told exists
    (§32.44): a deployment without Firecrawl offers no `paper_passages`, so the classifier
    cannot select something the descent would immediately skip."""
    menu = routing.source_menu(REGISTERED)

    assert "- academic — " in menu
    assert "paper_passages" not in menu
    assert "web_search" not in menu


@pytest.mark.parametrize("kind", list(SourceKind))
def test_every_name_the_menu_shows_is_one_the_answer_may_use(kind: SourceKind) -> None:
    """The word the classifier is shown is the word the response schema accepts. The menu
    once spelled four of five rungs differently from the enum, and an answer that used the
    menu's spelling failed validation and retrieved unclassified."""
    [line] = routing.source_menu([kind]).splitlines()[1:]
    shown = line.removeprefix("- ").split(" — ", 1)[0]

    assert routing.RoutingDecision.model_validate({"sources": [shown]}).sources == [kind]


# ----------------------------------------------------------------- the normalisation ---


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("How does mitosis work?", "how does   mitosis work?\n"),
        # Full-width Latin: the same word typed on a different keyboard. NFKC folds it,
        # which is correct for a cache key and would be wrong for anything displayed.
        (FULLWIDTH, "mitosis"),
    ],
)
def test_the_same_question_normalises_to_the_same_key(left: str, right: str) -> None:
    """A resend of the same message with a trailing newline must hit the same entry, and a
    question typed on a different keyboard is the same question."""
    assert routing.cache_key("t", left, registered=frozenset(REGISTERED)) == routing.cache_key(
        "t", right, registered=frozenset(REGISTERED)
    )


def test_two_different_questions_do_not_collide() -> None:
    """This key decides whether a turn re-pays for classification, so a normalisation that
    merged distinct turns would serve one turn's routing to another."""
    assert routing.cache_key(
        "t", "how does mitosis work", registered=frozenset(REGISTERED)
    ) != routing.cache_key("t", "how does meiosis work", registered=frozenset(REGISTERED))


def test_the_same_question_in_two_threads_does_not_collide() -> None:
    assert routing.cache_key(
        "one", "same words", registered=frozenset(REGISTERED)
    ) != routing.cache_key("two", "same words", registered=frozenset(REGISTERED))


def test_a_changed_source_menu_invalidates_the_key() -> None:
    """The menu is in the prompt, so it is in the key: a deployment that gained Firecrawl
    mid-cache would otherwise keep serving classifications made when it did not exist, and
    the entry would look valid for its whole TTL."""
    assert routing.cache_key("t", "q", registered=frozenset(REGISTERED)) != routing.cache_key(
        "t", "q", registered=frozenset({*REGISTERED, SourceKind.WEB_SEARCH})
    )


def test_the_key_is_a_digest_rather_than_the_students_words() -> None:
    """A Redis key built from arbitrary user text is a key containing whatever the student
    typed — separators included, which `namespaced_key` cannot police once they are inside a
    segment."""
    key = routing.cache_key("t", "a: b: c", registered=frozenset(REGISTERED))

    assert ":" not in key
    assert len(key) == 64


# --------------------------------------------------------------------- degradation ---


def test_an_unavailable_classification_still_retrieves() -> None:
    """§10.1 makes baseline grounded retrieval universal across every tier and says it
    cannot be tier-gated — so the fallback that preserves the product is the one that
    retrieves, and `sources.selected` reads the empty list as *every* registered source."""
    decision = RoutingDecision.unavailable()

    assert decision.needs_retrieval
    assert decision.sources == []
    assert decision.deep_research_score == 0.0
    assert decision.detected_language is None


def test_every_field_has_a_default() -> None:
    """§9.6's fallback path asks a model for JSON in prose mode, and a schema whose every
    field is required turns one omitted key into a failed classification and a re-paid
    call."""
    decision = RoutingDecision.model_validate({})

    assert decision.needs_retrieval
    assert not decision.is_course_specific


def test_a_score_outside_the_range_is_refused() -> None:
    with pytest.raises(ValueError):
        RoutingDecision.model_validate({"deep_research_score": 1.4})


# ------------------------------------------------------------- the onboarding nudge ---


@pytest.mark.parametrize(
    ("course_specific", "university", "major", "expected"),
    [
        (True, None, None, True),
        (True, "University of Jordan", None, True),
        (True, None, "Biology", True),
        (True, "University of Jordan", "Biology", False),
        (False, None, None, False),
    ],
)
def test_the_nudge_fires_only_where_it_is_actionable(
    course_specific: bool, university: str | None, major: str | None, expected: bool
) -> None:
    """§10.2 names `is_course_specific` the single fact that lets a client decide whether to
    resurface §5.4's onboarding nudge — and both halves are required.

    A student asking a general question is not who the nudge is for; a student who already
    said where they study has nothing to be asked. Emitting it without either condition
    would turn an optional, non-blocking profile (§4.6.2) into a recurring prompt.
    """
    from eulen.chat.turn import nudge_applies
    from eulen.inference.context import Profile

    decision = RoutingDecision(is_course_specific=course_specific)
    profile = Profile(university=university, major=major)

    assert nudge_applies(decision, profile) is expected


# --------------------------------------------------------------------- the cache ---


class _Cache:
    """A `Cache` that answers from memory, or fails on demand."""

    def __init__(self, *, broken: bool = False) -> None:
        self.values: dict[str, str] = {}
        self.broken = broken

    async def get(self, *parts: str) -> str | None:
        if self.broken:
            raise RuntimeError("cache unreachable")
        return self.values.get(":".join(parts))

    async def set(self, *parts: str, value: str, ttl: timedelta) -> None:
        if self.broken:
            raise RuntimeError("cache unreachable")
        assert ttl > timedelta(0)
        self.values[":".join(parts)] = value


def _router(cache: object) -> Router:
    return Router(
        cache,  # type: ignore[arg-type]
        ttl=timedelta(seconds=300),
        resolver=LanguageResolver(arabic_ratio=0.25),
        output_bound=4_096,
        levels=LEVELS,
    )


async def test_a_cached_classification_is_returned() -> None:
    cache = _Cache()
    router = _router(cache)
    await router.remember("key", RoutingDecision(needs_retrieval=False, detected_language="ar"))

    remembered = await router.cached("key")

    assert remembered is not None
    assert remembered.detected_language == "ar"


async def test_an_unreachable_cache_costs_a_classification_not_a_turn() -> None:
    """A cache that cannot be read is a classification that gets made again — slower and
    more expensive, never wrong."""
    router = _router(_Cache(broken=True))

    assert await router.cached("key") is None
    await router.remember("key", RoutingDecision())  # must not raise


async def test_a_cached_value_that_no_longer_validates_is_dropped() -> None:
    """A schema that changed under a live cache. Trusting a partially-decoded decision would
    route a turn on fields that mean something else now."""
    cache = _Cache()
    cache.values["router:key"] = '{"deep_research_score": "not a number"}'

    assert await _router(cache).cached("key") is None


# ------------------------------------------------------ the language of the message ---

ARABIC_QUESTION = "ما هي أسباب الحرب العالمية الأولى وما هي نتائجها على أوروبا؟"
ENGLISH_QUESTION = "What were the causes of the First World War and its consequences in Europe?"


@dataclass
class _Result:
    value: RoutingDecision


class _Turn:
    """A `Turn` whose classifier answers with a scripted decision, or fails."""

    def __init__(self, decision: RoutingDecision | None) -> None:
        self.decision = decision
        self.calls = 0
        self.requests: list[Any] = []

    async def parse(self, request: object, model: type, *, on_queued: object = None) -> Any:
        self.calls += 1
        self.requests.append(request)
        if self.decision is None:
            raise InferenceError("the classifier is down")
        return _Result(self.decision)


async def classify(router: Router, turn: _Turn, content: str) -> RoutingDecision:
    return await router.classify(
        turn,  # type: ignore[arg-type]
        replay=(),
        registered=REGISTERED,
        escalation=False,
        thread_id="thread",
        content=content,
    )


@pytest.mark.parametrize(
    ("content", "expected"), [(ARABIC_QUESTION, "ar"), (ENGLISH_QUESTION, "en")]
)
async def test_a_language_the_model_left_null_is_read_from_the_message(
    content: str, expected: str
) -> None:
    """The model never populated `detected_language` — null on all 300 decisions the held-out round
    recorded — so every turn retrieved in the account's language and the per-language metric was
    blind."""
    router = _router(_Cache())

    decision = await classify(router, _Turn(RoutingDecision(needs_retrieval=True)), content)

    assert decision.detected_language == expected


async def test_a_language_the_model_did_report_is_kept() -> None:
    decision = await classify(
        _router(_Cache()),
        _Turn(RoutingDecision(detected_language="fr")),
        ENGLISH_QUESTION,
    )

    assert decision.detected_language == "fr"


async def test_a_message_too_short_to_measure_stays_null() -> None:
    decision = await classify(_router(_Cache()), _Turn(RoutingDecision()), "مرحبا")

    assert decision.detected_language is None


async def test_the_fallback_when_the_classifier_is_down_still_knows_the_language() -> None:
    decision = await classify(_router(_Cache()), _Turn(None), ARABIC_QUESTION)

    assert decision.needs_retrieval  # the fallback that preserves the product
    assert decision.detected_language == "ar"


async def test_a_cached_classification_without_a_language_is_filled_on_the_way_out() -> None:
    cache = _Cache()
    router = _router(cache)
    key = routing.cache_key("thread", ARABIC_QUESTION, registered=frozenset(REGISTERED))
    await router.remember(key, RoutingDecision(needs_retrieval=False))
    turn = _Turn(RoutingDecision())

    decision = await classify(router, turn, ARABIC_QUESTION)

    assert turn.calls == 0  # served from the cache
    assert decision.detected_language == "ar"
    assert not decision.needs_retrieval


async def test_a_classification_is_logged_with_its_latency_and_what_it_produced(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The router is the highest-volume model call and the one the retrieval terms ride on, so its
    latency and yield are read from a log line rather than from a one-off evaluation."""
    decision = RoutingDecision(
        retrieval_terms=["world war", "causes"], retrieval_phrases=["First World War"]
    )

    with caplog.at_level(logging.INFO, logger="eulen.knowledge.routing"):
        await classify(_router(_Cache()), _Turn(decision), ARABIC_QUESTION)

    (record,) = [r for r in caplog.records if r.getMessage() == "Routing classified"]
    extras = record.__dict__
    assert extras["router_latency_ms"] >= 0
    assert extras["router_retrieval_terms"] == 2
    assert extras["router_retrieval_phrases"] == 1
    assert extras["router_language"] == "ar"
    assert extras["router_language_from_model"] is False


async def test_the_classification_is_sent_with_the_routers_own_output_bound() -> None:
    """The router's answer is a short object; its rung's 16,000-token cap let a runaway hold a
    turn for minutes before it fell back (founder decision, 2026-10-22)."""
    turn = _Turn(RoutingDecision())

    await classify(_router(_Cache()), turn, ENGLISH_QUESTION)

    (request,) = turn.requests
    assert request.max_output_tokens == 4_096


# ------------------------------------------------------------------- the skill choice ---


def test_the_instruction_offers_every_skill_after_what_retrieval_needs() -> None:
    """The turn picks its skills on the call it already makes (§15.6, §32.112)."""
    asked = routing.instruction(REGISTERED, escalation=False)

    assert asked.index(routing.ROUTING_INSTRUCTION) < asked.index(skills.MENU)
    assert asked.endswith(skills.selection_clause())
    assert routing.SKILL_LEAD in asked


def test_the_previous_answers_skills_are_named_in_the_instruction_and_the_key() -> None:
    apa = (skills.get("apa"),)

    assert skills.selection_clause(apa) in routing.instruction(
        REGISTERED, escalation=False, previous=apa
    )
    assert routing.cache_key("t", "more", registered=frozenset(REGISTERED)) != routing.cache_key(
        "t", "more", registered=frozenset(REGISTERED), previous=apa
    )


async def test_skills_the_model_names_are_read_against_the_library() -> None:
    """An invented identifier is dropped, a second pick in a category is dropped, and neither
    fails the classification the turn's retrieval rides on."""
    decision = await classify(
        _router(_Cache()),
        _Turn(RoutingDecision(skills=["Vancouver", "IEEE", "apa"])),
        ENGLISH_QUESTION,
    )

    assert decision.skills == ["ieee"]


async def test_the_previous_answers_skills_reach_the_classifier() -> None:
    turn = _Turn(RoutingDecision())

    await _router(_Cache()).classify(
        turn,  # type: ignore[arg-type]
        replay=(),
        registered=REGISTERED,
        escalation=False,
        thread_id="thread",
        content=ENGLISH_QUESTION,
        previous_skills=(skills.get("harvard"),),
    )

    (request,) = turn.requests
    assert "previous answer followed harvard" in request.messages[-1].content


async def test_a_classifier_that_is_down_picks_no_skill() -> None:
    decision = await classify(_router(_Cache()), _Turn(None), ENGLISH_QUESTION)

    assert decision.skills == []


# ------------------------------------------- a turn whose student chose every category ---

EVERY_CATEGORY = (skills.get("apa"),)
"""A choice that leaves nothing to pick: the library has one category."""


async def _classified(
    router: Router, turn: _Turn, *, chosen: tuple[skills.Skill, ...]
) -> RoutingDecision:
    return await router.classify(
        turn,  # type: ignore[arg-type]
        replay=(),
        registered=REGISTERED,
        escalation=False,
        thread_id="thread",
        content=ENGLISH_QUESTION,
        previous_skills=(skills.get("harvard"),),
        chosen_skills=chosen,
    )


def test_the_choice_used_here_fills_every_category() -> None:
    assert not skills.selectable(EVERY_CATEGORY)


def test_the_skill_choice_is_left_out_of_an_instruction_that_does_not_ask_for_it() -> None:
    asked = routing.instruction(
        REGISTERED, escalation=True, previous=EVERY_CATEGORY, skill_choice=False
    )

    assert routing.SKILL_LEAD not in asked
    assert skills.MENU not in asked
    assert "previous answer followed" not in asked
    assert asked.endswith(routing.ESCALATION_CLAUSE)
    assert routing.ROUTING_INSTRUCTION in asked


async def test_a_turn_with_every_category_chosen_is_not_sent_the_menu() -> None:
    """The student's choice outranks any pick (§15.6), so the menu could not change the answer
    — and it is 274 tokens on the busiest call in the product."""
    turn = _Turn(RoutingDecision(needs_retrieval=True))

    decision = await _classified(_router(_Cache()), turn, chosen=EVERY_CATEGORY)

    (request,) = turn.requests
    asked = request.messages[-1].content
    assert skills.MENU not in asked
    assert routing.SKILL_LEAD not in asked
    assert routing.ROUTING_INSTRUCTION in asked
    assert decision.needs_retrieval is True


async def test_a_turn_with_a_free_category_is_still_sent_the_menu() -> None:
    turn = _Turn(RoutingDecision())

    await _classified(_router(_Cache()), turn, chosen=())

    (request,) = turn.requests
    assert skills.MENU in request.messages[-1].content
    assert "previous answer followed harvard" in request.messages[-1].content


async def test_a_skill_named_without_being_asked_for_is_discarded() -> None:
    """The response schema still has the field, so a model may fill it unasked; that is the
    model inventing a pick, and it is neither returned nor cached."""
    cache = _Cache()
    turn = _Turn(RoutingDecision(skills=["ieee"]))

    decision = await _classified(_router(cache), turn, chosen=EVERY_CATEGORY)

    assert decision.skills == []
    (stored,) = cache.values.values()
    assert RoutingDecision.model_validate_json(stored).skills == []


async def test_a_classification_made_without_the_menu_is_not_served_to_a_turn_that_needs_it() -> (
    None
):
    """The same words in the same thread, sent first with a style attached and then without:
    the second must be classified again, or it would be answered with no skill picked."""
    cache = _Cache()
    router = _router(cache)
    await _classified(router, _Turn(RoutingDecision()), chosen=EVERY_CATEGORY)
    asked_again = _Turn(RoutingDecision(skills=["ieee"]))

    decision = await _classified(router, asked_again, chosen=())

    assert asked_again.calls == 1
    assert decision.skills == ["ieee"]
    assert len(cache.values) == 2


async def test_a_resend_with_the_same_choice_is_still_a_cache_hit() -> None:
    cache = _Cache()
    router = _router(cache)
    await _classified(router, _Turn(RoutingDecision()), chosen=EVERY_CATEGORY)
    resent = _Turn(RoutingDecision())

    await _classified(router, resent, chosen=(skills.get("mla"),))

    assert resent.calls == 0


def test_a_key_without_the_skill_choice_ignores_what_its_prompt_did_not_carry() -> None:
    """Neither the menu nor the previous answer's skills were in the prompt, so neither splits
    the entry: a turn with every category chosen hits the cache whatever came before it."""
    registered = frozenset(REGISTERED)

    assert routing.cache_key(
        "t", "q", registered=registered, previous=EVERY_CATEGORY, skill_choice=False
    ) == routing.cache_key("t", "q", registered=registered, skill_choice=False)
    assert routing.cache_key("t", "q", registered=registered) != routing.cache_key(
        "t", "q", registered=registered, skill_choice=False
    )


def test_a_chat_turns_hold_carries_the_most_the_skill_choice_adds_to_the_router() -> None:
    """The kernel cannot read the router above it, so it states the figure a measured turn's
    hold adds for the menu (`TURN_SKILL_CHOICE_TOKENS`). Held equal here to the router's own
    text at its longest — with the previous answer's skill named — so a menu, a rule or a
    skill identifier that moves it fails until the hold follows."""
    without = count_text(routing.instruction(REGISTERED, escalation=True, skill_choice=False))
    most = max(
        count_text(routing.instruction(REGISTERED, escalation=True, previous=previous))
        for previous in ((), *((skill,) for skill in skills.LIBRARY))
    )

    assert most - without == holds.TURN_SKILL_CHOICE_TOKENS
