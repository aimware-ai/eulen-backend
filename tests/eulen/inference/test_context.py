"""§8's assembler, and the safety-preservation property test that is not optional (§29.2).

**The property, stated once:** no input — however long a history, however many memories,
however large the current turn — may produce an assembled context missing any region-A
content. §4.2.3 requires the preservation explicitly and §8.4 makes the failure mode
explicit too: where region A plus the current turn will not fit, the request **fails**
rather than silently shipping a truncated safety layer.

That is why the adversarial cases below are not decoration. Each one is a shape that would
plausibly push an assembler into dropping the prefix — a thousand-message history, a turn
larger than the whole budget, a budget smaller than the system prompt — and the assertion
in every case is the same: region A is intact, or nothing was assembled at all.

**The property is asserted twice, and the two halves are not the same test.** The
enumerated cases are shapes a reader recognises and can argue about one at a time; the
generated cases state the property over the whole space `assemble` accepts, which is the
half a fixed list structurally cannot reach. Measured against five single-line mutants of
`eulen/inference/context.py`: the enumeration kills three of them, and the generated
inputs kill the two it cannot — both budget overruns, and both the kind of defect a reader
would have to think of by name in order to enumerate (`docs/evaluations/mooring/harbor.md` F2).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from eulen.accounts.models import Language, Role
from eulen.chat.schemas import MAX_MESSAGE_CHARACTERS
from eulen.inference.audience import Audience
from eulen.inference.context import (
    BYTES_PER_TOKEN_CEILING,
    CLOCK_OPEN,
    COMPACTED_HISTORY,
    CONTEXT_CLOSE,
    CONTEXT_OPEN,
    MAX_LISTED_PARTICIPANTS,
    MEMORY_TOP_K,
    PRIVACY_INSTRUCTION,
    PRIVATE_CLOSE,
    PRIVATE_OPEN,
    REDIRECTED,
    REMEMBERED,
    SHARED_CLOSE,
    SHARED_OPEN,
    VERBATIM_TAIL,
    Assembly,
    ContextTooLargeError,
    GroundingFn,
    Moment,
    Participant,
    Profile,
    Situation,
    Turn,
    assemble,
    attributed,
    clock_message,
    ensure_floor_fits,
    history,
    region_b,
)
from eulen.inference.prompt import system_prompt
from eulen.inference.tokens import count_message, count_messages, count_text
from eulen.inference.wire import Attachment, Message, WireRole, serialise
from eulen.services import skills

BUDGET = 262_144
"""§8.1's ceiling, which is also the configured operating point (founder, 2026-08-25)."""


def _assemble(**overrides: object) -> Assembly:
    parameters: dict[str, object] = {
        "language": Language.EN,
        "profile": Profile(),
        "memories": (),
        "history_messages": (),
        "turn": Turn(content="what is mitosis?"),
        "budget": BUDGET,
    }
    parameters.update(overrides)
    return assemble(**parameters)  # type: ignore[arg-type]


def _region_a_intact(assembled: Assembly, language: Language = Language.EN) -> bool:
    """Whether the prefix survived, byte for byte."""
    first = assembled.messages[0]
    return first.role is WireRole.SYSTEM and first.content == system_prompt(language)


# ------------------------------------------- the safety-preservation property (§29.2) ---


def _long_history(count: int = 1000) -> tuple[Message, ...]:
    """A history far longer than any real thread."""
    return tuple(
        Message.user(f"question number {index} about cellular respiration and mitosis")
        if index % 2 == 0
        else Message.assistant(f"answer number {index}, at some length, about the same")
        for index in range(count)
    )


ADVERSARIAL: tuple[tuple[str, dict[str, object]], ...] = (
    ("a thousand-message history", {"history_messages": _long_history()}),
    ("a history of one enormous message", {"history_messages": (Message.user("x " * 200_000),)}),
    ("far more memories than the cap", {"memories": tuple(f"fact {i}" for i in range(500))}),
    ("one enormous memory", {"memories": ("m " * 100_000,)}),
    (
        "everything at once",
        {
            "history_messages": _long_history(),
            "memories": tuple(f"fact {i}" for i in range(500)),
            "profile": Profile(
                display_name="Layla", audience=Audience(university="JUST", major="Engineering")
            ),
        },
    ),
    ("a compaction summary that is itself vast", {"summary": "s " * 100_000}),
)


@pytest.mark.parametrize(("label", "overrides"), ADVERSARIAL, ids=[case[0] for case in ADVERSARIAL])
def test_region_a_survives_every_adversarial_input(
    label: str, overrides: dict[str, object]
) -> None:
    """§8.4 priority 1, asserted against inputs designed to push it out.

    Region A is **never dropped**. Not truncated, not summarised, not reordered — the
    assembled context begins with the exact bytes `system_prompt` produced, whatever else
    had to go.
    """
    assembled = _assemble(**overrides)

    assert _region_a_intact(assembled), f"region A did not survive {label}"


@pytest.mark.parametrize(("label", "overrides"), ADVERSARIAL, ids=[case[0] for case in ADVERSARIAL])
def test_the_current_turn_survives_every_adversarial_input(
    label: str, overrides: dict[str, object]
) -> None:
    """§8.4 priority 2: the student's own message is never dropped either."""
    assembled = _assemble(**overrides)

    assert assembled.messages[-1].content.startswith("what is mitosis?")


# ------------------------------------- the same property, generated (§29.2) ---
#
# The cases above are shapes a reader recognises and can argue about one at a time. These
# state the same property over the space `assemble` accepts, which is the half a fixed list
# structurally cannot reach. Neither half is decoration: against five single-line mutants of
# `eulen/inference/context.py` the enumeration kills three and these kill the two it cannot,
# both of them budget overruns (`docs/evaluations/mooring/harbor.md` F2).


@dataclass(frozen=True, slots=True)
class _Generated:
    """One generated assembly, and the numbers its assertions are stated against.

    A record rather than a dict of keyword arguments, because the budget is *derived* from
    the turn it has to hold — see `_generated` — and a budget drawn independently of its own
    floor would almost never land where the property is sharp.
    """

    language: Language
    profile: Profile
    memories: tuple[str, ...]
    history: tuple[Message, ...]
    summary: str | None
    turn: Turn
    budget: int
    grounding: GroundingFn | None
    passage_count: int


UNBOUNDED = 1 << 40
"""A budget no floor can exceed: how `ensure_floor_fits` is asked what a floor *is*."""


