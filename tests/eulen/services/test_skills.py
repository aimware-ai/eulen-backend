"""Eulen's skill library and the one rule every channel applies through it (§15, §32.112).

Pure — no database, no provider. What a chat turn, a Deep Research run, a Council session, a
draft, a card set and an agent task do with these skills is tested beside each of them.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass
from typing import Any

import pytest

from eulen.accounts.copy import LocalisedText
from eulen.accounts.ledger import Purpose
from eulen.accounts.models import Language
from eulen.accounts.pricing import holds
from eulen.accounts.reasoning import ReasoningLevels
from eulen.inference.client import CostCeilingReachedError, InferenceError
from eulen.inference.prompt import region_a
from eulen.inference.tokens import count_text
from eulen.services import skills
from eulen.services.skills import (
    LIBRARY,
    LoadStatus,
    SkillCategory,
    SkillConflictError,
    UnknownSkillError,
)

LEVELS = ReasoningLevels(levels=("none", "low", "high", "max"), default="high", internal="low")
ARABIC = f"[{chr(0x0600)}-{chr(0x06FF)}]"
CITATION_STYLES = {"apa", "mla", "chicago", "turabian", "ieee", "harvard"}


# ------------------------------------------------------------------------- the library ---


def test_the_library_is_the_six_citation_styles_the_founder_chose() -> None:
    assert {skill.id for skill in LIBRARY} == CITATION_STYLES
    assert {skill.category for skill in LIBRARY} == {SkillCategory.CITATION_STYLE}


def test_every_skill_is_named_and_described_in_both_languages_within_the_bound() -> None:
    for skill in LIBRARY:
        for text in (skill.name, skill.description):
            assert text.en.strip()
            assert text.ar.strip()
        assert len(skill.description.en) <= skill_bound()
        assert len(skill.description.ar) <= skill_bound()
        assert re.search(ARABIC, skill.name.ar), skill.id
        assert re.search(ARABIC, skill.description.ar), skill.id


def skill_bound() -> int:
    return skills.DESCRIPTION_MAX_CHARACTERS


def test_every_identifier_is_a_slash_command_a_client_can_offer() -> None:
    for skill in LIBRARY:
        assert skills.SKILL_ID_PATTERN.fullmatch(skill.id), skill.id


def test_every_body_keeps_the_passage_marker_and_never_invents_a_detail() -> None:
    """A style must never displace §10.12's `"quote" [n]`, and must never fill in an author or a
    date the material does not give."""
    for skill in LIBRARY:
        assert skills._SOURCE_RULES in skill.body, skill.id
        assert len(skill.body) <= skills.BODY_MAX_CHARACTERS
    assert "never invent a bibliographic detail" in skills._SOURCE_RULES
    assert "nowhere else" in skills._SOURCE_RULES


def test_note_styles_never_number_their_notes_in_square_brackets() -> None:
    """A bracketed number outside a quotation is removed from a grounded answer
    (`citations.strip_bare`), so a note style that wrote `[1]` would lose every note marker."""
    for identifier in ("chicago", "turabian"):
        body = skills.get(identifier).body
        assert "never in square brackets" in body
        assert "superscript" in body


def test_the_examples_name_no_real_work() -> None:
    """The entries are templates. A real DOI or URL could surface in an answer as a source."""
    for skill in LIBRARY:
        for doi in re.findall(r"10\.\S+", skill.body):
            assert doi.startswith("10.xxxx"), (skill.id, doi)
        for url in re.findall(r"https?://\S+", skill.body):
            assert re.match(r"https://(doi\.org/10\.xxxx|example\.org)", url), (skill.id, url)


def _library(**changes: Any) -> tuple[skills.Skill, ...]:
    return (dataclasses.replace(LIBRARY[0], **changes), *LIBRARY[1:])


@pytest.mark.parametrize(
    ("library", "message"),
    [
        ((*LIBRARY, LIBRARY[0]), "unique"),
        (_library(id="APA"), "valid identifier"),
        (_library(description=LocalisedText(en="x" * 161, ar="ص")), "too long"),
        (_library(description=LocalisedText(en="x", ar=" ")), "empty name or description"),
        (_library(body=""), "body"),
        (_library(body="x" * (skills.BODY_MAX_CHARACTERS + 1)), "body"),
        (_library(intents=()), "no intent"),
        (_library(intents=("mla",)), "names two skills"),
    ],
)
def test_a_malformed_library_never_starts(library: tuple[skills.Skill, ...], message: str) -> None:
    with pytest.raises(skills.LibraryError, match=message):
        skills._validated(skills.CATEGORIES, library)


def test_a_category_with_no_skills_never_starts() -> None:
    with pytest.raises(skills.LibraryError):
        skills._validated(skills.CATEGORIES, ())


# ------------------------------------------------------------------------- resolution ---


def test_a_students_choice_is_what_the_work_runs_with() -> None:
    assert skills.identifiers(skills.resolve(["ieee"])) == ["ieee"]


def test_the_same_skill_named_twice_is_one_choice() -> None:
    assert skills.identifiers(skills.resolve(["apa", "apa"])) == ["apa"]


def test_two_skills_of_one_category_are_refused() -> None:
    with pytest.raises(SkillConflictError) as refused:
        skills.resolve(["apa", "mla"])

    assert refused.value.category is SkillCategory.CITATION_STYLE
    assert refused.value.identifiers == ("apa", "mla")


def test_a_skill_the_library_does_not_have_is_refused() -> None:
    with pytest.raises(UnknownSkillError) as refused:
        skills.resolve(["apa", "vancouver"])

    assert refused.value.identifiers == ("vancouver",)


def test_an_automatic_pick_fills_a_free_category() -> None:
    assert skills.identifiers(skills.resolve([], skills.automatic(["harvard"]))) == ["harvard"]


def test_an_automatic_pick_never_displaces_the_students_choice() -> None:
    assert skills.identifiers(skills.resolve(["mla"], skills.automatic(["apa"]))) == ["mla"]


def test_a_stored_skill_the_library_has_retired_is_skipped() -> None:
    assert skills.identifiers(skills.recall(["retired-style", "ieee"])) == ["ieee"]


def test_a_stored_row_that_names_a_category_twice_keeps_its_first() -> None:
    assert skills.identifiers(skills.recall(["harvard", "apa"])) == ["harvard"]


@pytest.mark.parametrize(
    ("named", "expected"),
    [
        (["apa"], ["apa"]),
        ([" APA "], ["apa"]),
        (["/ieee"], ["ieee"]),
        (["vancouver"], []),
        (["mla", "apa"], ["mla"]),
        ([], []),
    ],
)
def test_what_a_model_names_is_read_against_the_library(
    named: list[str], expected: list[str]
) -> None:
    assert skills.identifiers(skills.automatic(named)) == expected


# --------------------------------------------------------------------- loading mid-run ---


def test_a_skill_loads_into_a_free_category() -> None:
    outcome = skills.load((), "apa")

    assert outcome.status is LoadStatus.LOADED
    assert skills.identifiers(outcome.active) == ["apa"]


def test_loading_an_active_skill_changes_nothing() -> None:
    outcome = skills.load((skills.get("apa"),), "apa")

    assert outcome.status is LoadStatus.ALREADY_ACTIVE
    assert skills.identifiers(outcome.active) == ["apa"]


def test_a_load_into_a_taken_category_is_refused_and_the_skill_there_stays() -> None:
    outcome = skills.load((skills.get("apa"),), "ieee")

    assert outcome.status is LoadStatus.CATEGORY_TAKEN
    assert outcome.occupant == skills.get("apa")
    assert skills.identifiers(outcome.active) == ["apa"]


def test_a_load_of_a_skill_the_library_does_not_have_changes_nothing() -> None:
    outcome = skills.load((skills.get("mla"),), "vancouver")

    assert outcome.status is LoadStatus.UNKNOWN
    assert skills.identifiers(outcome.active) == ["mla"]


# ------------------------------------------------------------------------ folding ---


def test_with_no_skills_the_request_is_unchanged() -> None:
    assert skills.fold((), "Explain entropy.") == "Explain entropy."


def test_a_skill_reads_ahead_of_the_request_as_though_the_student_typed_it() -> None:
    folded = skills.fold((skills.get("apa"),), "Explain entropy.")

    assert folded.startswith(skills.get("apa").body)
    assert folded.endswith("\n\nExplain entropy.")


def test_the_worst_case_is_the_longest_body_of_every_free_category() -> None:
    longest = max(LIBRARY, key=lambda skill: count_text(skill.body))

    assert skills.worst_case(()) == (longest,)


def test_the_worst_case_keeps_the_students_choice_even_when_it_is_shorter() -> None:
    shortest = min(LIBRARY, key=lambda skill: count_text(skill.body))

    assert skills.worst_case((shortest,)) == (shortest,)


# --------------------------------------------------------------------------- the menu ---


def test_the_menu_offers_every_skill_once_by_identifier() -> None:
    for skill in LIBRARY:
        assert skills.MENU.count(f"- {skill.id} — ") == 1
    assert re.fullmatch(r"[0-9a-f]{16}", skills.MENU_DIGEST)


def test_the_clause_names_the_previous_answers_skills_only_when_it_had_some() -> None:
    assert "previous answer" not in skills.selection_clause()
    assert "previous answer followed apa" in skills.selection_clause((skills.get("apa"),))


def test_the_clause_refuses_skills_for_small_talk_and_guesses() -> None:
    clause = skills.selection_clause()

    assert "greeting" in clause
    assert "Never guess" in clause
    assert "at most one skill from each category" in clause


def test_a_selection_request_reads_region_a_the_request_and_the_menu() -> None:
    request = skills.selection_request(
        language=Language.EN, content="x" * 10_000, levels=LEVELS, output_bound=512
    )

    assert request.purpose is Purpose.SKILL_SELECTION
    assert request.effort == LEVELS.internal
    assert request.max_output_tokens == 512
    assert request.messages[0] == region_a(Language.EN)
    assert request.messages[1].content == "x" * skills.SELECTION_CONTENT_CHARACTERS
    assert skills.MENU in request.messages[2].content
    assert request.messages[2].content.startswith(skills.SELECTION_INSTRUCTION)


@dataclass
class _Result:
    value: skills.SkillSelection


class _Turn:
    def __init__(self, answer: skills.SkillSelection | Exception) -> None:
        self.answer = answer
        self.models: list[type] = []

    async def parse(self, request: object, model: type, *, on_queued: object = None) -> Any:
        self.models.append(model)
        if isinstance(self.answer, Exception):
            raise self.answer
        return _Result(self.answer)


def _request() -> Any:
    return skills.selection_request(
        language=Language.AR, content="بنظام APA", levels=LEVELS, output_bound=512
    )


async def test_selection_returns_what_the_model_picked_from_the_library() -> None:
    turn = _Turn(skills.SkillSelection(skills=["APA", "vancouver", "ieee"]))

    picked = await skills.select(turn, _request())  # type: ignore[arg-type]

    assert skills.identifiers(picked) == ["apa"]
    assert turn.models == [skills.SkillSelection]


async def test_selection_the_provider_cannot_answer_selects_nothing() -> None:
    picked = await skills.select(_Turn(InferenceError("down")), _request())  # type: ignore[arg-type]

    assert picked == ()


async def test_a_credit_refusal_is_not_swallowed_as_an_empty_selection() -> None:
    with pytest.raises(CostCeilingReachedError):
        await skills.select(_Turn(CostCeilingReachedError()), _request())  # type: ignore[arg-type]


# --------------------------------------------------------------------- intent matching ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Format my references in APA please", ["apa"]),
        ("format these in apa's style", ["apa"]),
        ("cite this IEEE-style", ["ieee"]),
        ("a works cited page in MLA", ["mla"]),
        ("use Chicago style footnotes", ["chicago"]),
        ("notes and bibliography, please", ["chicago"]),
        ("I need Turabian for my thesis", ["turabian"]),
        ("Harvard referencing for this essay", ["harvard"]),
        ("وثّق المراجع بنظام APA", ["apa"]),
        ("أريد التوثيق بأسلوب شيكاغو", ["chicago"]),
        ("اريد التوثيق باسلوب شيكاغو", ["chicago"]),
        ("حسب نظام هارفارد", ["harvard"]),
        ("استخدم تورابيان", ["turabian"]),
    ],
)
def test_a_style_named_in_the_draft_is_offered(text: str, expected: list[str]) -> None:
    assert skills.identifiers(skills.match(text)) == expected


@pytest.mark.parametrize(
    "text",
    [
        "I live in Chicago and study at Harvard",
        "apathy is common in exam season",
        "What is entropy?",
        "",
    ],
)
def test_a_place_or_a_word_containing_a_name_offers_nothing(text: str) -> None:
    assert skills.match(text) == ()


def test_the_first_style_mentioned_wins_its_category() -> None:
    assert skills.identifiers(skills.match("APA or maybe MLA?")) == ["apa"]
    assert skills.identifiers(skills.match("MLA, not APA")) == ["mla"]


def test_normalisation_unifies_arabic_letter_forms_and_marks() -> None:
    assert skills.normalise("أُسلوبٌ  إِمْلاء آلة مستوى") == "اسلوب املاء الة مستوي"


def test_the_worst_case_is_measured_in_tokens_not_characters() -> None:
    """A hold and a floor count tokens; the longest body in characters is not the costliest."""
    assert count_text(skills.fold(skills.worst_case(()), "")) == skills.WORST_CASE_TOKENS
    assert max(count_text(skill.body) for skill in LIBRARY) <= skills.WORST_CASE_TOKENS


def test_a_chat_turns_hold_carries_exactly_the_librarys_worst_case() -> None:
    """The kernel cannot read the library above it, so it states the figure a chat turn's hold
    adds (`TURN_SKILL_TOKENS`). Held equal here: a skill whose text moves the worst case fails
    until the hold follows it."""
    assert holds.TURN_SKILL_TOKENS == skills.WORST_CASE_TOKENS


def test_combining_keeps_the_students_choice_and_fills_free_categories() -> None:
    assert skills.identifiers(skills.combine((skills.get("mla"),), ["apa"])) == ["mla"]
    assert skills.identifiers(skills.combine((), ["APA", "vancouver"])) == ["apa"]
