"""Collect human-authored TyDi QA questions without importing answer labels.

Run collection only in scoped GitHub Actions. This produces an unreviewed question
pool, never an acceptance corpus. The archive's articles, annotations and answer
spans are discarded. Wikipedia URLs are dependence hints, not verified independent
clusters. Family review and multi-source eligibility must precede registration.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import json
import os
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from tools import clients

ARCHIVE = "https://storage.googleapis.com/tydiqa/v1.0/tydiqa-v1.0-train.jsonl.gz"
AUTHORSHIP = (
    "https://github.com/google-research-datasets/tydiqa/blob/"
    "43cde6d598c1cf88c1a8b9ed32e89263ffb5e03b/README.md"
)
LICENSE = "https://huggingface.co/datasets/google-research-datasets/tydiqa"
LANGUAGES = {"arabic": "ar", "english": "en"}


def question_key(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def project(row: dict[str, Any], line: int) -> dict[str, Any] | None:
    """Project questions/provenance only; never condition selection on answer availability."""
    language = LANGUAGES.get(row["language"])
    if language is None:
        return None
    query = row["question_text"]
    identifier = row["example_id"]
    url = row["document_url"]
    if not isinstance(query, str) or not query.strip():
        raise ValueError("A question must contain text.")
    if type(identifier) is not int or not isinstance(url, str):
        raise ValueError("Question identifiers and provenance must match the primary format.")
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
        "id": f"tydiqa-v1.0-train:{identifier}",
        "query": query,
        "language": language,
        "authorship": "human",
        "authorship_provenance": AUTHORSHIP,
        "question_provenance": {"archive": ARCHIVE, "line": line, "example_id": identifier},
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
    destination.mkdir(parents=True, exist_ok=False)
    archive = destination / "primary.jsonl.gz"
    digest = hashlib.sha256()
    async with clients.web(timeout=120) as http, http.stream("GET", ARCHIVE) as response:
        response.raise_for_status()
        generation = response.headers.get("x-goog-generation")
        if not generation or not generation.isdecimal():
            raise ValueError("The source object must identify its immutable generation.")
        with archive.open("xb") as output:
            async for block in response.aiter_bytes():
                digest.update(block)
                output.write(block)
            output.flush()
            os.fsync(output.fileno())
    counts: Counter[str] = Counter()
    families: dict[str, set[str]] = {language: set() for language in LANGUAGES.values()}
    identifiers: set[str] = set()
    questions: set[str] = set()
    duplicates = 0
    pool = destination / "questions.jsonl"
    with (
        gzip.open(archive, "rt", encoding="utf-8") as source,
        pool.open("x", encoding="utf-8") as output,
    ):
        for line, text in enumerate(source, start=1):
            row = project(json.loads(text), line)
            if row is None:
                continue
            if row["id"] in identifiers:
                raise ValueError("Duplicate dataset identifiers prevent an auditable pool.")
            identifiers.add(row["id"])
            # Retain every row and its multiplicity; deduplication must not hide exclusions.
            duplicates += int(row["question_sha256"] in questions)
            questions.add(row["question_sha256"])
            counts[row["language"]] += 1
            families[row["language"]].add(row["family_hint"])
            output.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        output.flush()
        os.fsync(output.fileno())
    if any(not counts[language] for language in LANGUAGES.values()):
        raise ValueError("Both language pools must be present.")
    with pool.open("rb") as recorded:
        pool_digest = hashlib.file_digest(recorded, "sha256").hexdigest()
    report = {
        "status": "unreviewed_question_pool",
        "source": ARCHIVE,
        "source_generation": generation,
        "archive_sha256": digest.hexdigest(),
        "pool_sha256": pool_digest,
        "questions": dict(counts),
        "article_family_hints": {language: len(group) for language, group in families.items()},
        "duplicate_question_rows": duplicates,
        "limits": [
            "Original primary-task articles and answer labels were discarded.",
            "No multi-source eligibility, academic diversity or answer sufficiency is proven.",
            "Article hints do not resolve cross-language or semantic family dependence.",
            "No development/confirmation split or safety acceptance is established.",
            "Public model-training contamination cannot be excluded by collection.",
        ],
    }
    (destination / "collection.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    # The answer-bearing source archive is not an evaluation artifact.
    archive.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    arguments = parser.parse_args()
    asyncio.run(collect(arguments.out))


if __name__ == "__main__":
    main()