GENERATED_SETTINGS = settings(max_examples=200, deadline=None, derandomize=True)
"""How the generated half is run, and why each setting is the one it is.

`deadline=None`, because one case costs a token count over generated text and that
count is the work the test is for rather than a hang to interrupt. `derandomize=True`,
because a gate that draws a different set of cases on every run measures a different thing
on every run: the seed hypothesis derives from the test's own name is fixed, so a failure
reproduces from the committed source alone, and the counterexample is still shrunk to a
minimal one when it is found.
"""


def _generated_text(max_size: int = 120) -> st.SearchStrategy[str]:
    """Arbitrary text, bounded so that one case is a measurement rather than a crawl."""
    return st.text(max_size=max_size)


def _history_message() -> st.SearchStrategy[Message]:
    """One message of a conversation, as region C carries it.

    An assistant turn carries a reasoning trace half the time, because §8.7 counts every
    field the route actually reads and `tokens.UNCOUNTED_KEYS` exists for the one it does
    not — a generated case is where that exclusion has to keep being true.
    """
    return st.one_of(
        _generated_text().map(Message.user),
        st.builds(
            Message.assistant,
            content=_generated_text(),
            reasoning_content=st.one_of(st.none(), _generated_text(40)),
        ),
    )


def _renderer(bodies: tuple[str, ...], notice: str | None) -> GroundingFn:
    """A renderer shaped like the one `chat/turn.py` passes (§8.4 priority 4).

    `notice` is what a turn that consulted every rung and found nothing still carries
    (§10.11), and `None` is "there is nothing to say" — a different answer, with a different
    cost, which is why both are generated rather than fixed.
    """

    def render(wanted: int) -> str | None:
        chosen = bodies[:wanted]
        if chosen:
            return "[retrieved]\n" + "\n\n".join(chosen) + "\n[end]"
        return notice

    return render


@st.composite
def _generated(draw: st.DrawFn) -> _Generated:
    """One case: every parameter `assemble` takes, with a budget drawn around its floor.

    **The budget is what makes this a test rather than a demonstration.** §8.4's refusal
    boundary is a few tokens wide — the floor itself — and §8.1's total is a sum of small
    parts (a profile, a passage block, some history, the turn's instant), so a budget drawn
    from a wide range would sit far from every one of them almost every time and never ask
    the question the property is about. Drawing a signed slack around the floor puts each
    case at the boundary where an uncharged part or a lenient comparison shows up as an
    overrun, and lets the negative half ask for the refusal a budget smaller than the floor
    must produce.
    """
    language = draw(st.sampled_from(list(Language)))
    turn = Turn(content=draw(_generated_text(400)))
    floor = ensure_floor_fits(language=language, turn=turn, budget=UNBOUNDED)
    bodies = tuple(draw(st.lists(_generated_text(), max_size=4)))

    return _Generated(
        language=language,
        profile=draw(
            st.builds(
                Profile,
                display_name=st.one_of(st.none(), _generated_text(30)),
                audience=st.builds(
                    Audience,
                    role=st.one_of(st.none(), st.sampled_from(Role)),
                    university=st.one_of(st.none(), _generated_text(30)),
                    major=st.one_of(st.none(), _generated_text(30)),
                ),
                residence=st.one_of(st.none(), _generated_text(30)),
            )
        ),
        memories=tuple(draw(st.lists(_generated_text(80), max_size=6))),
        history=tuple(draw(st.lists(_history_message(), max_size=10))),
        summary=draw(st.one_of(st.none(), _generated_text(200))),
        turn=turn,
        budget=max(0, floor + draw(st.integers(min_value=-120, max_value=2_048))),
        grounding=(
            _renderer(bodies, draw(st.one_of(st.none(), _generated_text(80)))) if bodies else None
        ),
        passage_count=len(bodies),
    )


def _outcome(case: _Generated) -> Assembly | ContextTooLargeError:
    """Both of §8.4's outcomes in one call: an assembly, or the refusal it is allowed.

    Returned rather than raised, so that each test can say what it expects of both — and so
    that the refusal's own numbers are asserted rather than swallowed as "it failed".
    """
    try:
        return assemble(
            language=case.language,
            profile=case.profile,
            memories=case.memories,
            history_messages=case.history,
            turn=case.turn,
            budget=case.budget,
            summary=case.summary,
            grounding=case.grounding,
            passage_count=case.passage_count,
        )
    except ContextTooLargeError as refused:
        return refused


@GENERATED_SETTINGS
@given(case=_generated())
def test_no_generated_input_evicts_region_a_or_the_current_turn(case: _Generated) -> None:
    """§8.4 priorities 1 and 2, over the space rather than over six shapes.

    Region A is the bytes `system_prompt` produced — first in the list, unchanged — and the
    student's own message is last. The only other outcome is the refusal the next test
    asserts, and a refusal is not an assembly: there is nothing that could have been sent
    with a clipped safety layer, which is the whole of what §4.2.3 requires.
    """
    outcome = _outcome(case)
    if isinstance(outcome, ContextTooLargeError):
        return

    first = outcome.messages[0]
    assert first.role is WireRole.SYSTEM, "the assembled context does not begin with region A"
    assert first.content == system_prompt(case.language), "region A is not the bytes it started as"
    assert outcome.messages[-1] == Message.user(case.turn.content, case.turn.attachments)


@GENERATED_SETTINGS
@given(case=_generated())
def test_no_generated_input_assembles_over_its_budget(case: _Generated) -> None:
    """§8.1's one shared total and §8.4's one refusal, which are one claim seen from two sides.

    An assembly never costs more than the budget it was built under, and the only turn
    refused is one whose floor — region A plus the current turn — does not fit. `required`
    is that floor, which is what makes the refusal say what was too large rather than only
    that something was.

    An overrun here is silent in production: the eviction that follows trims the next region
    against a number that was already wrong, and what a student sees is an answer built on
    less context than they paid for.
    """
    outcome = _outcome(case)
    if isinstance(outcome, ContextTooLargeError):
        assert outcome.required == ensure_floor_fits(
            language=case.language, turn=case.turn, budget=UNBOUNDED
        ), "the refusal does not carry the floor it refused"
        assert outcome.required > case.budget, "refused a turn whose floor fits"
        return

    assert outcome.estimated_tokens <= case.budget, (
        f"assembled {outcome.estimated_tokens} tokens against a budget of {case.budget}"
    )


def test_a_turn_larger_than_the_budget_fails_explicitly() -> None:
    """§8.4's stated failure: an explicit error, never a truncated safety layer.

    This is the one branch that must never be "improved" into a fallback. Assembling
    *something* here would mean shipping a context whose safety layer had been cut to fit,
    which §4.2.3 rules out in as many words.
    """
    huge = "word " * 500_000

    with pytest.raises(ContextTooLargeError) as raised:
        _assemble(turn=Turn(content=huge), budget=10_000)

    assert raised.value.budget == 10_000
    assert raised.value.required > 10_000


