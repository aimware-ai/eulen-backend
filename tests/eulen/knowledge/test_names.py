"""No outside search is told who is asking (§10.9, §32.162).

The Privacy Policy says a search service receives the search words and never who the person is.
No account data is attached to a request, so what is guarded here is the words: a model writes
some of them after reading a conversation, and could put a name into them.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from config import Environment, load_settings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.tinybird import CostLedgerStream
from eulen.accounts.models import User
from eulen.agent.models import GroupRole, StudyGroup, StudyGroupMember
from eulen.chat.models import Message, MessageRole, Thread
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.knowledge import names, retrieval
from eulen.knowledge.models import CapabilityState, NotCheckedReason
from eulen.knowledge.names import Names, NamesWithheld, Person
from eulen.knowledge.runtime import build_knowledge_runtime
from eulen.knowledge.sources import (
    ALWAYS_CONSULTED,
    DescentBudget,
    SourceKind,
    SourceOutcome,
    SourceRegistry,
    SourceRequest,
)


def request(query: str, **overrides: Any) -> SourceRequest:
    base: dict[str, Any] = {
        "query": query,
        "language": "en",
        "embedding": None,
        "wanted": 8,
        "deadline_seconds": 5.0,
    }
    return SourceRequest(**(base | overrides))


def person(name: str | None, email: str = "s.ahmad@example.test") -> Person:
    return Person(id=uuid.UUID(int=7), name=name, email=email)


def without_names(came: SourceRequest, people: list[Person]) -> SourceRequest | None:
    return Names(people, came).without(came)


def asked(query: str, *names: str, **overrides: Any) -> str | None:
    """The question an outside source is asked, or `None` where it is not asked."""
    left = without_names(request(query, **overrides), [person(name) for name in names])
    return None if left is None else left.query


# ------------------------------------------------------------------------- the names ---


@pytest.mark.parametrize(
    ("name", "query", "left"),
    [
        ("Sara Ahmad", "exam plan for Sara Ahmad on mitosis", "exam plan for on mitosis"),
        ("Sara Ahmad", "SARA  AHMAD's notes on mitosis", "notes on mitosis"),
        ("Sara Ahmad", 'notes by "Sara Ahmad" on mitosis', "notes by on mitosis"),
        # Two words of a longer name, in its order, say who it is as surely as all of them.
        ("Sara Ahmad Al-Masri", "Sara Al-Masri mitosis", "mitosis"),
        ("Sara Ahmad Al-Masri", "Sara Al Masri mitosis", "mitosis"),
        ("Jan van der Berg", "thesis of Jan van der Berg", "thesis of"),
        ("Sean O'Brien", "Sean O’Brien mitosis", "mitosis"),
        ("José Martín", "Jose Martin mitosis", "mitosis"),
        # A handle is nobody else's, and no word.
        ("moh_1999", "revision for @Moh_1999's optics", "revision for @'s optics"),
        ("sara7", "revision for sara7 on optics", "revision for on optics"),
        ("نور_7", "خطة مراجعة نور_7 في البصريات", "خطة مراجعة في البصريات"),
        # In another order, with others between, and run together.
        ("Sara Ahmad", "Ahmad Sara mitosis", "mitosis"),
        ("Sara Ahmad", "Ahmad, Sara: mitosis", ", : mitosis"),
        ("Sara Ahmad", "Sara M. Ahmad mitosis", ". mitosis"),
        ("Sara Ahmad", "notes Sara bint Ahmad", "notes"),
        ("Sara Ahmad", "Sara Khaled Ahmad mitosis", "Khaled mitosis"),
        ("Sara Ahmad", "Sara Khaled Yousef Ahmad mitosis", "Khaled Yousef mitosis"),
        ("سارة أحمد", "سارة خالد أحمد الانقسام", "خالد الانقسام"),
        ("Sara Ahmad", "Sara_Ahmad mitosis", "_ mitosis"),
        ("Sara Ahmad", "SaraAhmad mitosis", "mitosis"),
        ("Sara Ahmad", "mitosis by @ahmadsara", "mitosis by @"),
        ("Sara A.", "mitosis notes, Sara A", "mitosis notes,"),
        # Arabic, with vowel marks, another hamza, and a letter joined to the front.
        ("سارة أحمد", "خطة دراسة لسارة احمد في الأحياء", "خطة دراسة في الأحياء"),
        ("سارة أحمد", "ملخص سَارَة أحْمَد للأحياء", "ملخص للأحياء"),
        ("عبد الرحمن المصري", "بحث عبدالرحمن المصري عن الخلية", "بحث عن الخلية"),
        # A last ى and ي are written for each other.
        ("ليلى حداد", "ملخص ليلي حداد للأحياء", "ملخص للأحياء"),
        ("ليلي حداد", "ملخص ليلى حداد للأحياء", "ملخص للأحياء"),
        ("مصطفى حداد", "ملخص مصطفي حداد للأحياء", "ملخص للأحياء"),
        ("سارة الزعبي", "ملخص سارة الزعبى للأحياء", "ملخص للأحياء"),
        # "على" is Ali with two more words of the name, after "bin", and after a word of the name
        # where no noun follows.
        ("علي حسن الزعبي", "ملخص على حسن الزعبي للأحياء", "ملخص للأحياء"),
        ("محمد علي حداد", "ملخص محمد على حداد للأحياء", "ملخص للأحياء"),
        ("علي حسن", "ملخص حسن بن على للأحياء", "ملخص للأحياء"),
        ("على حداد", "ملخص علي حداد للأحياء", "ملخص للأحياء"),
        ("محمد علي", "الانقسام، محمد على", "الانقسام،"),
        ("سارة علي", "خطة سارة على في الأحياء", "خطة في الأحياء"),
        # And where the account writes it so, in the account's order.
        ("محمد على", "ملخص محمد على للأحياء", "ملخص للأحياء"),
        ("محمد على", "ملخص لمحمد على للأحياء", "ملخص للأحياء"),
        ("محمد على", "ملخص محمد بن على للأحياء", "ملخص للأحياء"),
        ("على حسن", "ملخص على حسن للأحياء", "ملخص للأحياء"),
        ("على حسن الزعبي", "ملخص على الزعبي للأحياء", "ملخص للأحياء"),
        ("على المصري", "ملخص على مصري للأحياء", "ملخص للأحياء"),
        ("على زعبي", "ملخص على الزعبي للأحياء", "ملخص للأحياء"),
        ("محمد الزعبي على", "ملخص زعبي على للأحياء", "ملخص للأحياء"),
        ("سارة حتى", "ملخص سارة حتى للأحياء", "ملخص للأحياء"),
    ],
)
def test_a_name_a_model_wrote_is_taken_out(name: str, query: str, left: str) -> None:
    assert asked(query, name, typed="what is mitosis?") == left


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("Sara Ahmad", "تلخيص سارة أحمد mitosis"),
        ("سارة أحمد", "Sarah Ahmed mitosis"),
        ("عبد الله حسن", "Abdullah Hassan mitosis"),
        ("Abdul Rahman Al-Zoubi", "عبد الرحمن الزعبي mitosis"),
        ("Sara Ahmad", "ملخص لسارة أحمد mitosis"),
        ("سارة أحمد", "Ahmad, Sarah mitosis"),
        ("Mohammad Khaled", "Muhammed Khalid mitosis"),
        ("يوسف العمري", "Yousef Al-Omari mitosis"),
        # With and without the article.
        ("Sara Zoubi", "سارة الزعبي mitosis"),
        ("سارة الزعبي", "Sara Zoubi mitosis"),
    ],
)
def test_a_name_spelled_another_way_or_in_the_other_script_is_taken_out(
    name: str, query: str
) -> None:
    left = asked(query, name, typed="what is mitosis?")

    assert left is not None
    assert left.removeprefix("تلخيص").removeprefix("ملخص").strip(", ") == "mitosis"


@pytest.mark.parametrize(
    ("name", "query"),
    [
        # One word of a longer name is as likely another person, or an ordinary word.
        ("Omar Haddad", "Omar Khayyam quatrains"),
        ("Islam Mansour", "Islam and banking"),
        ("Jan van der Berg", "van der Waals forces"),
        ("عبد الرحمن المصري", "تفسير سورة الرحمن"),
        ("محمد علي", "نزول الوحي على محمد"),
        ("عمر علي", "أثر العمر على الذاكرة"),
        ("هدى صالح", "ما معنى هذا السؤال"),
        ("لينا صالح", "لأن السؤال صعب"),
        ("علي العمري", "بناء على المعايير"),
        ("سارة أحمد", "سارة وأحمد في القصة"),
        ("علي حسن", "يعتمد على حسن الإدارة"),
        ("علي حسن", "التدريب وعلى حسن التنظيم"),
        ("علي عمر", "أثر التدخين على عمر الإنسان"),
        ("علي كامل", "ينتشر على كامل الجسم"),
        ("علي زيادة", "تعمل على زيادة الإنتاج"),
        ("علي قطر", "العقوبات على قطر"),
        ("علي رضا", "أثر السعر على رضا العملاء"),
        ("عمر علي", "يعتمد عمر الإنسان على؟"),
        ("عمر علي", "يعتمد العمر على ____ و عمر على ..."),
        ("محمد علي", "رد محمد على «النص» ثم محمد على هذا"),
        ("محمد علي", "اتفق محمد على أن يكتب"),
        ("محمد على", "نزول الوحي على محمد"),
        ("علي أ.", "يعتمد الناتج على أ"),
        ("علي المصري", "أثر النيل على المصري القديم"),
        ("محمد علي", "نزول الوحي على محمد"),
        ("محمد علي", "أثر محمد على العرب"),
        ("Ali Hassan", "يعتمد على حسن الإدارة"),
        ("Ali Masri", "العادات المـصريـة عـلى مر العصور"),
        ("سارة حتي", "سارة حتى الفصل الثالث"),
        ("Mona Khalil", "من خلال التجربة"),
        ("Ali Awad", "على الأداء الأكاديمي"),
        ("Sara Ahmad", "Sara met her old friend Ahmad"),
        # So is a whole name of one word, and removing it would ruin a search about the subject.
        ("Islam", "Islam and banking"),
        ("Hope", "hope in Emily Dickinson"),
        ("نور", "انكسار نور الشمس"),
        ("عبد الرحمن", "سياسة عبد الرحمن الداخل"),
        # Inside another word it is another word.
        ("sara7", "sara77 and xsara7"),
        ("Sara Ahmad", "Saraswati Ahmadabad"),
        # Alike in sound and not the name.
        ("Rana Salem", "Iran Islam"),
        ("Nour Hasan", "near houses"),
        # Nothing that can be told apart from ordinary text.
        ("A", "vitamin A deficiency"),
        ("🌸", "flowers 🌸"),
        ("1984", "themes of 1984"),
    ],
)
def test_other_words_are_left_alone(name: str, query: str) -> None:
    assert asked(query, name, typed="") == query


def test_what_the_person_typed_themselves_stays() -> None:
    """A student named like an author must still be able to ask about them."""
    typed = "What did Omar Khayyam write?"

    assert asked(typed, "Omar Khayyam", typed=typed) == typed
    assert (
        asked("Omar Khayyam Rubaiyat", "Omar Khayyam", typed="who was omar khayyam")
        == "Omar Khayyam Rubaiyat"
    )
    # Typed in one script and searched for in the other.
    assert (
        asked("Omar Khayyam Rubaiyat", "Omar Khayyam", typed="اشرح لي قصائد لعمر الخيام")
        == "Omar Khayyam Rubaiyat"
    )
    # Only the word they typed: the rest of the name came from somewhere else.
    assert (
        asked("Omar Khayyam poetry", "Omar Khayyam", typed="Khayyam's poetry") == "Khayyam poetry"
    )


@pytest.mark.parametrize(
    ("name", "typed", "hint", "left"),
    [
        ("Mohammad Ali", "من هو محمد على باشا؟", "Muhammad Ali Pasha Egypt", None),
        ("محمد علي", "من هو محمد على باشا؟", "محمد علي باشا مصر", None),
        ("Ali Haddad", "من هو على حداد؟", "Ali Haddad biography", None),
        ("علي حسن", "اشرح صلح الحسن بن على", "Hasan ibn Ali treaty", "Hasan Ali treaty"),
        ("حسن علي", "اشرح صلح الحسن بن على", "Hasan ibn Ali treaty", "Hasan Ali treaty"),
        # In most messages it is the word "on".
        ("علي حداد", "أثر الحرارة على الخلية", "ملخص علي حداد", "ملخص"),
        ("Ali Haddad", "أثر الحرارة على الخلية", "notes of Ali Haddad", "notes of"),
    ],
)
def test_on_is_ali_typed_beside_another_word_of_the_name(
    name: str, typed: str, hint: str, left: str | None
) -> None:
    assert asked(hint, name, typed=typed) == (left or hint)


def test_the_course_and_the_university_a_question_is_about_are_never_changed() -> None:
    left = without_names(
        request(
            "Hussein Talal University admission",
            typed="how do I apply?",
            place="Al-Hussein Bin Talal University Hussein Talal",
            about="Ibn Khaldun and history",
        ),
        [person("Hussein Talal"), person("Ibn Khaldun")],
    )

    assert left is not None
    assert left.query == "Hussein Talal University admission"
    assert left.place == "Al-Hussein Bin Talal University Hussein Talal"
    assert left.about == "Ibn Khaldun and history"


def test_addresses_and_identifiers_are_taken_out() -> None:
    who = person("Sara Ahmad", email="S.Ahmad@Example.test")

    left = without_names(
        request(f"mitosis s.ahmad@example.test {who.id} notes", typed="mitosis"), [who]
    )
    typed = without_names(
        request("who owns s.ahmad@example.test", typed="who owns s.ahmad@example.test"), [who]
    )
    encoded = without_names(request("mitosis s.ahmad%40example.test", typed="mitosis"), [who])

    assert left is not None and left.query == "mitosis notes"
    assert encoded is not None and encoded.query == "mitosis"
    assert typed is not None and typed.query == "who owns s.ahmad@example.test"


# --------------------------------------------------------- every part of the request ---


def test_every_model_written_part_is_read() -> None:
    """The topic and the English terms are the parts a model writes on an ordinary turn. The terms
    are joined into one search, so a name split over two of them is still a name."""
    typed = "اشرح لي الانقسام"
    left = without_names(
        request(
            typed,
            language="ar",
            typed=typed,
            hint="mitosis notes for Nour Haddad",
            translated_terms=("cell division", "Sara", "Ahmad", "mitosis"),
        ),
        [person("سارة أحمد"), person("Nour Haddad")],
    )

    assert left is not None
    assert left.query == typed
    assert left.hint == "mitosis notes for"
    assert left.in_english == "cell division mitosis"


def test_a_request_without_a_name_in_it_is_passed_on_as_it_came() -> None:
    came = request("mitosis  phases", typed="mitosis", hint=" cell ")

    assert without_names(came, [person("Sara Ahmad")]) is came
    assert without_names(came, []) is came


def test_a_question_that_was_only_a_name_is_asked_by_what_is_left() -> None:
    assert asked("Sara Ahmad", "Sara Ahmad", hint="mitosis") == "mitosis"
    assert asked("Sara Ahmad", "Sara Ahmad", translated_terms=("cell", "cycle")) == "cell cycle"
    # A course or a university alone would find pages about its name.
    assert asked('"Sara Ahmad"?', "Sara Ahmad", about="Biology 101", place="Yarmouk") is None


# ------------------------------------------------------------------ whose names, and when ---


@dataclass
class Outside:
    """An outside source, holding what it was asked."""

    kind: SourceKind = SourceKind.WEB_SEARCH
    asked: list[SourceRequest] = field(default_factory=list)

    def available(self) -> bool:
        return True

    async def search(self, request: SourceRequest) -> SourceOutcome:
        self.asked.append(request)
        return SourceOutcome(source=self.kind, rung=0, state=CapabilityState.EMPTY)


@dataclass(frozen=True)
class Group:
    """A shared thread: Sara asks in it, Omar wrote in it and left, Lina has not written."""

    asker: uuid.UUID
    thread: uuid.UUID


async def _account(database: Database, name: str) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.test", display_name=name)
        session.add(user)
        await session.flush()
        return user.id


@pytest.fixture
async def group(database: Database) -> Group:
    sara = await _account(database, "Sara Ahmad")
    omar = await _account(database, "Omar Haddad")
    lina = await _account(database, "Lina Nasser")
    async with database.session() as session:
        made = StudyGroup(owner_user_id=sara, name="Biology")
        session.add(made)
        await session.flush()
        session.add(StudyGroupMember(group_id=made.id, user_id=sara, role=GroupRole.OWNER))
        session.add(StudyGroupMember(group_id=made.id, user_id=lina, role=GroupRole.READER))
        thread = Thread(user_id=sara, shared_thread_id=made.id)
        session.add(thread)
        await session.flush()
        first = uuid.uuid4()
        session.add(
            Message(
                id=first,
                branch_root_id=first,
                thread_id=thread.id,
                author_user_id=omar,
                role=MessageRole.USER,
                content="hello",
                sequence=1,
            )
        )
        return Group(asker=sara, thread=thread.id)


ALL_THREE = "Sara Ahmad, Omar Haddad, Lina Nasser, Rami Saleh: mitosis"


async def _search(database: Database, **overrides: Any) -> tuple[SourceOutcome, Outside]:
    outside = Outside()
    outcome = await NamesWithheld(outside, database=database).search(
        request(ALL_THREE, typed="what is mitosis?", **overrides)
    )
    return outcome, outside


async def test_a_shared_thread_withholds_its_members_and_everyone_who_wrote_in_it(
    database: Database, group: Group
) -> None:
    _, outside = await _search(database, user_id=group.asker, thread_id=group.thread, shared=True)

    [came] = outside.asked
    assert came.query == ", , , Rami Saleh: mitosis"
    assert 0 < came.deadline_seconds <= 5.0


async def test_a_private_question_withholds_the_person_asking(
    database: Database, group: Group
) -> None:
    _, outside = await _search(database, user_id=group.asker)

    [came] = outside.asked
    assert came.query == ", Omar Haddad, Lina Nasser, Rami Saleh: mitosis"


async def test_a_shared_question_that_does_not_say_which_thread_is_not_asked(
    database: Database, group: Group
) -> None:
    """The members' names cannot be known, so nothing may leave."""
    outside = Outside()

    with pytest.raises(ValueError, match="thread"):
        await NamesWithheld(outside, database=database).search(
            request("mitosis", user_id=group.asker, shared=True)
        )

    assert outside.asked == []


