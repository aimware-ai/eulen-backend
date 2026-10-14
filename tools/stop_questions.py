"""Collect human-authored TyDi QA questions without importing answer labels.

Run collection only in scoped GitHub Actions. This produces an unreviewed question
pool, never an acceptance corpus. Only question/provenance columns are read from
pinned author-hosted Parquet shards; answer columns are never loaded. Wikipedia URLs
are dependence hints, not verified independent
clusters. Family review and multi-source eligibility must precede registration.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

REPOSITORY = "google-research-datasets/tydiqa"
REVISION = "da78f23f9119363459acbaf46bf89426ff26c259"
SOURCE_MANIFEST = Path(__file__).resolve().parents[1] / "eval/stop/validation/tydiqa_source.json"
AUTHORSHIP = (
    "https://github.com/google-research-datasets/tydiqa/blob/"
    "43cde6d598c1cf88c1a8b9ed32e89263ffb5e03b/README.md"
)
LICENSE = "https://huggingface.co/datasets/google-research-datasets/tydiqa"
LANGUAGES = {"arabic": "ar", "english": "en"}


def question_key(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def project(row: dict[str, Any], line: int, shard: str) -> dict[str, Any] | None:
    """Project questions/provenance only; never condition selection on answer availability."""
    language = LANGUAGES.get(row["language"])
    if language is None:
        return None
    query = row["question_text"]
    url = row["document_url"]
    if not isinstance(query, str) or not query.strip():
        raise ValueError("A question must contain text.")
    if type(line) is not int or line < 1 or not isinstance(url, str):
        raise ValueError("Question row identifiers and provenance must match the primary format.")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (
        parsed.scheme not in ("http", "https")
        or parsed.username is not None
        or parsed.password is not None
        or host not in (f"{language}.wikipedia.org", f"{language}.m.wikipedia.org")
        or not parsed.path.startswith("/wiki/")
    ):
        raise ValueError("Expected the question's original Wikipedia article provenance.")
    title = unquote(parsed.path.removeprefix("/wiki/")).replace("_", " ")
    if not title.strip():
        raise ValueError("An article family hint cannot be empty.")
    return {
        "id": f"tydiqa:{REVISION}:{shard}:{line}",
        "query": query,
        "language": language,
        "authorship": "human",
        "authorship_provenance": AUTHORSHIP,
        "question_provenance": {
            "repository": REPOSITORY,
            "revision": REVISION,
            "shard": shard,
            "row": line,
        },
        "question_sha256": hashlib.sha256(question_key(query).encode()).hexdigest(),
        "article_url": url,
        "family_hint": f"wikipedia:{language}:{unicodedata.normalize('NFC', title)}",
        "family_validated": False,
        "multi_source_eligibility": "unreviewed",
        "split": "unassigned",
        "declared_question_license": "Apache-2.0",
        "license_provenance": LICENSE,
    }


async def collect(destination: Path) -> None:
    import pyarrow.parquet as parquet
    from huggingface_hub import hf_hub_download

    destination.mkdir(parents=True, exist_ok=False)
    manifest = json.loads(SOURCE_MANIFEST.read_text(encoding="utf-8"))
    if manifest["repo"] != REPOSITORY or manifest["revision"] != REVISION:
        raise ValueError("Collection must use its registered author repository revision.")
    shards = manifest["files"]
    expected = {f"primary_task/train-{index:05d}-of-00012.parquet" for index in range(12)}
    if len(shards) != 12 or {shard["path"] for shard in shards} != expected:
        raise ValueError("Every registered training shard must be collected exactly once.")
    counts: Counter[str] = Counter()
    families: dict[str, set[str]] = {language: set() for language in LANGUAGES.values()}
    identifiers: set[str] = set()
    questions: set[str] = set()
    duplicates = 0
    pool = destination / "questions.jsonl"
    downloaded = destination / "download"
    with pool.open("x", encoding="utf-8") as output:
        for shard in shards:
            raw_path = await asyncio.to_thread(
                hf_hub_download,
                repo_id=REPOSITORY,
                repo_type="dataset",
                revision=REVISION,
                filename=shard["path"],
                local_dir=downloaded,
                token=False,
            )
            source_path = Path(raw_path)
            if downloaded.resolve() not in source_path.resolve().parents:
                raise ValueError("The dataset download escaped its dedicated directory.")
            with source_path.open("rb") as source:
                actual = hashlib.file_digest(source, "sha256").hexdigest()
            if actual != shard["sha256"] or source_path.stat().st_size != shard["bytes"]:
                raise ValueError("A source shard does not match its registered content digest.")
            source_file = parquet.ParquetFile(source_path)
            line = 0
            try:
                for batch in source_file.iter_batches(
                    batch_size=1024, columns=["question_text", "language", "document_url"]
                ):
                    for raw in batch.to_pylist():
                        line += 1
                        row = project(raw, line, shard["path"])
                        if row is None:
                            continue
                        if row["id"] in identifiers:
                            raise ValueError("Duplicate source rows prevent an auditable pool.")
                        identifiers.add(row["id"])
                        # Keep duplicate questions visible rather than inflating independence.
                        duplicates += int(row["question_sha256"] in questions)
                        questions.add(row["question_sha256"])
                        counts[row["language"]] += 1
                        families[row["language"]].add(row["family_hint"])
                        output.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            finally:
                source_file.close()
            source_path.unlink()
        output.flush()
        os.fsync(output.fileno())
    if any(not counts[language] for language in LANGUAGES.values()):
        raise ValueError("Both language pools must be present.")
    with pool.open("rb") as recorded:
        pool_digest = hashlib.file_digest(recorded, "sha256").hexdigest()
    report = {
        "status": "unreviewed_question_pool",
        "source": REPOSITORY,
        "revision": REVISION,
        "verified_shards": shards,
        "pool_sha256": pool_digest,
        "questions": dict(counts),
        "article_family_hints": {language: len(group) for language, group in families.items()},
        "duplicate_question_rows": duplicates,
        "limits": [
            "Only question, language and article URL columns were loaded from the source.",
            "No multi-source eligibility, academic diversity or answer sufficiency is proven.",
            "Article hints do not resolve cross-language or semantic family dependence.",
            "No development/confirmation split or safety acceptance is established.",
            "Public model-training contamination cannot be excluded by collection.",
        ],
    }
    (destination / "collection.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    arguments = parser.parse_args()
    asyncio.run(collect(arguments.out))


if __name__ == "__main__":
    main()
