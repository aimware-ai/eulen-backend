"""§32.45's generation pass — the accounting that decides what the evidence claims.

**The turn itself is not exercised here**: `generate` drives the real `TurnRunner` against
a real provider and a real corpus, which is what `OPERATIONS.md` has a founder run. What is
asserted is the part that is pure arithmetic and would be invisible if it were wrong — the
slice `take` reports as "the passages that reached region B".

That slice is the whole evidential claim of the file. Reporting one passage too many would
credit the judge with material the model never saw, and `context_precision` would score a
retrieval that did not happen.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from config.base import AppSettings
from eulen.knowledge import passages, retrieval
from eulen.knowledge.models import CapabilityState, CorpusChunkEmbedding, NotCheckedReason
from eulen.knowledge.routing import RoutingDecision
from eulen.knowledge.sources import Consultation, SourceKind, SourceOutcome
from eulen.memory.service import Lexing
from tests.tools.product_path import Provider, harness_settings, recorded_route
from tools import gold_answers
from tools.evaluation import gold as gold_set
from tools.evaluation import tier1
from tools.evaluation.gold import GoldPair
from tools.relevance_floor_eval import load_vectors, vectors_path

QWEN = "Qwen/Qwen3-Embedding-0.6B"
"""The product's embedding model (§11.5, B6), and the one the gold set records vectors for."""


@dataclass(frozen=True)
class _Passage:
    text: str
    document_title: str = "A study"
    disclosure: str = "a peer-reviewed paper"
    page: int | None = None
    retracted: bool = False


def _shown(index: int, text: str) -> str:
    """How `take` records a default `_Passage`: as region B shows it."""
    return f"({index}) a peer-reviewed paper — A study\n{text}"


@dataclass(frozen=True)
class _Grounding:
    needed: bool
    passages: tuple[_Passage, ...]


@dataclass(frozen=True)
class _Assembly:
    dropped_passages: int


def _runner() -> gold_answers.RecordingRunner:
    """A runner with no collaborators.

    `take` reads only what `ground` and `assemble` recorded, so the turn machinery is not
    needed to assert the accounting — and constructing it would need a database, a
    provider and a Redis connection to test an arithmetic slice.
    """
    return gold_answers.RecordingRunner(
        database=None,
        metered=None,
        stream=None,
        knowledge=None,
        context_budget=0,
        memory_lexing=Lexing(english="english", arabic="arabic"),
    )


def _record(runner: gold_answers.RecordingRunner, grounding: object, assembled: object) -> None:
    runner._grounding = grounding  # type: ignore[assignment]
    runner._assembly = assembled  # type: ignore[assignment]


class TestTake:
    def test_the_dropped_tail_is_excluded(self) -> None:
        """§8.4 evicts passages that do not fit, and the model never saw them. Reporting
        them would credit the judge with retrieval that did not reach the prompt."""
        runner = _runner()
        passages = tuple(_Passage(text=f"p{index}") for index in range(5))
        _record(runner, _Grounding(needed=True, passages=passages), _Assembly(dropped_passages=2))

        assert runner.take() == (_shown(1, "p0"), _shown(2, "p1"), _shown(3, "p2"))

    def test_nothing_dropped_reports_every_passage(self) -> None:
        runner = _runner()
        passages = (_Passage(text="a"), _Passage(text="b"))
        _record(runner, _Grounding(needed=True, passages=passages), _Assembly(dropped_passages=0))

        assert runner.take() == (_shown(1, "a"), _shown(2, "b"))

    def test_a_turn_that_needed_no_retrieval_reports_nothing(self) -> None:
        """§10.2 lets an ordinary conversational turn skip the hierarchy entirely, and an
        empty region B is the honest record of that."""
        runner = _runner()
        _record(runner, _Grounding(needed=False, passages=()), _Assembly(dropped_passages=0))

        assert runner.take() == ()

    def test_more_dropped_than_gathered_cannot_produce_a_negative_slice(self) -> None:
        runner = _runner()
        _record(
            runner,
            _Grounding(needed=True, passages=(_Passage(text="a"),)),
            _Assembly(dropped_passages=4),
        )

        assert runner.take() == ()

    def test_take_clears_what_it_returns(self) -> None:
        """One runner serves every pair in the run, so a second read must not report the
        previous turn's passages against this turn's answer."""
        runner = _runner()
        _record(
            runner,
            _Grounding(needed=True, passages=(_Passage(text="a"),)),
            _Assembly(dropped_passages=0),
        )

        assert runner.take() == (_shown(1, "a"),)
        assert runner.take() == ()

    def test_a_turn_that_never_grounded_reports_nothing(self) -> None:
        assert _runner().take() == ()

    def test_each_context_carries_the_label_the_model_read(self) -> None:
        """Faithfulness is judged against these contexts, and an answer that says its source
        is a preprint, or names the paper, is repeating what the label showed it (§22.4)."""
        runner = _runner()
        shown = _Passage(
            text="Remittances rose by a third.",
            document_title="Remittances in Jordan",
            disclosure="a preprint, not yet peer-reviewed",
            page=14,
        )
        _record(runner, _Grounding(needed=True, passages=(shown,)), _Assembly(dropped_passages=0))

        (context,) = runner.take()

        assert context == passages.render([shown])  # type: ignore[list-item]
        assert context.startswith(
            "(1) a preprint, not yet peer-reviewed — Remittances in Jordan, p. 14\n"
        )