async def test_a_search_with_nothing_left_to_ask_is_not_made(
    database: Database, group: Group
) -> None:
    outside = Outside()

    outcome = await NamesWithheld(outside, database=database).search(
        request("Sara Ahmad", user_id=group.asker)
    )

    assert outside.asked == []
    assert outcome.source is SourceKind.WEB_SEARCH
    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.NO_PROVIDER_SELECTED


async def test_neither_the_names_nor_the_words_are_logged(
    database: Database, group: Group, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger="eulen"):
        await _search(database, user_id=group.asker, thread_id=group.thread, shared=True)

    assert not any(word in caplog.text for word in ("Sara", "Haddad", "mitosis"))


# --------------------------------------------------------------------- no way around it ---


class Unreadable:
    """A database that cannot say whose names to withhold."""

    def session(self) -> Any:
        raise ConnectionError("no database")


async def test_nothing_is_asked_when_the_names_cannot_be_read() -> None:
    outside = Outside()
    registry = SourceRegistry(
        outside=lambda source: NamesWithheld(source, database=Unreadable())  # type: ignore[arg-type]
    )
    registry.register(outside)

    grounding = await retrieval.descend(
        registry,
        request=request("mitosis", user_id=uuid.uuid4()),
        budget=DescentBudget(rung_ceiling=5, seconds=5.0),
        eligible=None,
        top_k=8,
    )

    assert outside.asked == []
    [outcome] = grounding.consultation.outcomes
    assert outcome.state is CapabilityState.ERROR