def test_a_budget_smaller_than_region_a_fails_rather_than_trimming_it() -> None:
    """The degenerate case, and the sharpest form of the same rule."""
    with pytest.raises(ContextTooLargeError):
        _assemble(budget=10)


def test_nothing_is_assembled_when_the_floor_does_not_fit() -> None:
    """A failed assembly produces no partial context anybody could send by mistake."""
    with pytest.raises(ContextTooLargeError):
        _assemble(turn=Turn(content="x " * 200_000), budget=5_000)


def test_a_turn_over_the_byte_ceiling_is_refused_without_being_tokenised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A two-million-character CJK paste took 4.78 seconds to count (BLK-5). Six million
    bytes against eight per budgeted token is refused on its length alone, and the refusal
    is the same typed error the exact count raises."""

    def untokenised(*_: object, **__: object) -> int:
        raise AssertionError("an over-ceiling turn was tokenised")

    monkeypatch.setattr("eulen.inference.context._tokens", untokenised)
    content = "汉字测试文本" * (2_000_000 // 6)

    with pytest.raises(ContextTooLargeError) as refused:
        ensure_floor_fits(language=Language.EN, turn=Turn(content=content), budget=BUDGET)

    size = len(content.encode("utf-8"))
    assert refused.value.required == -(-size // BYTES_PER_TOKEN_CEILING) > BUDGET
    assert refused.value.budget == BUDGET


def test_the_byte_ceiling_is_inert_for_ascii_below_the_schema_ceiling() -> None:
    """ASCII is one byte a character, so every message `MAX_MESSAGE_CHARACTERS` admits sits
    under the ceiling and only the exact count can refuse it."""
    assert MAX_MESSAGE_CHARACTERS < BUDGET * BYTES_PER_TOKEN_CEILING
    near = "word " * (MAX_MESSAGE_CHARACTERS // 5)
    with pytest.raises(ContextTooLargeError) as refused:
        ensure_floor_fits(language=Language.EN, turn=Turn(content=near), budget=BUDGET)
    assert refused.value.required != -(-len(near) // BYTES_PER_TOKEN_CEILING)


def test_the_byte_ceiling_admits_natural_text_that_fits() -> None:
    """Arabic and English at their real density pass the ceiling and are counted exactly."""
    for content in ("التمثيل الضوئي عملية حيوية " * 2_000, "photosynthesis in plants " * 2_000):
        assert ensure_floor_fits(language=Language.EN, turn=Turn(content=content), budget=BUDGET)


def test_the_byte_ceiling_tolerates_a_lone_surrogate() -> None:
    """A JSON body can decode to a lone surrogate; measuring it must not raise."""
    assert ensure_floor_fits(language=Language.EN, turn=Turn(content="a\ud800b"), budget=BUDGET)


# --------------------------------------------------------------- the three regions ---


def test_the_regions_appear_in_the_order_the_architecture_fixes() -> None:
    """§8.2: region A, region C, then region B, then the current turn.

    Region B sits **after** the stable prefix rather than inside the system prompt, which is
    the whole of §32.29: putting per-turn content before the shared content would destroy
    prefix-cache reuse on every single turn.

    **And the snapshot sits behind the history rather than in front of it**, which is the
    same rule applied one boundary down and is where it used to be applied wrongly. The
    snapshot carries §11.5's ranked memory, which is a per-message selection, so on a
    student with a memory store it changes on essentially every turn — measured over the
    memory gold set, region B was byte-identical between consecutive turns in 0 of 144
    pairs at both store sizes. Emitting it in front of the conversation therefore cut the
    cache at the same place the passages once did, behind the longest-lived content there
    is. The history is append-only and the snapshot is not, so the history goes first.
    """
    assembled = _assemble(
        profile=Profile(display_name="Layla"),
        memories=("prefers worked examples",),
        history_messages=(Message.user("earlier"), Message.assistant("earlier answer")),
    )

    roles = [message.role for message in assembled.messages]
    assert roles[0] is WireRole.SYSTEM
    # Region C first, in its own order, and byte-identical to what it was last turn.
    assert assembled.messages[1].content == "earlier"
    assert assembled.messages[2].content == "earlier answer"
    # Only then the snapshot, which is the block that changes.
    assert CONTEXT_OPEN in assembled.messages[3].content
    assert CONTEXT_CLOSE in assembled.messages[3].content
    assert roles[3] is WireRole.USER
    assert assembled.messages[-1].content == "what is mitosis?"


def test_every_block_is_emitted_in_the_order_the_architecture_fixes() -> None:
    """§8.2.1 and §32.93's decided emission order, pinned as one fact: region A → region C
    history → B1 snapshot → the turn's instant → B2 passages → the question.

    Each neighbouring pair is asserted somewhere near here on its own; this is the whole
    order at once, because that is the thing the module's documentation used to contradict
    and the thing §32.29's cache rule turns on. Everything byte-stable for a given student
    goes first, and everything that changes from one turn to the next goes behind the
    history — the snapshot among them, which is not byte-stable once a student has a memory.
    """
    moment = Moment(at=datetime(2026, 10, 16, 11, 37, tzinfo=UTC), timezone_name="Asia/Amman")
    assembled = _assemble(
        profile=Profile(display_name="Layla"),
        memories=("prefers worked examples",),
        history_messages=(Message.user("earlier"), Message.assistant("earlier answer")),
        grounding=_passages(2),
        passage_count=2,
        moment=moment,
    )

    contents = [message.content for message in assembled.messages]
    at_history = contents.index("earlier")
    at_snapshot = next(index for index, text in enumerate(contents) if CONTEXT_OPEN in text)
    at_instant = next(index for index, text in enumerate(contents) if CLOCK_OPEN in text)
    at_passages = next(index for index, text in enumerate(contents) if "[retrieved]" in text)
    at_question = len(contents) - 1

    assert assembled.messages[0].role is WireRole.SYSTEM
    assert contents[at_question] == "what is mitosis?"
    assert 0 < at_history < at_snapshot < at_instant < at_passages < at_question, (
        f"emission order is wrong: {contents!r}"
    )


def test_the_turns_instant_is_emitted_after_the_history_and_before_the_question() -> None:
    """§14.2's clock, placed so it costs the prefix cache nothing and reads clearly.

    Behind the history for the reason the snapshot is: it changes on every turn, and a fact
    that changes cannot sit in front of one that does not. **In front of the passages** so
    that §8.2.1's measured property survives untouched — B2 is what has to be adjacent to
    the question it was retrieved to answer, and nothing was measured about what may follow
    it.
    """
    moment = Moment(at=datetime(2026, 10, 16, 11, 37, tzinfo=UTC), timezone_name="Asia/Amman")
    assembled = _assemble(history_messages=(Message.user("earlier"),), moment=moment)

    contents = [message.content for message in assembled.messages]
    assert contents[1] == "earlier"
    assert CLOCK_OPEN in contents[2]
    # 11:37 UTC is 14:37 in Amman, and the zone is named so the arithmetic is checkable.
    assert "16 Friday October 2026, 14:37 (Asia/Amman, UTC+03:00)." in contents[2]
    assert contents[-1] == "what is mitosis?"


def test_a_student_with_no_timezone_set_is_told_utc_rather_than_a_local_time() -> None:
    """`users.timezone` null means "no preference set", never "assume UTC" (§14.2).

    The line therefore says `UTC` out loud rather than presenting UTC as the student's own
    local time — the same honesty §10.11 requires of a capability that was not checked, at
    the scale of one fact.
    """
    moment = Moment(at=datetime(2026, 10, 16, 11, 37, tzinfo=UTC))
    assembled = _assemble(moment=moment)

    assert "(UTC, UTC+00:00)." in assembled.messages[-2].content


def test_no_clock_is_emitted_where_the_caller_has_no_account_behind_it() -> None:
    """The evaluation harnesses run turns without one, and absence is not an error.

    A clock line for an unknown student would be Eulen inventing a fact, and refusing to
    assemble without one would break every harness that runs the production path.
    """
    assembled = _assemble(moment=None)

    assert not any(CLOCK_OPEN in message.content for message in assembled.messages)


def test_the_clock_line_is_english_and_reads_nothing_from_the_process_locale() -> None:
    """Model-visible text is English — §22.1 governs only what a *student* reads — and a
    prompt must not render two ways depending on where the process happened to run.

    `strftime('%A %B')` reads the process locale, so a worker started under a German or an
    Arabic one would put those names in front of the model and would cost the provider's
    prefix cache a miss on every deployment that differed. `_utc_offset` already refuses
    `strftime('%z')` for exactly that reason and writes the offset out; the weekday and the
    month follow it. The subclass below makes that check deterministic — it fails wherever
    the line consults `strftime`, whatever locale the host has.
    """

    class _ReadsNoLocale(datetime):
        def strftime(self, fmt: str) -> str:
            raise AssertionError(f"the clock line read the process locale: strftime({fmt!r})")

    moment = Moment(at=datetime(2026, 10, 16, 11, 37, tzinfo=UTC), timezone_name="Asia/Amman")
    blind = Moment(at=_ReadsNoLocale(2026, 10, 16, 11, 37, tzinfo=UTC), timezone_name="Asia/Amman")

    assert clock_message(blind).content == clock_message(moment).content
    assert "16 Friday October 2026, 14:37 (Asia/Amman, UTC+03:00)." in clock_message(moment).content


def test_a_compaction_summary_leads_the_history_it_stands_in_for() -> None:
    """§8.6: the summary replaces the spans it covers, and leads what survives verbatim.

    It leads because it describes what came before, and it is labelled `COMPACTED_HISTORY`
    rather than passed off as verbatim history so the model does not quote it back as though
    the student had said those words.
    """
    assembled = _assemble(
        history_messages=(Message.user("the exchange still visible"),),
        summary="working on buffer capacity; wants worked examples",
    )

    assert assembled.messages[1].content.startswith(COMPACTED_HISTORY)
    assert "buffer capacity" in assembled.messages[1].content
    assert assembled.messages[2].content == "the exchange still visible"


def test_no_skill_list_rides_the_answers_prompt() -> None:
    """§15.6, §32.112: which skills a turn follows is the router's choice, made before assembly.
    The answer's own prompt carries the chosen skills' instructions inside the turn and no list
    of skills anywhere — region A is followed directly by the student's own context."""
    assembled = _assemble(profile=Profile(display_name="Layla"))

    assert [message.role for message in assembled.messages] == [
        WireRole.SYSTEM,
        WireRole.USER,
        WireRole.USER,
    ]
    assert all(skills.MENU not in message.content for message in assembled.messages)