class TestRecordedDescent:
    """What the run summary says about how each turn was grounded — the evidence the
    2026-10-20 generation lacked, so that why the book library went unread had to be
    inferred from the descent's code rather than read off the record."""

    def test_a_skipped_rung_says_why_it_was_skipped(self) -> None:
        runner = _runner()
        runner._grounding = retrieval.Grounding(
            consultation=Consultation(
                outcomes=(
                    SourceOutcome(
                        source=SourceKind.BOOK_LIBRARY, rung=1, state=CapabilityState.EMPTY
                    ),
                    SourceOutcome(
                        source=SourceKind.WEB_SEARCH,
                        rung=5,
                        state=CapabilityState.NOT_CHECKED,
                        not_checked_reason=NotCheckedReason.ROUTER_DID_NOT_SELECT,
                    ),
                )
            ),
            needed=True,
        )

        assert runner.consultation() == (
            ("book_library:empty", 0),
            ("web_search:not_checked:router_did_not_select", 0),
        )

    def test_what_the_classification_named_is_recorded(self) -> None:
        """A classification that named nothing and gave no English terms is also what a
        failed one falls back to, so both are counted where a reader can see them."""
        runner = _runner()
        runner._decision = RoutingDecision.unavailable()
        assert runner.routed() == ("nothing", "no_english_terms")

        runner._decision = RoutingDecision(
            sources=[SourceKind.ACADEMIC], retrieval_terms=["photosynthesis"]
        )
        assert runner.routed() == ("academic",)

    def test_take_clears_the_classification_too(self) -> None:
        runner = _runner()
        runner._decision = RoutingDecision.unavailable()

        runner.take()

        assert runner.routed() == ()


class TestCorpusVectors:
    """The corpus the turn path meets is embedded as ingestion leaves it."""

    async def test_every_gold_chunk_is_embedded_under_the_recorded_model(
        self, session: AsyncSession
    ) -> None:
        gold = gold_set.load(gold_set.default_directory(gold_answers.REPOSITORY_ROOT))
        model, vectors = load_vectors(vectors_path(QWEN))
        await tier1.load_corpus(session, gold)

        await tier1.embed_corpus(session, gold, model=model or "", vectors=vectors)

        embedded = await session.scalar(
            select(func.count())
            .select_from(CorpusChunkEmbedding)
            .where(CorpusChunkEmbedding.model == QWEN)
        )
        assert model == QWEN
        assert embedded == sum(len(document.chunks) for document in gold.documents)

    async def test_a_chunk_with_no_recorded_vector_is_refused(self, session: AsyncSession) -> None:
        """A partly embedded corpus is a different corpus, silently."""
        gold = gold_set.load(gold_set.default_directory(gold_answers.REPOSITORY_ROOT))
        await tier1.load_corpus(session, gold)

        with pytest.raises(ValueError, match="No recorded"):
            await tier1.embed_corpus(session, gold, model=QWEN, vectors={})

    def test_a_model_with_no_recorded_vectors_is_refused_before_anything_is_spent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The 2026-10-20 generation ran under a local `.env`'s `BAAI/bge-m3`, for which the
        gold set records no vectors, and nothing said so. Refused before the scratch
        database exists, the first turn is paid for, or `answers.jsonl` is truncated."""
        settings = load_settings(Environment.TEST).model_copy(
            update={
                "inference_base_url": "https://route.invalid/v1",
                "inference_model": "a-model",
                "database_url": "postgresql://nobody@127.0.0.1:1/nothing",
                "embedding_model": "BAAI/bge-m3",
            }
        )
        monkeypatch.setattr(gold_answers, "load_settings", lambda environment: settings)
        gold = TestGeneration._gold(tmp_path)
        (gold / gold_answers.ANSWERS_FILE).write_text("kept\n", encoding="utf-8")

        assert gold_answers.main(["--gold", str(gold), "--language", "en", "--limit", "1"]) == 2
        assert (gold / gold_answers.ANSWERS_FILE).read_text(encoding="utf-8") == "kept\n"


class TestAccount:
    def test_each_pair_is_asked_by_a_student_of_its_own_in_its_own_silo(self) -> None:
        """§10.5's boost is read from the *user's* row, so each pair is asked by a student
        in the silo the pair names — `tier1.score` builds its silo the same way. Each pair has
        an account of its own, so no pair spends another's usage window (run 49891074186)."""

        def pair(university: str | None, major: str | None) -> GoldPair:
            return GoldPair(
                id="p",
                query="q",
                language="en",
                relevant_chunk_ids=("c",),
                supporting_quote="s",
                university=university,
                major=major,
            )

        scoped = gold_answers._account(pair("JUST", "Education"), 0)
        unscoped = gold_answers._account(pair(None, None), 1)

        assert scoped.university_id == tier1.scope_id("JUST")
        assert scoped.major_id == tier1.scope_id("Education")
        assert unscoped.university_id is None
        assert unscoped.major_id is None
        assert scoped.email != unscoped.email