async def test_a_lookup_that_uses_the_rungs_time_is_recorded_as_the_budget() -> None:
    class Hanging:
        def session(self) -> Any:
            return self

        async def __aenter__(self) -> None:
            await asyncio.sleep(60)

        async def __aexit__(self, *_: object) -> None: ...

    outside = Outside()

    outcome = await NamesWithheld(outside, database=Hanging()).search(  # type: ignore[arg-type]
        replace(request("mitosis", user_id=uuid.uuid4()), deadline_seconds=0.01)
    )

    assert outside.asked == []
    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.BUDGET_EXHAUSTED


async def test_the_names_are_read_once_for_all_the_sources_of_a_walk(
    database: Database, group: Group, monkeypatch: pytest.MonkeyPatch
) -> None:
    kinds = sorted(set(SourceKind) - ALWAYS_CONSULTED)
    outside = [Outside(kind) for kind in kinds]
    registry = SourceRegistry(outside=lambda source: NamesWithheld(source, database=database))
    for source in outside:
        registry.register(source)
    reads: list[object] = []
    session = database.session

    def counted() -> Any:
        reads.append(None)
        return session()

    monkeypatch.setattr(database, "session", counted)

    for _ in range(2):
        await retrieval.descend(
            registry,
            request=request(ALL_THREE, typed="mitosis", user_id=group.asker),
            budget=DescentBudget(rung_ceiling=5, seconds=5.0),
            eligible=None,
            top_k=8,
        )

    assert [len(source.asked) for source in outside] == [2] * len(kinds)
    assert len(reads) == 2


