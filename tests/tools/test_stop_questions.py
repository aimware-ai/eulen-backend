from __future__ import annotations

from typing import Any

import pytest

from tools.stop_questions import project, question_key


def row(**changes: Any) -> dict[str, Any]:
    return {
        "language": "arabic",
        "question_text": "كيف تعمل الخلايا؟",
        "document_url": "https://ar.wikipedia.org/wiki/خلية?oldid=123",
        "annotations": [{"minimal_answer": "unavailable"}],
        "document_plaintext": "Never exported",
        **changes,
    }


def test_only_questions_and_provenance_are_exported() -> None:
    value = project(row(), 7, "primary_task/train-00000-of-00012.parquet")
    assert value is not None
    assert value["question_provenance"]["row"] == 7
    assert value["family_hint"] == "wikipedia:ar:خلية"
    assert value["multi_source_eligibility"] == "unreviewed"
    assert value["split"] == "unassigned"
    assert "annotations" not in value
    assert "document_plaintext" not in value
    assert project(row(annotations=[]), 7, "primary_task/train-00000-of-00012.parquet") == value


def test_non_target_languages_are_not_part_of_the_pool() -> None:
    assert project({"language": "finnish"}, 1, "shard") is None


@pytest.mark.parametrize(
    "url",
    [
        "https://ar.wikipedia.org.evil.test/wiki/خلية",
        "https://en.wikipedia.org/wiki/Cell",
        "https://secret@ar.wikipedia.org/wiki/خلية",
        "https://ar.wikipedia.org/wiki/",
        "https://ar.wikipedia.org/not-an-article",
    ],
)
def test_invalid_article_provenance_is_rejected(url: str) -> None:
    with pytest.raises(ValueError):
        project(row(document_url=url), 1, "shard")


def test_normalisation_does_not_manufacture_distinct_questions() -> None:
    assert question_key("  WHAT\n is a cell? ") == question_key("what is a cell?")


@pytest.mark.parametrize("changes", [{"question_text": " "}, {"document_url": None}])
def test_invalid_questions_are_not_silently_dropped(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        project(row(**changes), 1, "shard")
