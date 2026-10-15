from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from tools import stop_questions
from tools.stop_questions import REPOSITORY, REVISION, collect, project, question_key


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


# ---------------------------------------------------------------- collection, end to end ---

SHARDS = [f"primary_task/train-{index:05d}-of-00012.parquet" for index in range(12)]


def _shard(rows: list[dict[str, Any]]) -> bytes:
    """A real Parquet shard in the source's column layout, answer columns included."""
    import io

    import pyarrow as arrow
    import pyarrow.parquet as parquet

    table = arrow.Table.from_pylist(
        [
            {
                "question_text": item["question_text"],
                "language": item["language"],
                "document_url": item["document_url"],
                "document_plaintext": "Never read",
            }
            for item in rows
        ]
    )
    buffer = io.BytesIO()
    parquet.write_table(table, buffer)
    return buffer.getvalue()


def _source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    contents: dict[str, list[dict[str, Any]]],
    *,
    tamper: str | None = None,
    revision: str = REVISION,
    files: list[str] | None = None,
) -> list[str]:
    """Register a manifest for `contents` and serve its shards in place of the Hub."""
    import huggingface_hub

    blobs = {path: _shard(contents.get(path, [])) for path in SHARDS}
    manifest = {
        "repo": REPOSITORY,
        "revision": revision,
        "files": [
            {
                "path": path,
                "bytes": len(blob),
                "sha256": hashlib.sha256(blob).hexdigest(),
            }
            for path, blob in blobs.items()
            if files is None or path in files
        ],
    }
    registered = tmp_path / "manifest.json"
    registered.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(stop_questions, "SOURCE_MANIFEST", registered)
    requested: list[str] = []

    def download(**kwargs: Any) -> str:
        assert kwargs["repo_id"] == REPOSITORY
        assert kwargs["revision"] == REVISION
        assert kwargs["token"] is False
        filename = kwargs["filename"]
        requested.append(filename)
        target = Path(kwargs["local_dir"]) / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        blob = blobs[filename]
        target.write_bytes(blob + b"x" if filename == tamper else blob)
        return str(target)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", download)
    return requested


ARABIC = {
    "language": "arabic",
    "question_text": "كيف تعمل الخلايا؟",
    "document_url": "https://ar.wikipedia.org/wiki/خلية",
}
ENGLISH = {
    "language": "english",
    "question_text": "How do cells divide?",
    "document_url": "https://en.wikipedia.org/wiki/Cell_division",
}
FINNISH = {
    "language": "finnish",
    "question_text": "Mikä on solu?",
    "document_url": "https://fi.wikipedia.org/wiki/Solu",
}


async def test_collection_verifies_every_shard_and_projects_only_questions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    requested = _source(
        monkeypatch,
        tmp_path,
        {
            SHARDS[0]: [ARABIC, FINNISH, ENGLISH],
            # The same English question again: kept, and counted as a duplicate question.
            SHARDS[5]: [{**ENGLISH, "question_text": "  how do CELLS divide? "}],
        },
    )
    destination = tmp_path / "pool"

    await collect(destination)

    assert requested == SHARDS
    lines = (destination / "questions.jsonl").read_text(encoding="utf-8").splitlines()
    pool = [json.loads(line) for line in lines]
    assert [item["language"] for item in pool] == ["ar", "en", "en"]
    assert [item["question_provenance"]["row"] for item in pool] == [1, 3, 1]
    assert all("document_plaintext" not in item for item in pool)
    report = json.loads((destination / "collection.json").read_text(encoding="utf-8"))
    assert report["questions"] == {"ar": 1, "en": 2}
    assert report["duplicate_question_rows"] == 1
    assert report["article_family_hints"] == {"ar": 1, "en": 1}
    assert (
        report["pool_sha256"]
        == hashlib.sha256((destination / "questions.jsonl").read_bytes()).hexdigest()
    )
    # Every downloaded shard is removed once read; only the pool remains.
    assert not any((destination / "download").rglob("*.parquet"))


async def test_a_shard_that_differs_from_its_registration_stops_collection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _source(monkeypatch, tmp_path, {SHARDS[0]: [ARABIC, ENGLISH]}, tamper=SHARDS[3])
    with pytest.raises(ValueError, match="registered content digest"):
        await collect(tmp_path / "pool")


async def test_a_pool_missing_a_language_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _source(monkeypatch, tmp_path, {SHARDS[0]: [ARABIC]})
    with pytest.raises(ValueError, match="Both language pools"):
        await collect(tmp_path / "pool")


async def test_a_shard_registered_twice_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Row identifiers are the shard path and row number, so a shard read twice would repeat
    # every identifier; the manifest check is what keeps them unique.
    _source(monkeypatch, tmp_path, {SHARDS[0]: [ARABIC, ENGLISH]})
    manifest = json.loads(stop_questions.SOURCE_MANIFEST.read_text(encoding="utf-8"))
    manifest["files"][1] = {**manifest["files"][0]}
    manifest["files"][1]["path"] = SHARDS[0]
    stop_questions.SOURCE_MANIFEST.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="exactly once"):
        await collect(tmp_path / "pool")


async def test_an_unregistered_revision_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _source(monkeypatch, tmp_path, {}, revision="0" * 40)
    with pytest.raises(ValueError, match="registered author repository revision"):
        await collect(tmp_path / "pool")


async def test_an_incomplete_shard_list_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _source(monkeypatch, tmp_path, {}, files=SHARDS[:11])
    with pytest.raises(ValueError, match="exactly once"):
        await collect(tmp_path / "pool")


async def test_a_download_outside_its_dedicated_directory_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import huggingface_hub

    _source(monkeypatch, tmp_path, {SHARDS[0]: [ARABIC, ENGLISH]})
    outside = tmp_path / "elsewhere.parquet"
    outside.write_bytes(_shard([ARABIC]))
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", lambda **_: str(outside))
    with pytest.raises(ValueError, match="escaped its dedicated directory"):
        await collect(tmp_path / "pool")


async def test_an_existing_destination_is_never_overwritten(tmp_path: Path) -> None:
    (tmp_path / "pool").mkdir()
    with pytest.raises(FileExistsError):
        await collect(tmp_path / "pool")


def test_the_command_line_collects_into_the_named_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[Path] = []

    async def record(destination: Path) -> None:
        seen.append(destination)

    monkeypatch.setattr(stop_questions, "collect", record)
    monkeypatch.setattr("sys.argv", ["stop_questions", "--out", str(tmp_path / "pool")])
    stop_questions.main()
    assert seen == [tmp_path / "pool"]