class Known:
    """Stands for the database: Sara asks."""

    def session(self) -> Any:
        return self

    async def __aenter__(self) -> Any:
        return self

    async def __aexit__(self, *_: object) -> None: ...

    async def execute(self, _: object) -> list[Any]:
        return [SimpleNamespace(id=uuid.uuid4(), display_name="Sara Ahmad", email="s@x.test")]


async def test_a_long_message_is_read_off_the_loop_and_within_the_rungs_time() -> None:
    """A message can hold two million characters, and its words are read to know which to keep."""

    typed = " ".join(f"word{number}" for number in range(200_000))
    outside, late = Outside(), 0.0

    async def watch() -> None:
        nonlocal late
        while True:
            before = asyncio.get_running_loop().time()
            await asyncio.sleep(0.01)
            late = max(late, asyncio.get_running_loop().time() - before - 0.01)

    watching = asyncio.create_task(watch())
    outcome = await NamesWithheld(outside, database=Known()).search(  # type: ignore[arg-type]
        request(
            typed, typed=typed, hint="for Sara Ahmad", user_id=uuid.uuid4(), deadline_seconds=0.3
        )
    )
    watching.cancel()

    assert outside.asked == []
    assert outcome.not_checked_reason is NotCheckedReason.BUDGET_EXHAUSTED
    assert late < 0.3