def test_a_skill_folded_into_the_turn_is_never_evicted_even_under_a_tight_budget() -> None:
    """A skill's instruction is part of the current turn (§15.2), and the current turn is §8.4's
    floor: a budget that leaves room for nothing else still carries it whole."""
    folded = skills.fold((skills.get("apa"),), "what is mitosis?")
    floor = _assemble(turn=Turn(content=folded))

    assembled = _assemble(
        turn=Turn(content=folded),
        profile=Profile(display_name="Layla"),
        history_messages=_long_history(40),
        budget=floor.estimated_tokens,
    )

    assert assembled.messages[-1].content == folded


def test_region_b_is_absent_for_a_student_eulen_knows_nothing_about() -> None:
    """An empty region B would be framing around no content, paid for on every turn."""
    assembled = _assemble()

    assert len(assembled.messages) == 2
    assert region_b(Profile(), ()) is None


def test_region_b_is_byte_identical_when_its_inputs_are() -> None:
    """§8.2's cache property: unchanged inputs must produce unchanged bytes.

    Asserted through the hash the generation row stores, because that is the artifact an
    investigation actually compares — a prefix-cache regression shows up as this value
    changing between consecutive turns of one thread.
    """
    first = _assemble(profile=Profile(audience=Audience(major="Engineering")), memories=("a", "b"))
    second = _assemble(profile=Profile(audience=Audience(major="Engineering")), memories=("a", "b"))

    assert first.context_hash == second.context_hash

    changed = _assemble(
        profile=Profile(audience=Audience(major="Engineering")), memories=("a", "c")
    )
    assert changed.context_hash != first.context_hash


def test_what_the_conversation_is_about_comes_after_who_they_are() -> None:
    """The course changes per conversation and the rest of the profile does not, so it comes
    after the rest, and a conversation about no course has no line for it."""
    audience = Audience(university="JUST")
    about = Profile(
        audience=audience,
        course=("This conversation is about the course Physics 1 (PHY 101), JUST.",),
        mentioned=("Calculus I (MTH 101)",),
        grading="At JUST, a course is passed at 50 out of 100.",
        exams="Exams they have coming up.",
    )

    assert about.lines() == (
        "They are at JUST.",
        "This conversation is about the course Physics 1 (PHY 101), JUST.",
        "Their message names a course of theirs: Calculus I (MTH 101).",
        "At JUST, a course is passed at 50 out of 100.",
        "Exams they have coming up.",
    )
    assert Profile(audience=audience).lines() == ("They are at JUST.",)


