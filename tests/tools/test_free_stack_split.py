"""The held-out split is held out, and stays that way (C4).

The committed sets are checked against the rules in `tools.free_stack_split`, and each rule is
shown to *fail* on a set that breaks it — a check that has only ever passed is a check nobody has
seen work.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from tools import free_stack_split as split
from tools.free_stack_split import Query, SplitError
from tools.paths import REPOSITORY_ROOT


def query(identifier: str, text: str, *, language: str = "en", discipline: str = "law") -> Query:
    return Query(identifier, language, discipline, text, "concept")


def full_cells(prefix: str = "x") -> list[Query]:
    """A held-out set with every cell at `PER_CELL`, each query distinct."""
    rows: list[Query] = []
    for language in split.LANGUAGES:
        for discipline in split.DISCIPLINES:
            for number in range(split.PER_CELL):
                rows.append(
                    Query(
                        f"{prefix}-{language}-{discipline}-{number}",
                        language,
                        discipline,
                        f"{prefix} topic {language} {discipline} n{number} unique{number * 7}",
                        "concept",
                    )
                )
    return rows


def test_the_committed_held_out_set_satisfies_every_rule() -> None:
    report = split.check()

    assert report.held_out == 200
    assert report.tuning == 100
    assert all(count == split.PER_CELL for count in report.cells.values())
    assert len(report.cells) == len(split.LANGUAGES) * len(split.DISCIPLINES)
    assert report.max_similarity < split.MAX_SIMILARITY


def test_the_freeze_pin_matches_the_committed_content() -> None:
    assert split.frozen_digest() == split.digest(split.load(split.HELD_OUT))


def test_the_freeze_pin_is_sensitive_to_a_single_edited_question() -> None:
    queries = list(split.load(split.HELD_OUT))
    edited = [*queries[:-1], replace(queries[-1], text=queries[-1].text + " today")]

    assert split.digest(edited) != split.digest(queries)


def test_the_digest_ignores_the_files_line_endings(tmp_path: Path) -> None:
    """A Windows checkout of the same commit must have the same identity."""
    committed = split.HELD_OUT.read_text(encoding="utf-8")
    crlf = tmp_path / "queries-v2.json"
    crlf.write_bytes(committed.replace("\n", "\r\n").encode("utf-8"))

    assert split.digest(split.load(crlf)) == split.digest(split.load(split.HELD_OUT))


def test_no_held_out_id_appears_in_a_tuning_artifact() -> None:
    """A held-out result cannot have been folded into the evidence the decisions rest on."""
    root = REPOSITORY_ROOT / "eval"
    held_out_ids = {q.id for q in split.load(split.HELD_OUT)}
    tuning_files = [
        *root.glob("papers/free-stack-*-v1.*"),
        *root.glob("papers/grades-v1.jsonl"),
        *root.glob("launch/free_stack_*.json"),
    ]
    assert tuning_files

    for path in tuning_files:
        text = path.read_text(encoding="utf-8")
        assert not any(f'"{identifier}"' in text for identifier in held_out_ids), path.name


def test_a_reworded_copy_of_a_tuning_query_is_refused() -> None:
    tuning = [query("t-1", "how does the loop of henle concentrate urine")]
    copy = full_cells()
    copy[0] = query("h-1", "how does the loop of Henle concentrate the urine?")

    with pytest.raises(SplitError, match="similar to tuning query t-1"):
        split.verify(tuning, copy)


def test_an_identical_query_is_refused_whatever_its_case_and_punctuation() -> None:
    tuning = [query("t-1", "Explain Bayes theorem")]
    held = full_cells()
    held[0] = query("h-1", "explain bayes theorem!")

    with pytest.raises(SplitError, match="appears 2 times"):
        split.verify(tuning, held)


def test_a_reused_id_is_refused() -> None:
    tuning = [query("shared", "an unrelated question about tides")]
    held = full_cells()
    held[0] = query("shared", "a wholly different question about glaciers")

    with pytest.raises(SplitError, match="id 'shared' appears 2 times"):
        split.verify(tuning, held)


def test_an_unbalanced_cell_is_refused() -> None:
    held = full_cells()[:-1]

    with pytest.raises(SplitError, match="holds 9 queries, not 10"):
        split.verify([], held)


def test_an_unknown_cell_and_an_unknown_shape_are_refused() -> None:
    held = full_cells()
    held[0] = Query("h-odd", "en", "astrology", "a question about the stars", "riddle")

    with pytest.raises(SplitError) as raised:
        split.verify([], held)

    assert "unknown cell 'en/astrology'" in str(raised.value)
    assert "query shape 'riddle'" in str(raised.value)


def test_arabic_marks_do_not_hide_a_copy() -> None:
    """Harakat, tatweel and alef variants are folded before comparing."""
    plain = "شرح عملية البناء الضوئي"
    marked = "شَرْحُ عَمَلِيَّةِ الْبِنَاءِ الضَّوْئِيِّ"

    assert split.similarity(plain, marked) > 0.9


def test_freezing_a_frozen_set_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pin = tmp_path / "queries-v2.freeze.json"
    pin.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(split, "FREEZE", pin)

    assert split.main(["freeze"]) == 1
    assert "is not re-frozen" in capsys.readouterr().out


def test_freezing_writes_the_pin_of_the_current_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = full_cells()
    document = {
        "queries": [
            {
                "id": q.id,
                "language": q.language,
                "discipline": q.discipline,
                "shape": q.shape,
                "text": q.text,
            }
            for q in held
        ]
    }
    source = tmp_path / "queries-v2.json"
    source.write_text(json.dumps(document), encoding="utf-8")
    pin = tmp_path / "queries-v2.freeze.json"
    monkeypatch.setattr(split, "HELD_OUT", source)
    monkeypatch.setattr(split, "FREEZE", pin)

    assert split.main(["freeze"]) == 0

    assert json.loads(pin.read_text(encoding="utf-8"))["content_sha256"] == split.digest(held)
    assert split.frozen_digest(pin) == split.digest(held)


def test_a_drifted_pin_fails_the_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pin = tmp_path / "queries-v2.freeze.json"
    pin.write_text(json.dumps({"content_sha256": "0" * 64}), encoding="utf-8")
    monkeypatch.setattr(split, "FREEZE", pin)

    with pytest.raises(SplitError, match="no longer matches its freeze pin"):
        split.check()


def test_the_check_command_prints_the_report(capsys: pytest.CaptureFixture[str]) -> None:
    assert split.main(["check"]) == 0

    printed = json.loads(capsys.readouterr().out)
    assert printed["held_out"] == 200
    assert printed["digest"] == split.frozen_digest()


# --------------------------------------------------------------- the confirmation set (v3) ---


def test_the_committed_confirmation_set_satisfies_every_rule_against_both_earlier_sets() -> None:
    report = split.check_confirmation()

    assert report.held_out == 200
    assert report.tuning == 300, "the tuning set and the held-out set are both 'earlier'"
    assert all(count == split.PER_CELL for count in report.cells.values())
    assert len(report.cells) == len(split.LANGUAGES) * len(split.DISCIPLINES)
    assert report.max_similarity < split.MAX_SIMILARITY


def test_the_confirmation_pin_matches_the_committed_content() -> None:
    assert split.frozen_digest(split.CONFIRM_FREEZE) == split.digest(split.load(split.CONFIRM))


def test_the_confirmation_set_shares_no_id_or_question_with_either_earlier_set() -> None:
    earlier = [*split.load(split.TUNING), *split.load(split.HELD_OUT)]
    confirm = split.load(split.CONFIRM)

    assert not {q.id for q in earlier} & {q.id for q in confirm}
    assert not {split.normalise(q.text) for q in earlier} & {
        split.normalise(q.text) for q in confirm
    }


def test_a_confirmation_query_that_copies_a_held_out_one_is_refused() -> None:
    """The held-out set was read to choose the plan, so it is 'earlier' for v3 as much as v1 is."""
    held_out = [query("h-1", "how does the loop of henle concentrate urine")]
    confirm = full_cells("c")
    confirm[0] = query("c-copy", "how does the loop of henle concentrates urine")

    with pytest.raises(SplitError, match="similar"):
        split.verify_confirmation(held_out, confirm)


def test_the_queries_of_a_split_name_reads_its_own_file() -> None:
    assert split.queries_of("tuning") == split.load(split.TUNING)
    assert split.queries_of("heldout") == split.load(split.HELD_OUT)
    assert split.queries_of("confirm") == split.load(split.CONFIRM)
    with pytest.raises(KeyError):
        split.queries_of("nonsense")


def test_the_confirmation_freeze_is_written_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pin = tmp_path / "queries-v3.freeze.json"
    monkeypatch.setattr(split, "CONFIRM_FREEZE", pin)

    assert split.main(["freeze-confirmation"]) == 0
    assert json.loads(pin.read_text(encoding="utf-8"))["content_sha256"] == split.digest(
        split.load(split.CONFIRM)
    )
    assert split.main(["freeze-confirmation"]) == 1
    assert "not re-frozen" in capsys.readouterr().out


def test_the_confirmation_check_command_prints_the_report(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert split.main(["check-confirmation"]) == 0

    printed = json.loads(capsys.readouterr().out)
    assert printed["confirm"] == 200
    assert printed["digest"] == split.frozen_digest(split.CONFIRM_FREEZE)
