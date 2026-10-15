"""Resolve public question article identities without reviewing question/answer content.

Wikidata identity catches cross-language copies of the same article subject. It
cannot establish semantic independence, academic eligibility or multi-source
sufficiency. Outputs remain an unassigned pool, not an acceptance registration.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2

from eulen.knowledge.external.throttle import retry_after_delay
from tools.paths import REPOSITORY_ROOT
from tools.stop_evidence import journal, require_commit

QID = re.compile(r"Q[1-9][0-9]*\Z")
BATCH = 50
POOL_RECORD = REPOSITORY_ROOT / "eval/stop/validation/evidence/questions-38574224492-1.json"
USER_AGENT = "EulenStoppingValidation/1.0 (https://github.com/aimware-ai/eulen-backend)"


def identities(titles: list[str], body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map every requested title, resolving API normalization and redirect chains."""
    if "error" in body or "continue" in body:
        raise ValueError("Incomplete or failed page metadata cannot validate article identities.")
    query = body.get("query")
    if not isinstance(query, dict) or not isinstance(query.get("pages"), list):
        raise ValueError("Expected MediaWiki formatversion=2 page metadata.")
    aliases: dict[str, str] = {}
    for kind in ("normalized", "converted", "redirects"):
        for mapping in query.get(kind, []):
            original, canonical = mapping["from"], mapping["to"]
            if original in aliases and aliases[original] != canonical:
                raise ValueError("An article alias has conflicting identities.")
            aliases[original] = canonical
    pages = {page["title"]: page for page in query["pages"]}
    if len(pages) != len(query["pages"]):
        raise ValueError("Duplicate page titles make identity resolution ambiguous.")
    resolved: dict[str, dict[str, Any]] = {}
    for title in titles:
        canonical, seen = title, set()
        while canonical in aliases:
            if canonical in seen:
                raise ValueError("Cyclic page normalization cannot establish an identity.")
            seen.add(canonical)
            canonical = aliases[canonical]
        page = pages.get(canonical)
        if page is None:
            raise ValueError("Every requested article must have a metadata outcome.")
        qid = (page.get("pageprops") or {}).get("wikibase_item")
        valid = (
            isinstance(qid, str)
            and QID.fullmatch(qid) is not None
            and "missing" not in page
            and "invalid" not in page
            and page.get("ns") == 0
            and type(page.get("pageid")) is int
            and page["pageid"] > 0
        )
        resolved[title] = {
            "canonical_title": canonical,
            "page_id": page.get("pageid"),
            "wikidata_item": qid if valid else None,
            "identity_state": "resolved" if valid else "unresolved",
        }
    return resolved