class TestResume:
    def _write(self, path: Path, lines: list[str]) -> None:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_pairs_already_answered_are_read_back(self, tmp_path: Path) -> None:
        """A run that costs hours of real provider calls must be resumable exactly: a pair
        answered twice would leave two rows under one id, and one skipped in error would
        leave a hole the judge scores over without noticing."""
        path = tmp_path / gold_answers.ANSWERS_FILE
        self._write(
            path,
            [
                json.dumps({"pair_id": "ar-000", "language": "ar"}),
                json.dumps({"pair_id": "ar-001", "language": "ar"}),
            ],
        )

        assert gold_answers._already_answered(path) == {"ar-000", "ar-001"}

    def test_an_absent_file_has_answered_nothing(self, tmp_path: Path) -> None:
        assert gold_answers._already_answered(tmp_path / "missing.jsonl") == set()

    def test_blank_lines_are_not_pair_ids(self, tmp_path: Path) -> None:
        path = tmp_path / gold_answers.ANSWERS_FILE
        self._write(path, ["", json.dumps({"pair_id": "ar-000"}), ""])

        assert gold_answers._already_answered(path) == {"ar-000"}


def test_the_module_has_exactly_one_writer_of_answered_rows() -> None:
    """**A regression test for silent data loss.** A final `write_text` rebuilt the file
    from this run's rows alone, so `--append` and `--resume` discarded everything they were
    preserving — a resumed run came back holding only its own 25 answers, and the 81 it had
    resumed from were gone. Rows are appended as they are produced; the only permitted
    `write_text` is the deliberate truncation of a fresh, non-resuming run.
    """
    source = Path(gold_answers.__file__).read_text(encoding="utf-8")

    assert source.count("write_text") == 1
    assert 'path.open("a"' in source


class TestGeneration:
    """`generate` through the shipping turn path, on a copy of the gold set."""

    @staticmethod
    def _gold(tmp_path: Path) -> Path:
        import shutil

        directory = tmp_path / "gold"
        shutil.copytree(
            gold_set.default_directory(gold_answers.REPOSITORY_ROOT),
            directory,
            ignore=shutil.ignore_patterns("answers.jsonl", "validation"),
        )
        return directory

    def test_pairs_are_answered_appended_and_resumed(
        self, api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        settings = harness_settings(api_settings)
        monkeypatch.setattr(gold_answers, "load_settings", lambda environment: settings)
        provider = Provider(needs_retrieval=True)
        recorded_route(monkeypatch, provider.respond)
        gold = self._gold(tmp_path)

        assert gold_answers.main(["--gold", str(gold), "--language", "en", "--limit", "2"]) == 0

        answered = [
            json.loads(line)
            for line in (gold / "answers.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert len(answered) == 2
        assert {row["language"] for row in answered} == {"en"}
        assert all(row["answer"] for row in answered)
        assert set(answered[0]) == {
            "pair_id",
            "language",
            "question",
            "answer",
            "retrieved_contexts",
            "reference",
        }

        # --resume keeps what is there and answers only what is missing.
        assert (
            gold_answers.main(["--gold", str(gold), "--language", "en", "--limit", "1", "--resume"])
            == 0
        )
        resumed = (gold / "answers.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(resumed) == 3
        assert len({json.loads(line)["pair_id"] for line in resumed}) == 3

    def test_a_failed_turn_is_a_hole_not_a_crash(
        self, api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        settings = harness_settings(api_settings)
        monkeypatch.setattr(gold_answers, "load_settings", lambda environment: settings)
        recorded_route(monkeypatch, Provider(failing=frozenset({"chat"})).respond)
        gold = self._gold(tmp_path)

        assert gold_answers.main(["--gold", str(gold), "--language", "ar", "--limit", "1"]) == 1
        assert (gold / "answers.jsonl").read_text(encoding="utf-8") == ""

    def test_no_route_or_no_database_is_unrunnable(
        self, api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        settings = harness_settings(api_settings)
        for index, broken in enumerate(({"inference_base_url": None}, {"database_url": None})):
            unusable = settings.model_copy(update=broken)
            monkeypatch.setattr(gold_answers, "load_settings", lambda environment, s=unusable: s)
            assert gold_answers.main(["--gold", str(self._gold(tmp_path / f"case{index}"))]) == 2