def test_guidance_sits_directly_before_the_question_and_only_where_given() -> None:
    """What the model reads last before the question is how to answer this kind of it. It varies by
    message, so it sits behind everything a prefix cache could reuse, and region B's own digest
    does not move with it."""
    plain = _assemble(
        profile=Profile(display_name="Layla"), grounding=_passages(3), passage_count=3
    )
    guided = _assemble(
        profile=Profile(display_name="Layla"),
        grounding=_passages(3),
        passage_count=3,
        guidance="[how to help them with this message]",
    )

    assert guided.messages[-2].content == "[how to help them with this message]"
    assert guided.messages[:-2] + guided.messages[-1:] == plain.messages
    assert guided.context_hash == plain.context_hash


def test_the_profile_renders_in_a_fixed_order() -> None:
    """A stable order is what makes an unchanged profile produce unchanged bytes."""
    profile = Profile(
        display_name="Layla",
        audience=Audience(role=Role.STUDENT, university="JUST", major="Engineering"),
    )

    first = region_b(profile, ())
    second = region_b(profile, ())
    assert first is not None and second is not None
    assert first.content == second.content


# --------------------------------------------------------------------- truncation ---


def test_history_is_evicted_oldest_first() -> None:
    """§8.4 priority 6: what survives is the newest suffix, in order, and the rest is dropped.

    The suffix is asserted rather than only its length, because "history kept" would also be
    true of a budget that kept the *oldest* messages or kept them out of order.
    """
    messages = _long_history(400)
    budget = count_text(system_prompt(Language.EN)) + 4_000

    assembled = _assemble(history_messages=messages, budget=budget)

    kept = [message.content for message in assembled.messages[1:-1]]
    assert kept, "some history should survive"
    assert kept == [message.content for message in messages[-len(kept) :]]
    assert kept[-1] == messages[-1].content, "the newest message is kept"
    assert assembled.dropped_history_messages > 0