def recover_metadata(
    path: Path, pool_digest: str
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """Reuse validated responses from the same pool; failed batches remain pending."""
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    registrations = [event for event in events if event["event"] == "registration"]
    if len(registrations) != 1 or registrations[0]["pool_sha256"] != pool_digest:
        raise ValueError("Prior metadata must belong to this exact question pool.")
    mappings: dict[tuple[str, str], dict[str, Any]] = {}
    metadata = [event for event in events if event["event"] == "metadata"]
    for event in metadata:
        body = event["response"]
        if event["status"] != 200 or not isinstance(body, dict) or "error" in body:
            continue
        language = event["language"]
        if language not in ("ar", "en"):
            raise ValueError("Prior metadata has an unregistered language.")
        for title, value in identities(event["request"]["titles"].split("|"), body).items():
            key = (language, title)
            if key in mappings and mappings[key] != value:
                raise ValueError("Conflicting historical article identities need review.")
            mappings[key] = value
    return metadata, mappings


async def request_metadata(
    client: httpx2.AsyncClient, language: str, params: dict[str, str]
) -> httpx2.Response:
    """One batched page-metadata query, form-encoded in the request body.

    A GET carries the titles in the URL, and fifty percent-encoded Arabic titles exceed
    Wikimedia's URL limit (HTTP 414 in run 38668633323). The API accepts the same query
    as a POST, so a batch no longer fails on the length of its titles.
    """
    return await client.post(f"https://{language}.wikipedia.org/w/api.php", data=params)


async def resolve(pool: Path, destination: Path, sha: str, prior: Path | None = None) -> None:
    require_commit(sha)
    expected = json.loads(POOL_RECORD.read_text(encoding="utf-8"))
    with pool.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    if digest != expected["pool_sha256"]:
        raise ValueError("The sealed input must match the collected human question pool.")
    destination.mkdir(parents=True, exist_ok=False)
    calls = destination / "metadata.jsonl"
    rows: list[dict[str, str]] = []
    unique: dict[str, set[str]] = {"ar": set(), "en": set()}
    identifiers: set[str] = set()
    for line in pool.read_text(encoding="utf-8").splitlines():
        raw = json.loads(line)
        identifier, language, hint = raw["id"], raw["language"], raw["family_hint"]
        if language not in unique or identifier in identifiers:
            raise ValueError("The pool must retain unique original IDs and both languages.")
        prefix = f"wikipedia:{language}:"
        if not hint.startswith(prefix):
            raise ValueError("An article hint must belong to its original language.")
        title = hint.removeprefix(prefix)
        if not title.strip() or "|" in title or "\x1f" in title:
            raise ValueError("Invalid article titles cannot enter a batched API query.")
        identifiers.add(identifier)
        unique[language].add(title)
        # Deliberately project metadata only; query/answer text never enters outputs.
        rows.append({"id": identifier, "language": language, "title": title})
    counts = Counter(row["language"] for row in rows)
    if dict(counts) != expected["questions"]:
        raise ValueError("Identity collection must account for every original question.")
    journal(
        calls,
        {
            "event": "registration",
            "pool_sha256": digest,
            "sha": sha,
            "questions": dict(counts),
            "article_titles": {language: len(titles) for language, titles in unique.items()},
            "source": "https://www.mediawiki.org/wiki/API:Pageprops",
            "limits": "QID identity is a dependence hint, not validated semantic independence.",
        },
    )
    mappings: dict[tuple[str, str], dict[str, Any]] = {}
    if prior is not None:
        metadata, mappings = recover_metadata(prior, digest)
        prior_digest = hashlib.sha256(prior.read_bytes()).hexdigest()
        for event in metadata:
            journal(calls, {**event, "reused_from_sha256": prior_digest})
    async with httpx2.AsyncClient(
        timeout=30,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        for language in ("ar", "en"):
            titles = sorted(unique[language])
            for offset in range(0, len(titles), BATCH):
                batch = [
                    title
                    for title in titles[offset : offset + BATCH]
                    if (language, title) not in mappings
                ]
                if not batch:
                    continue
                params = {
                    "action": "query",
                    "format": "json",
                    "formatversion": "2",
                    "prop": "pageprops",
                    "ppprop": "wikibase_item",
                    "redirects": "1",
                    "converttitles": "1",
                    "titles": "|".join(batch),
                    "maxlag": "5",
                }
                for attempt in range(3):
                    started = time.perf_counter()
                    response = await request_metadata(client, language, params)
                    try:
                        body = response.json()
                    except ValueError:
                        body = None
                    journal(
                        calls,
                        {
                            "event": "metadata",
                            "language": language,
                            "offset": offset,
                            "attempt": attempt,
                            "at": datetime.now(UTC).isoformat(),
                            "status": response.status_code,
                            "request": params,
                            "response": body,
                            "latency_seconds": time.perf_counter() - started,
                        },
                    )
                    if (
                        response.status_code == 200
                        and isinstance(body, dict)
                        and "error" not in body
                    ):
                        found = identities(batch, body)
                        mappings.update(
                            {(language, title): value for title, value in found.items()}
                        )
                        break
                    if attempt == 2:
                        code = body.get("error", {}).get("code") if isinstance(body, dict) else None
                        raise ValueError(
                            f"Public metadata unavailable (HTTP {response.status_code}, "
                            f"API code {code}); the pool remains unreviewed."
                        )
                    requested = retry_after_delay(response.headers.get("Retry-After"))
                    delay = max(5 * (attempt + 1), requested.total_seconds() if requested else 0)
                    if delay > 60:
                        raise ValueError(
                            "The source requests a longer cooldown; retry collection later."
                        )
                    await asyncio.sleep(delay)
                await asyncio.sleep(1)
    states: Counter[str] = Counter()
    subjects: dict[str, set[str]] = {}
    with (destination / "identities.jsonl").open("x", encoding="utf-8") as output:
        for row in rows:
            identity = mappings[(row["language"], row["title"])]
            states[identity["identity_state"]] += 1
            qid = identity["wikidata_item"]
            if qid:
                subjects.setdefault(qid, set()).add(row["language"])
            output.write(
                json.dumps(
                    {
                        **row,
                        **identity,
                        "semantic_independence": "unreviewed",
                        "split": "unassigned",
                        "multi_source_eligibility": "unreviewed",
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            )
    summary = {
        "status": "article_identity_audit_only",
        "pool_sha256": digest,
        "questions": dict(counts),
        "identity_states": dict(states),
        "distinct_wikidata_subjects": len(subjects),
        "cross_language_subjects": sum(len(languages) > 1 for languages in subjects.values()),
        "limits": [
            "All questions remain unassigned; no acceptance questions or answers were scored.",
            "Shared QIDs must remain in the same family across languages and splits.",
            "Different QIDs do not establish semantic, template or evidence independence.",
            "Unresolved identities must be independently reviewed, never silently excluded.",
            "Academic diversity and multi-source sufficiency are still unreviewed.",
        ],
    }
    (destination / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pool", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--prior-metadata", type=Path)
    parser.add_argument(
        "--sha", required=True, help="The commit measured; the workflow passes $GITHUB_SHA."
    )
    args = parser.parse_args()
    asyncio.run(resolve(args.pool, args.out, args.sha, args.prior_metadata))


if __name__ == "__main__":
    main()
