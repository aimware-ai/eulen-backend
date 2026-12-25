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
from eulen.accounts.errors import ApiError, ErrorCode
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


def test_the_library_is_the_six_citation_styles_and_teach_back() -> None:
    by_category = {
        category.id: {skill.id for skill in skills.members(category.id)}
        for category in skills.CATEGORIES
    }
    assert by_category == {
        SkillCategory.CITATION_STYLE: CITATION_STYLES,
        SkillCategory.STUDY_METHOD: {"teach-back"},
    }


def test_a_study_method_is_offered_in_a_conversation_and_nowhere_else() -> None:
    """Teaching back takes turns, and a report, a draft or a card set takes none: the other work's
    menu, its longest instruction and what it may load are all without it."""
    teach_back = skills.get("teach-back")

    assert "teach-back" in skills.CHAT_MENU
    assert "teach-back" not in skills.MENU
    assert "teach-back" in skills.selection_clause(chat=True)
    assert "teach-back" not in skills.selection_clause()
    assert teach_back in skills.worst_case((), chat=True)
    assert teach_back not in skills.worst_case(())
    assert skills.automatic(["teach-back"], chat=True) == (teach_back,)
    assert skills.automatic(["teach-back"]) == ()
    assert skills.load((), "teach-back").status is skills.LoadStatus.UNKNOWN
    assert skills.checked(["teach-back"], chat=True) == (teach_back,)
    with pytest.raises(ApiError) as refused:
        skills.checked(["apa", "teach-back"])
    assert refused.value.code is ErrorCode.UNKNOWN_SKILL
    assert refused.value.details == {"skills": ["teach-back"]}


def test_a_citation_style_and_a_study_method_apply_to_one_answer_together() -> None:
    both = skills.checked(["teach-back", "apa"], chat=True)

    assert skills.identifiers(both) == ["apa", "teach-back"]
    assert not skills.selectable(both, chat=True)
    assert skills.selectable(both[:1], chat=True)
    assert not skills.selectable(both[:1])


@pytest.mark.parametrize(
    "text",
    [
        "Let me teach it back to you",
        "Can we use the Feynman technique on entropy?",
        "check my explanation of osmosis",
        "سأشرح لك قانون نيوتن الثاني",
        "راجع شرحي للتناضح",
    ],
)
def test_asking_to_explain_it_oneself_offers_teach_back(text: str) -> None:
    assert skills.identifiers(skills.match(text)) == ["teach-back"]


@pytest.mark.parametrize("text", ["Explain entropy to me", "اشرح لي الإنتروبيا", "teach me APIs"])
def test_asking_for_an_explanation_does_not(text: str) -> None:
    assert skills.match(text) == ()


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
    for skill in skills.members(SkillCategory.CITATION_STYLE):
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
    assert skills.identifiers(skills.combine((), skills.automatic(["harvard"]))) == ["harvard"]


def test_an_automatic_pick_never_displaces_the_students_choice() -> None:
    chosen = skills.resolve(["mla"])

    assert skills.identifiers(skills.combine(chosen, skills.automatic(["apa"]))) == ["mla"]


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
    assert skills.worst_case((), chat=True) == (longest, skills.get("teach-back"))


def test_the_worst_case_keeps_the_students_choice_even_when_it_is_shorter() -> None:
    shortest = min(skills.WORK_SKILLS, key=lambda skill: count_text(skill.body))

    assert skills.worst_case((shortest,)) == (shortest,)


# --------------------------------------------------------------------------- the menu ---


def test_the_menu_offers_every_skill_once_by_identifier() -> None:
    for skill in LIBRARY:
        assert skills.CHAT_MENU.count(f"- {skill.id} — ") == 1
    for skill in skills.WORK_SKILLS:
        assert skills.MENU.count(f"- {skill.id} — ") == 1
    assert re.fullmatch(r"[0-9a-f]{16}", skills.CHAT_MENU_DIGEST)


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
        ("references in APA 7th edition", ["apa"]),
        ("a report on IEEE 802.11, cited in IEEE", ["ieee"]),
        ("cite it in IEEE 2021 format", ["ieee"]),
        ("an essay in IEEE 1500 words", ["ieee"]),
        ("lab report IEEE 750 words", ["ieee"]),
        ("IEEE 200-word abstract", ["ieee"]),
        ("lab report in IEEE 750-1000 words", ["ieee"]),
        ("an essay in IEEE 800 to 1,000 words", ["ieee"]),
        ("an essay in IEEE 750/800 words", ["ieee"]),
        ("an essay in IEEE 750 and 800 words", ["ieee"]),
        ("تقرير IEEE 500 حتى 700 كلمة", ["ieee"]),
        ("an essay in IEEE 500 or 600 words", ["ieee"]),
        ("an essay in IEEE 500+ words", ["ieee"]),
        ("تقرير IEEE 500 أو 700 كلمة", ["ieee"]),
        ("تقرير IEEE 500 إلى 700 كلمة", ["ieee"]),
        ("تقرير IEEE 800 كلمة", ["ieee"]),
        ("an essay on inflation in Harvard style 1500 words", ["harvard"]),
        ("essay APA 2000 words", ["apa"]),
        ("اكتب بحثا بنظام هارفارد 2000 كلمة", ["harvard"]),
        ("وثّق المراجع بنظام APA", ["apa"]),
        ("أريد التوثيق بأسلوب شيكاغو", ["chicago"]),
        ("بدي أدرس بطريقه فاينمان", ["teach-back"]),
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
        "How does IEEE 754 represent NaN?",
        "Explain IEEE 754 in 500 words",
        "تقرير عن IEEE 754 500 كلمة",
        "Explain the IEEE-802.11 frame format",
        "Which rounding modes does IEEE Std 754-2019 define?",
        "How does a CMOS inverter work?",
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
    assert skills.normalise("أُسلوبٌ  إِمْلاء آلة مستوى") == "اسلوب املاء اله مستوي"