def test_eviction_keeps_what_fits_rather_than_a_fixed_tail() -> None:
    """The word-for-word tail is compaction's, and it is not a floor eviction can honour.

    `VERBATIM_TAIL` is what `chat/compaction.py` keeps out of the summary; by the time
    `_fit_history` runs those are ordinary messages competing for the budget like any other.
    A budget with room for one message therefore keeps one — the alternative, forcing six in,
    would admit tokens the budget cannot pay for, which is the overrun §8.4 exists to prevent.
    """
    messages = _long_history(400)
    fixed = _assemble(history_messages=(), budget=BUDGET).estimated_tokens
    newest = _assemble(history_messages=messages[-1:], budget=BUDGET).estimated_tokens - fixed
    second = (
        _assemble(history_messages=messages[-2:], budget=BUDGET).estimated_tokens - fixed - newest
    )

    assembled = _assemble(history_messages=messages, budget=fixed + newest + second // 2)

    kept = [message.content for message in assembled.messages[1:-1]]
    assert kept == [messages[-1].content]
    assert len(kept) < VERBATIM_TAIL
    assert assembled.dropped_history_messages == len(messages) - 1
    assert assembled.estimated_tokens == count_messages(
        serialise(assembled.messages, attachment_byte_budget=1 << 62)
    )


def test_the_estimate_stays_exact_when_the_turn_instant_does_not_fit() -> None:
    """The instant is reserved before anything evictable and dropped only where it alone no
    longer fits; the running total must not keep charging for a block that was dropped."""
    moment = Moment(at=datetime(2026, 10, 23, 9, 30, tzinfo=UTC))
    without = _assemble(budget=BUDGET)
    with_instant = _assemble(moment=moment, budget=BUDGET)
    instant = with_instant.estimated_tokens - without.estimated_tokens

    assembled = _assemble(moment=moment, budget=with_instant.estimated_tokens - 1)

    assert instant > 0
    assert assembled.estimated_tokens == without.estimated_tokens
    assert assembled.estimated_tokens == count_messages(
        serialise(assembled.messages, attachment_byte_budget=1 << 62)
    )
    assert all(message.content != clock_message(moment).content for message in assembled.messages)


def test_earlier_words_sit_behind_the_history_and_ahead_of_the_passages() -> None:
    """They change with every question, so nothing cacheable may sit behind them."""
    history = _long_history(4)

    assembled = _assemble(
        history_messages=history,
        recalled="earlier words",
        grounding=lambda count: "passages",
        passage_count=1,
    )

    contents = [message.content for message in assembled.messages]
    assert contents.index(history[-1].content) < contents.index("earlier words")
    assert contents.index("earlier words") < contents.index("passages") == len(contents) - 2
    assert assembled.estimated_tokens == count_messages(
        serialise(assembled.messages, attachment_byte_budget=1 << 62)
    )


def test_earlier_words_are_whole_or_absent() -> None:
    without = _assemble(budget=BUDGET)
    recalled = "earlier words " * 200

    assembled = _assemble(recalled=recalled, budget=without.estimated_tokens + 50)

    assert all("earlier words" not in message.content for message in assembled.messages)
    assert assembled.estimated_tokens == without.estimated_tokens


def test_what_was_dropped_is_recorded() -> None:
    """§8.4: "what was dropped is recorded on the generation row".

    Counted rather than blobbed, because a quality investigation asks *which* — history
    outgrowing the budget and memory hitting its cap are different findings.
    """
    assembled = _assemble(
        history_messages=_long_history(400),
        budget=count_text(system_prompt(Language.EN)) + 3_000,
    )

    assert assembled.dropped_history_messages > 0
    assert assembled.dropped_memories == 0


def test_memory_beyond_the_cap_never_reaches_the_assembler() -> None:
    """§11.5: the cap is a property of the selection, not of the budget running out.

    The assembler trims only where region B genuinely will not fit; the top-k selection
    happens in the memory layer, which is why a turn's memory costs the same whether the
    student holds thirty facts or the ceiling's two hundred. The cap is B6's decision
    (`eval/launch/memory_parameters.json`, `decisions.cap`).
    """
    assert MEMORY_TOP_K == 20

    assembled = _assemble(memories=tuple(f"fact {i}" for i in range(MEMORY_TOP_K)))

    for index in range(MEMORY_TOP_K):
        assert f"fact {index}" in assembled.messages[1].content


def test_the_estimate_counts_every_message_it_assembled() -> None:
    assembled = _assemble(
        profile=Profile(display_name="Layla"),
        history_messages=(Message.user("earlier"),),
    )

    assert assembled.estimated_tokens > 0
    assert assembled.estimated_tokens >= count_text(system_prompt(Language.EN))


def _serialised_cost(assembled: Assembly) -> int:
    """What the payload it returned actually costs the provider's prompt.

    Serialised with the same effectively-unbounded attachment budget the assembler counts
    with (§9.3's byte budget is the wire layer's own guard), so the two describe one payload.
    """
    return count_messages(serialise(assembled.messages, attachment_byte_budget=1 << 62))


ESTIMATE_CASES: tuple[tuple[str, dict[str, object]], ...] = (
    ("a bare first turn", {}),
    ("a profile and a memory", {"profile": Profile(display_name="Layla"), "memories": ("fact",)}),
    (
        "a turn following a skill",
        {"turn": Turn(content=skills.fold((skills.get("ieee"),), "what is mitosis?"))},
    ),
    ("the turn's instant", {"moment": Moment(at=datetime(2026, 10, 23, 9, 30, tzinfo=UTC))}),
    (
        "a shared thread",
        {
            "situation": Situation(
                group="Cell Biology", asker="Layla", participants=(Participant("Layla", "owner"),)
            )
        },
    ),
    ("a compaction summary", {"summary": "notes about earlier turns"}),
)


@pytest.mark.parametrize(
    ("label", "overrides"), ESTIMATE_CASES, ids=[case[0] for case in ESTIMATE_CASES]
)
def test_the_estimate_is_exactly_what_the_assembly_costs(
    label: str, overrides: dict[str, object]
) -> None:
    """`estimated_tokens` is the running total, not a second pass over the result.

    Re-serialising the assembled list on the turn's hottest path would only reproduce the
    same number — so the number has to *be* that number, on every shape the assembler
    produces: with a skill, clocked, shared, compacted. A discrepancy is a budget that either
    overruns (the estimate ran low) or evicts real context to hold nothing (it ran high).
    """
    assembled = _assemble(**overrides)

    assert assembled.estimated_tokens == _serialised_cost(assembled), label


def test_the_estimate_stays_exact_when_history_is_evicted() -> None:
    """The eviction path charges in a different context from the count, so it is where the
    two could drift — and where the drift would be invisible, because a truncated turn is
    already a turn somebody has to explain."""
    turn = Turn(content="what is mitosis?")
    floor = ensure_floor_fits(language=Language.EN, turn=turn, budget=BUDGET)

    partly = _assemble(turn=turn, history_messages=_long_history(400), budget=floor + 4_000)
    wholly = _assemble(turn=turn, history_messages=(Message.user("m " * 5_000),), budget=floor)

    assert partly.dropped_history_messages > 0
    assert partly.estimated_tokens == _serialised_cost(partly)
    assert wholly.dropped_history_messages == 1
    assert wholly.estimated_tokens == floor == _serialised_cost(wholly)


# ------------------------------------------- one attachment, one charge, one payload ---


def _notes() -> Attachment:
    return Attachment(
        id="att-notes", label="lecture-notes.pdf", text="extracted course notes. " * 200
    )


def test_an_attachment_shared_across_a_fork_is_charged_once() -> None:
    """A fork shares its parent's messages, so one file can sit on several of them.

    `serialise` sends the payload at the newest occurrence and a placeholder on every earlier
    copy, so a budget that charged each copy would reserve several times what the turn sends
    — and evict real conversation to hold text it never carried. At twice the payload's cost,
    charging per copy would fit two messages; charging the payload once fits all eight.
    """
    notes = _notes()
    messages = tuple(Message.user(f"question {index}", (notes,)) for index in range(8))
    current = Turn(content="so which enzyme catalyses this?", attachments=(notes,))
    floor = ensure_floor_fits(language=Language.EN, turn=current, budget=BUDGET)
    payload = count_message(
        serialise((Message.user("x", (notes,)),), attachment_byte_budget=1 << 62)[0]
    )

    assembled = _assemble(history_messages=messages, turn=current, budget=floor + 2 * payload)

    assert assembled.dropped_history_messages == 0, "every copy fits at its placeholder cost"
    assert assembled.estimated_tokens == _serialised_cost(assembled)
    assert assembled.estimated_tokens <= floor + 2 * payload


def test_a_shared_attachment_costs_the_same_as_an_unshared_one() -> None:
    """The charge follows the *payload*, not the number of messages naming it.

    Eight messages pointing at one file send what one message pointing at it sends, plus
    seven placeholders — so at a budget that pays for the file twice, the shared thread keeps
    its whole history while a thread carrying eight distinct copies keeps far less.
    """
    contents = tuple(f"question {index}" for index in range(8))
    shared = _notes()
    floor = ensure_floor_fits(
        language=Language.EN, turn=Turn(content="what is mitosis?"), budget=BUDGET
    )
    payload = count_message(
        serialise((Message.user("x", (shared,)),), attachment_byte_budget=1 << 62)[0]
    )

    shared_assembly = _assemble(
        history_messages=tuple(Message.user(text, (shared,)) for text in contents),
        budget=floor + 2 * payload,
    )
    distinct_assembly = _assemble(
        history_messages=tuple(
            Message.user(text, (replace(shared, id=f"att-{index}"),))
            for index, text in enumerate(contents)
        ),
        budget=floor + 2 * payload,
    )

    assert shared_assembly.dropped_history_messages == 0
    assert distinct_assembly.dropped_history_messages >= len(contents) - 2
    for assembled in (shared_assembly, distinct_assembly):
        assert assembled.estimated_tokens == _serialised_cost(assembled)


# ----------------------------------------------------------------- deleted messages ---


def test_a_compaction_summary_leads_the_history_it_stands_for() -> None:
    """§8.6: the summary describes what came before whatever is still verbatim."""
    assembled = history((Message.user("recent"),), summary="notes about earlier turns")

    assert "notes about earlier turns" in assembled[0].content
    assert assembled[1].content == "recent"


# ------------------------------------------------ region B's second message (§8.4) ---


def _passages(count: int, *, words: int = 40) -> GroundingFn:
    """A renderer that produces `count` numbered passages, or `None` for none.

    The shape `chat/turn.py` passes: a callable over a passage *count*, so priority-4
    truncation is "ask for one fewer" rather than "cut a string" — which is what keeps a
    trimmed block a well-formed block rather than a delimiter with no closing.
    """

    def render(wanted: int) -> str | None:
        if wanted <= 0 and count == 0:
            return None
        body = "\n\n".join(
            f"({index + 1}) course material — Document {index}\n"
            + " ".join(f"passage-{index}-word-{word}" for word in range(words))
            for index in range(min(wanted, count))
        )
        return f"[retrieved]\n{body}\n[end]" if body else None

    return render


def test_a_grounded_assemblys_estimate_is_what_it_costs() -> None:
    """Priority 4 charges the rendered block it admitted, trimmed or not, and that charge is
    what the estimate is made of — asserted here rather than in the table above because the
    renderer lives in this section."""
    assembled = _assemble(grounding=_passages(3), passage_count=3)

    assert assembled.dropped_passages == 0
    assert assembled.estimated_tokens == _serialised_cost(assembled)


def test_retrieved_passages_are_emitted_after_the_student_snapshot() -> None:
    """The emission order is a cache decision (§32.29): the passages change on every
    grounded turn, and the snapshot is not the byte-stable half of region B either — it
    carries §11.5's per-message ranking and changes whenever a student with a memory says
    anything (§32.93). Both sit behind the history, and the passages go last of all so they
    stay adjacent to the question they were retrieved to answer."""
    assembled = _assemble(
        profile=Profile(display_name="Layla"),
        memories=("They are revising for finals.",),
        grounding=_passages(2),
        passage_count=2,
    )

    roles = [message.role for message in assembled.messages]
    snapshot = next(
        index for index, m in enumerate(assembled.messages) if CONTEXT_OPEN in m.content
    )
    block = next(index for index, m in enumerate(assembled.messages) if "[retrieved]" in m.content)

    assert roles[0] is WireRole.SYSTEM
    assert snapshot < block
    assert block < len(assembled.messages) - 1  # the current turn is still last


def test_retrieved_passages_are_emitted_after_the_history_they_would_invalidate() -> None:
    """§32.29's principle at the boundary the implementation used to miss.

    **The history is stable content.** It is append-only, so turn k+1's history is turn
    k's with two messages added — exactly the shape a prefix cache rewards. The passages
    change on every grounded turn, so emitting them in front of the history put
    per-turn-varying content before shared content, which is the one thing §32.29 exists to
    forbid.

    It was not a theoretical cost. Over 766 settled turns, grounded turns cached **9.6%**
    of their input against **34.6%** for ungrounded ones — the passages invalidated the
    whole conversation behind them, and they did it on exactly the turns whose history was
    longest (`eval/economics/REPORT.md`).
    """
    assembled = _assemble(
        profile=Profile(display_name="Layla"),
        history_messages=[
            Message.user("first question"),
            Message.assistant("first answer"),
            Message.user("second question"),
            Message.assistant("second answer"),
        ],
        grounding=_passages(2),
        passage_count=2,
    )

    contents = [message.content for message in assembled.messages]
    block = next(index for index, text in enumerate(contents) if "[retrieved]" in text)
    newest_history = max(index for index, text in enumerate(contents) if "second answer" in text)

    assert newest_history < block, "the passages must not sit in front of the history"
    assert block == len(contents) - 2, "and nothing but the question may follow them"


def test_a_first_turn_is_byte_identical_under_either_emission_order() -> None:
    """With no history there is nothing for the passages to sit in front of.

    This is what makes `eval/layout/`'s A/B interpretable. The two layouts differ only in
    where the passage block sits *relative to the history*, so a thread's first turn sends
    the same bytes either way — and any first-turn difference the experiment records is
    therefore upstream non-determinism (the router is a model call) rather than an effect of
    the layout. Asserting it here keeps that reading true if the emission order is ever
    touched again.
    """
    assembled = _assemble(
        profile=Profile(display_name="Layla"),
        history_messages=(),
        grounding=_passages(2),
        passage_count=2,
    )

    contents = [message.content for message in assembled.messages]
    block = next(index for index, text in enumerate(contents) if "[retrieved]" in text)

    # Nothing but the question follows the passages, and nothing between them and the
    # snapshot — which is exactly where the legacy order put them too.
    assert block == len(contents) - 2
    assert CONTEXT_OPEN in contents[block - 1]


def test_the_context_hash_still_describes_only_the_student_snapshot() -> None:
    """`generations.context_hash` exists to answer "was region B byte-identical to last
    turn's" for prefix-cache purposes — a digest that included per-turn passages could not
    answer it, so the passages are a separate message rather than a second section."""
    without = _assemble(profile=Profile(display_name="Layla"))
    with_passages = _assemble(
        profile=Profile(display_name="Layla"), grounding=_passages(3), passage_count=3
    )

    assert with_passages.context_hash == without.context_hash


def test_passages_are_trimmed_from_the_lowest_ranked_end_under_pressure() -> None:
    """§8.4 priority 4: "capped by rank, lowest first". The passages arrive ranked, so the
    one that earns its tokens least is the one at the bottom."""
    generous = _assemble(grounding=_passages(8), passage_count=8)
    cramped = _assemble(
        grounding=_passages(8), passage_count=8, budget=generous.estimated_tokens - 200
    )

    assert cramped.dropped_passages > 0
    assert "(1)" in "".join(m.content for m in cramped.messages)
    assert f"({8 - cramped.dropped_passages + 1})" not in "".join(
        m.content for m in cramped.messages
    )


def test_memory_gives_way_before_a_passage_does() -> None:
    """§8.4 ranks retrieved passages at 4 and memory at 5, so memory is what gives first.

    The fitting order is the priority order even though the emission order is not — two
    different questions, and this is the one §8.4 answers.

    The shortfall is deliberately *smaller* than memory's whole allocation. A larger one
    cannot distinguish the two priorities: if dropping every remembered fact still leaves
    the turn over budget, a passage has to go regardless of how the two are ranked, and a
    test using such a number would pass whatever the order was.
    """
    memories = tuple(f"They told Eulen fact number {index}." for index in range(MEMORY_TOP_K))
    generous = _assemble(memories=memories, grounding=_passages(4), passage_count=4)
    memory_only = _assemble(memories=memories)
    memory_cost = memory_only.estimated_tokens - _assemble().estimated_tokens

    cramped = _assemble(
        memories=memories,
        grounding=_passages(4),
        passage_count=4,
        budget=generous.estimated_tokens - memory_cost // 2,
    )

    assert cramped.dropped_memories > 0
    assert cramped.dropped_passages == 0


def test_a_passage_drops_only_once_memory_cannot_cover_the_shortfall() -> None:
    """And when one does, the room it frees goes back to memory (§8.4).

    A passage is large and a remembered fact is small, so dropping one passage frequently
    over-recovers — which is correct rather than wasteful: priority decides *what gives
    first*, not that the loser stays lost once there is room for it again. Pinned because
    the alternative reading, "memory dropped once stays dropped", would quietly cost a
    student their remembered context on every long grounded turn.
    """
    memories = tuple(f"They told Eulen fact number {index}." for index in range(MEMORY_TOP_K))
    generous = _assemble(memories=memories, grounding=_passages(4), passage_count=4)
    memory_only = _assemble(memories=memories)
    memory_cost = memory_only.estimated_tokens - _assemble().estimated_tokens

    cramped = _assemble(
        memories=memories,
        grounding=_passages(4),
        passage_count=4,
        budget=generous.estimated_tokens - memory_cost - 12,
    )

    assert cramped.dropped_passages == 1
    assert cramped.dropped_memories == 0
    assert cramped.estimated_tokens <= generous.estimated_tokens - memory_cost - 12


def test_the_profile_survives_a_budget_that_drops_every_passage() -> None:
    """Priority 3 is never dropped and is reserved before anything evictable competes for
    it — a student is recognised on a turn where everything else had to give."""
    profile = Profile(display_name="Layla", audience=Audience(university="University of Jordan"))
    reference = _assemble(profile=profile, grounding=_passages(8), passage_count=8)
    cramped = _assemble(
        profile=profile,
        grounding=_passages(8),
        passage_count=8,
        budget=reference.estimated_tokens - 900,
    )

    assert any(CONTEXT_OPEN in message.content for message in cramped.messages)
    assert _region_a_intact(cramped)


def test_a_capability_notice_survives_when_no_passage_can() -> None:
    """A turn that consulted every rung and found nothing still carries §10.11's notice —
    it is what stops `error` being answered as `empty`, it is a few dozen tokens, and
    dropping it would save nothing and cost the distinction."""
    notice = "[retrieved]\ncourse material: searched, and it had nothing.\n[end]"

    assembled = _assemble(grounding=lambda count: notice, passage_count=0)

    assert any(notice in message.content for message in assembled.messages)


def test_an_ungrounded_turn_adds_no_second_message() -> None:
    """No renderer at all is the ordinary conversational turn, and framing around no
    content would be paid for on every one of them."""
    assembled = _assemble(grounding=None)

    assert not any("[retrieved]" in message.content for message in assembled.messages)
    assert assembled.dropped_passages == 0


def test_a_renderer_that_returns_nothing_produces_no_message() -> None:
    """`None` from the renderer is "there is nothing to say", which is a real answer rather
    than an empty block."""
    assembled = _assemble(grounding=lambda count: None, passage_count=3)

    assert assembled.dropped_passages == 0
    assert len(assembled.messages) == 2  # region A and the current turn


def test_region_a_survives_a_grounded_turn_that_will_not_fit() -> None:
    """The safety-preservation property, with priority 4 in play: passages are evictable
    and the prefix is not, so a budget that cannot hold both keeps the prefix."""
    assembled = _assemble(
        grounding=_passages(8, words=400),
        passage_count=8,
        history_messages=_long_history(200),
        budget=3_000,
    )

    assert _region_a_intact(assembled)
    assert assembled.estimated_tokens <= 3_000


# ------------------------------------------------------ shared threads (§16.5.1) ---

_GROUP = Situation(
    group="Cell biology",
    participants=(
        Participant(label="Omar", role="owner", started_thread=True, asking=False),
        Participant(label="Lina", role="contributor", started_thread=False, asking=True),
        Participant(
            label="member 1 (no name set)", role="reader", started_thread=False, asking=False
        ),
    ),
    asker="Lina",
)


def _text(message: Message | None) -> str:
    assert message is not None
    return str(message.content)


def test_a_shared_region_b_names_the_group_its_people_and_who_is_asking() -> None:
    shown = _text(region_b(Profile(), (), _GROUP))

    assert shown.startswith(SHARED_OPEN)
    assert 'shared with the study group "Cell biology"' in shown
    assert "- Omar (owner; started this conversation)" in shown
    assert "- Lina (contributor; asking now)" in shown
    assert "- member 1 (no name set) (reader)" in shown
    assert shown.rstrip().endswith(SHARED_CLOSE)


def test_the_askers_profile_is_kept_private_to_them_in_a_shared_thread() -> None:
    """Used, not dropped — a better answer for knowing it — and fenced off from the
    conversation block with the instruction to keep it so."""
    shown = _text(
        region_b(Profile(audience=Audience(major="Pharmacy"), residence="Irbid"), (), _GROUP)
    )

    private = shown.index(PRIVATE_OPEN.format(name="Lina"))
    assert shown.index(SHARED_CLOSE) < private
    assert private < shown.index("They study Pharmacy.") < shown.index(PRIVACY_INSTRUCTION)
    assert shown.index(PRIVACY_INSTRUCTION) < shown.index(PRIVATE_CLOSE.format(name="Lina"))


def test_memory_never_reaches_a_shared_region_b() -> None:
    """What Eulen concluded about a student over time is not the group's, whatever a
    caller passes."""
    shown = _text(
        region_b(
            Profile(audience=Audience(major="Pharmacy")), ("Resitting organic chemistry",), _GROUP
        )
    )

    assert "Resitting organic chemistry" not in shown
    assert REMEMBERED not in shown


def test_a_large_group_is_summarised_rather_than_listed_without_bound() -> None:
    crowd = tuple(
        Participant(label=f"student {index}", role="reader", started_thread=False, asking=False)
        for index in range(MAX_LISTED_PARTICIPANTS + 3)
    )
    shown = _text(region_b(Profile(), (), Situation(group="Big", participants=crowd, asker="x")))

    assert f"- student {MAX_LISTED_PARTICIPANTS - 1} (reader)" in shown
    assert f"- student {MAX_LISTED_PARTICIPANTS} (reader)" not in shown
    assert "- and 3 more" in shown


def test_a_redirected_answer_is_said_once_in_either_kind_of_thread() -> None:
    """§7.9: without it, an answer cut off mid-sentence reads to the model as one it chose
    to end there."""
    private = _text(region_b(Profile(), (), Situation(redirected_by="The student")))
    shared = _text(region_b(Profile(), (), replace(_GROUP, redirected_by="Omar")))

    assert REDIRECTED.format(by="The student") in private
    assert private.count("stopped your previous answer") == 1
    assert REDIRECTED.format(by="Omar") in shared
    assert region_b(Profile(), (), Situation()) is None


def test_a_shared_region_b_is_byte_identical_when_its_inputs_are() -> None:
    assert region_b(Profile(audience=Audience(major="Pharmacy")), (), _GROUP) == region_b(
        Profile(audience=Audience(major="Pharmacy")), (), _GROUP
    )


def test_a_student_message_is_marked_with_its_author() -> None:
    assert attributed("And meiosis?", "Lina") == "[from Lina]\nAnd meiosis?"