async def test_long_messages_hold_neither_the_shared_threads_nor_an_ordinary_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Uploads, storage and recall share the default threads, and reading cannot be stopped."""
    done = threading.Event()
    running = most = 0
    read = Names.without

    def without(self: Names, came: SourceRequest) -> SourceRequest | None:
        nonlocal running, most
        if came.typed == "mitosis":
            return read(self, came)
        running += 1
        most = max(most, running)
        done.wait(30)
        running -= 1
        return None

    # What another test left running there.
    await asyncio.get_running_loop().run_in_executor(names._LONG_READS, lambda: None)
    monkeypatch.setattr(Names, "without", without)
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))
    outside = Outside()
    source = NamesWithheld(outside, database=Known())  # type: ignore[arg-type]
    typed = "cell " * 200_000
    try:
        waiting = [
            asyncio.create_task(
                source.search(
                    request(typed, typed=typed, user_id=uuid.uuid4(), deadline_seconds=1.0)
                )
            )
            for _ in range(16)
        ]
        await asyncio.sleep(0.1)
        async with asyncio.timeout(0.8):
            assert await asyncio.to_thread(lambda: "stored") == "stored"
            await source.search(request("mitosis", typed="mitosis", user_id=uuid.uuid4()))
        outcomes = await asyncio.gather(*waiting)
    finally:
        done.set()

    assert [each.query for each in outside.asked] == ["mitosis"]
    assert {each.not_checked_reason for each in outcomes} == {NotCheckedReason.BUDGET_EXHAUSTED}
    assert most == 1


async def test_every_source_outside_eulen_is_behind_it_in_the_product() -> None:
    """The registry puts it there, so a source added later is behind it as well."""
    settings = load_settings(Environment.TEST).model_copy(
        update={"database_url": None, "redis_url": None}
    )
    database, redis = Database(settings), RedisConnection(settings)
    async with httpx2.AsyncClient() as client:
        metering = CreditService(
            settings,
            BucketEngine(redis),
            CostLedgerStream(client, api_url=None, token=None, datasource="unused"),
            database=database,
            overage_purchasable=False,
        )
        registry = build_knowledge_runtime(settings, database, redis, metering, client).registry

    guarded = {each.kind for each in registry.ordered() if isinstance(each.source, NamesWithheld)}
    assert guarded == set(SourceKind) - ALWAYS_CONSULTED == registry.kinds() - ALWAYS_CONSULTED