def test_the_worst_case_is_measured_in_tokens_not_characters() -> None:
    """A hold and a floor count tokens; the longest body in characters is not the costliest."""
    assert count_text(skills.fold(skills.worst_case(()), "")) == skills.WORST_CASE_TOKENS
    assert max(count_text(skill.body) for skill in LIBRARY) <= skills.WORST_CASE_TOKENS


def test_a_chat_turns_hold_carries_exactly_the_librarys_worst_case() -> None:
    """The kernel cannot read the library above it, so it states the figure a chat turn's hold
    adds (`TURN_SKILL_TOKENS`). Held equal here: a skill whose text moves the worst case fails
    until the hold follows it."""
    assert holds.TURN_SKILL_TOKENS == skills.CHAT_WORST_CASE_TOKENS


def test_combining_keeps_the_students_choice_and_fills_free_categories() -> None:
    """Skills in, skills out: both sources arrive already read against the library, so the merge
    takes what `checked`, `recall`, `automatic` and `select` return and nothing is looked up
    twice."""
    mla, apa = skills.get("mla"), skills.get("apa")

    assert skills.combine((mla,), (apa,)) == (mla,)
    assert skills.combine((), (apa,)) == (apa,)
    assert skills.combine((), skills.automatic(["APA", "vancouver"])) == (apa,)
    assert skills.combine((), ()) == ()


# ------------------------------------------------------------ one selection, every channel ---


def _selection(chosen: tuple[skills.Skill, ...] = (), content: str | None = "بنظام APA") -> Any:
    return skills.selection(
        chosen, language=Language.AR, content=content, levels=LEVELS, output_bound=512
    )


def test_a_free_category_makes_a_selection_and_holds_the_most_it_could_add() -> None:
    selection = _selection()

    assert selection.request == _request()
    assert selection.held == skills.worst_case(())
    assert selection.chosen == ()


def test_a_full_choice_makes_no_selection_and_holds_exactly_what_was_chosen() -> None:
    shortest = min(skills.WORK_SKILLS, key=lambda skill: len(skill.body))

    selection = _selection((shortest,))

    assert selection.request is None
    assert selection.held == (shortest,)


@pytest.mark.parametrize("content", [None, ""])
def test_nothing_to_select_from_makes_no_selection_and_holds_no_worst_case(
    content: str | None,
) -> None:
    """A flashcard set with no title (§15.5): no call, so no instruction a call could add."""
    selection = _selection(content=content)

    assert selection.request is None
    assert selection.held == ()


async def test_a_selection_applies_the_students_skills_then_the_models_pick() -> None:
    turn = _Turn(skills.SkillSelection(skills=["ieee"]))

    assert skills.identifiers(await _selection().applied(turn)) == ["ieee"]
    assert turn.models == [skills.SkillSelection]


async def test_no_selection_makes_no_call() -> None:
    turn = _Turn(skills.SkillSelection(skills=["ieee"]))
    mla = skills.get("mla")

    assert await _selection((mla,)).applied(turn) == (mla,)
    assert turn.models == []


async def test_a_selections_credit_refusal_reaches_the_work() -> None:
    """Re-raised by the shared sequence; only a task run answers it differently, in its own
    module (`agent.tasks._applied`)."""
    with pytest.raises(CostCeilingReachedError):
        await _selection().applied(_Turn(CostCeilingReachedError()))


# ----------------------------------------------------------------- matching a long draft ---


def test_a_long_draft_is_matched_at_its_opening_and_its_closing() -> None:
    """A draft of any length gets suggestions (`POST /v1/skills/match`): the style is named where
    the student says what they want, before or after what they pasted."""
    window = skills.MATCH_WINDOW_CHARACTERS
    essay = "lorem ipsum " * (3 * window // 12)

    assert skills.identifiers(skills.match(f"{essay} references in APA please")) == ["apa"]
    assert skills.identifiers(skills.match(f"Cite this in IEEE: {essay}")) == ["ieee"]
    assert skills.identifiers(skills.match(f"In MLA: {essay} or Harvard")) == ["mla"]


def test_a_long_drafts_middle_is_not_read_and_no_phrase_spans_the_cut() -> None:
    window = skills.MATCH_WINDOW_CHARACTERS
    filler = "x" * window

    assert skills.match(f"{filler} {filler} use apa {filler} {filler}") == ()
    # `notes and` closes the opening window and `bibliography` opens the closing one.
    opening = "x" * (window - len(" notes and")) + " notes and"
    closing = "bibliography " + "x" * (window - len("bibliography "))
    assert skills.match(f"{opening} {filler} {closing}") == ()
    assert skills.identifiers(skills.match("notes and bibliography")) == ["chicago"]


def test_a_draft_up_to_two_windows_is_read_whole() -> None:
    window = skills.MATCH_WINDOW_CHARACTERS
    middle = "use apa"
    padding = "x" * (window - len(middle) // 2 - 2)

    draft = f"{padding} {middle} {padding}"

    assert len(draft) <= 2 * window
    assert skills.identifiers(skills.match(draft)) == ["apa"]
