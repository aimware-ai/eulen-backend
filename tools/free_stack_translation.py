"""The Arabic translation path, exercised end to end and measured.

Three subcommands, in order:

* `terms` — ask the production router instruction for the English term set behind each of the 50
  Arabic questions, and record what came back.
* `arm` — build the **translated Arabic arm**: the campaign's own OpenAlex Arabic results, plus a
  live pass over the four providers that cannot be asked in Arabic, asked in the translated terms.
* `report` — paired comparison against the current Arabic arm.

**Why the OpenAlex results are reused rather than re-fetched.** The question this measures is what
the *newly reachable* providers add. Re-asking OpenAlex would change nothing about its Arabic
answer — same provider, same plan, same two-rung budget, same query — while spending 500 credits of
the 1,780 left for the day. Its recorded results are already graded, so reusing them keeps the
comparison paired on the identical candidate set and isolates the one variable under test. The arm
is therefore `OpenAlex(recorded, Arabic) + four providers(live, translated)`, fused, which is
exactly the topology production would run.

**The one thing not reproduced.** `Router.classify` runs through `MetredInference.Turn`, which
carries §20.2 admission and attribution. That wrapper is bypassed here because constructing a
metered turn needs a reservation and a thread it would take a whole harness to fake. The prompt,
the purpose, the effort and the response schema are the production ones; only the metering is
absent, which changes what the call costs to account for and not what it produces. Region A and
conversation history are also absent — they shape style and are what the prompt cache keys on,
not the term set — and that is recorded as a limitation rather than hidden.

**Its model spend is §18.9 Group D, `activity = paper_retrieval_comparison`** (§32.72). The
grader is §33.1 item 6's grader, on item 6's rule, over item 6's query set — the same activity,
so the same member — and every graded batch is recorded to §25.2's stream through
`tools/spend.py`'s development recorder with the provider's own reported `usage`. The member's
name predates this round's scoping and is deliberately unchanged: renaming a closed enum's member
would orphan the rows already filed under it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import random
import re
import statistics
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Final

import httpx2

from config import load_settings
from eulen.analytics.activity import Activity
from eulen.knowledge.external import plans, query
from eulen.knowledge.external.fusion import fuse
from eulen.knowledge.external.providers.arxiv import ArxivProvider
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.doaj import DoajProvider
from eulen.knowledge.external.providers.pubmed import PubMedProvider
from eulen.knowledge.external.providers.springer import SpringerProvider
from eulen.knowledge.sources import SourceKind
from tools.free_stack_ablation import as_candidate
from tools.free_stack_retrieval import LIMIT, RELEVANT_AT, load_queries, to_works
from tools.paper_retrieval_comparison import Limiter, Work, grade_batch, paired
from tools.spend import DevelopmentSpend, usage_from
from tools.spend import recorder as spend_recorder

SEED: Final = 20260919
ARABIC: Final = "ar"
"""The language under test. English already has all six providers and does not need this path."""

TERMS_PATH: Final = pathlib.Path("eval/papers/free-stack-translation-terms.json")
RAW_PATH: Final = pathlib.Path("eval/papers/free-stack-translated-raw-v1.jsonl")
LAUNCH_PATH: Final = pathlib.Path("eval/launch/free_stack_translation.json")
CAMPAIGN_RAW: Final = pathlib.Path("eval/papers/free-stack-raw-v1.jsonl")
GRADES_PATH: Final = pathlib.Path("eval/papers/free-stack-grades-v1.jsonl")

RATES: Final = {
    "doaj": 2.0,
    "crossref": 1.0,
    "pubmed": 10.0,
    "arxiv": 1 / 3,
    "springer": 100 / 60,
    "openalex": 5.0,
}

TERM_PROMPT: Final = """\
You are classifying one student turn for a study assistant. Answer with a single JSON object and \
nothing else.

The student wrote in {language}. Return the fields:

- "detected_language": the two-letter code of the language the student wrote in.
- "retrieval_terms": up to 8 concept-bearing terms in **English**, suitable for querying an \
English-language academic index. Strip function words, question scaffolding ("what is the \
difference between", "explain", "تعريف"), and units that carry no topic. Keep specific nouns, \
named entities, methods and quantities that distinguish this question from a nearby one. Do not \
translate word for word: give the term set an academic index would index the answer under.
- "retrieval_phrases": up to 4 English phrase queries of two to four words, each a unit an \
author would actually write (e.g. "type 1 diabetes", "loop of henle").

Never return the question itself, a sentence, or a translation of the whole sentence. If the \
question has no retrievable topic, return empty lists.

The student's turn follows.

{turn}
"""


def sources() -> list[SourceKind]:
    """Every source the classifier may consider, which is what production registers."""
    return sorted(SourceKind, key=lambda kind: kind.value)


# ---------------------------------------------------------------------------------------
# terms
# ---------------------------------------------------------------------------------------


@dataclass
class TermSet:
    """What the router produced for one Arabic question."""

    query_id: str
    text: str
    terms: list[str] = field(default_factory=list)
    phrases: list[str] = field(default_factory=list)
    detected_language: str | None = None
    attempts: int = 0
    raw: str = ""


async def ask_terms(
    client: Any, settings: Any, row: dict[str, Any], spend: DevelopmentSpend
) -> TermSet:
    """One term-generation call, parsed defensively in the style of the other tools here.

    **Every attempt the provider answered is recorded, not only the one that parsed** — the
    same rule `grade_batch` follows, and for the same reason: a reply that arrives and then
    fails the JSON search was still generated and billed, so leaving it out would file a
    question that took three calls as having cost one (§32.72).
    """
    from eulen.knowledge.routing import instruction

    prompt = TERM_PROMPT.format(
        language="Arabic", turn=f"{instruction(sources(), escalation=False)}\n\n{row['text']}"
    )
    result = TermSet(query_id=row["id"], text=row["text"])
    for attempt in range(3):
        result.attempts = attempt + 1
        try:
            response = await client.chat.completions.create(
                model=settings.inference_model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=512,
                temperature=0.0,
            )
        except Exception:
            # No response, so no usage block and nothing billed that anyone can measure.
            await asyncio.sleep(2.0 * (attempt + 1))
            continue
        await spend.record(usage_from(response.usage))
        content = response.choices[0].message.content or ""
        result.raw = content[:600]
        found = re.search(r"\{.*\}", content, re.S)
        if not found:
            continue
        try:
            payload = json.loads(found.group(0))
        except json.JSONDecodeError:
            continue
        result.terms = [
            str(term).strip()
            for term in (payload.get("retrieval_terms") or [])
            if str(term).strip()
        ][:8]
        result.phrases = [
            str(term).strip()
            for term in (payload.get("retrieval_phrases") or [])
            if str(term).strip()
        ][:4]
        language = payload.get("detected_language")
        result.detected_language = str(language) if isinstance(language, str) else None
        return result
    return result


async def terms() -> int:
    settings = load_settings()
    from openai import AsyncOpenAI

    rows = [row for row in load_queries(0) if row["language"] == ARABIC]
    client = AsyncOpenAI(api_key=settings.inference_api_key, base_url=settings.inference_base_url)
    async with httpx2.AsyncClient(timeout=30) as http:
        spend = spend_recorder(settings, http, Activity.PAPER_RETRIEVAL_COMPARISON)
        asked = [await ask_terms(client, settings, row, spend) for row in rows]

    recovered = [item for item in asked if item.terms or item.phrases]
    TERMS_PATH.parent.mkdir(parents=True, exist_ok=True)
    TERMS_PATH.write_text(
        json.dumps(
            {
                "_set": "free-stack-translation-terms-v1",
                "_what": (
                    "The English term set the router's own instruction produces for each of the 50 "
                    "Arabic evaluation questions, at temperature 0. The prompt, purpose, effort "
                    "and response fields are `eulen/knowledge/routing.py`'s; only §20.2's metering "
                    "wrapper and region A are absent, recorded as a limitation."
                ),
                "_model": settings.inference_model,
                "queries": len(asked),
                "recovered": len(recovered),
                "spend": spend.report(),
                "items": [asdict(item) for item in asked],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"terms recovered for {len(recovered)}/{len(asked)} Arabic questions")  # noqa: T201
    return 0


# ---------------------------------------------------------------------------------------
# arm
# ---------------------------------------------------------------------------------------


def recorded_openalex() -> dict[str, list[Work]]:
    """The campaign's own OpenAlex answers for the Arabic questions, as the arm's Arabic half."""
    answers: dict[str, list[Work]] = {}
    for line in CAMPAIGN_RAW.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        payload = json.loads(line)
        if payload["arm"] != "after" or payload["language"] != ARABIC:
            continue
        works = (payload.get("per_provider") or {}).get("openalex") or []
        answers[payload["query_id"]] = [Work(**work) for work in works]
    return answers


async def translated_arm() -> int:
    settings = load_settings()
    stored = json.loads(TERMS_PATH.read_text(encoding="utf-8"))
    by_id = {item["query_id"]: item for item in stored["items"]}
    queries = {row["id"]: row for row in load_queries(0) if row["language"] == ARABIC}
    recorded = recorded_openalex()
    limiters = {name: Limiter(rate) for name, rate in RATES.items()}

    rows: list[dict[str, Any]] = []
    async with httpx2.AsyncClient(
        headers={"User-Agent": "EulenBot/1.0 (+https://eulen.ai/bot)"}, timeout=60.0
    ) as client:
        built: dict[str, Any] = {
            "openalex": None,
            "doaj": DoajProvider(client),
            "crossref": CrossrefProvider(client, contact_email=settings.crossref_contact_email),
            "pubmed": PubMedProvider(
                client,
                api_key=settings.pubmed_api_key,
                contact_email=settings.crossref_contact_email,
            ),
            "arxiv": ArxivProvider(client),
            "springer": SpringerProvider(client, api_key=settings.springer_nature_api_key),
        }

        for query_id in sorted(queries):
            row = queries[query_id]
            produced = by_id.get(query_id, {})
            translated = tuple(produced.get("phrases") or ()) + tuple(produced.get("terms") or ())
            plan = query.build(row["text"], language=ARABIC, translated=translated)
            policies = plans.select(
                ARABIC,
                available=frozenset(built),
                translated=bool(plan.translated),
            )
            usable = [policy for policy in policies if policy.provider != "openalex"]

            async def one(
                policy: plans.ProviderPlan, asked: query.QueryPlan = plan
            ) -> tuple[Any, ...]:
                await limiters[policy.provider].acquire()
                provider = built[policy.provider]
                assert provider is not None
                found = await provider.search(
                    asked, policy=policy, language=ARABIC, limit=LIMIT, timeout=30.0
                )
                return tuple(found)

            started = time.perf_counter()
            harvest = await asyncio.gather(*(one(p) for p in usable), return_exceptions=True)
            elapsed = (time.perf_counter() - started) * 1000
            ranked: dict[str, tuple[Any, ...]] = {
                # The recorded Arabic half, so the arm is the production topology and not four
                # English providers on their own.
                "openalex": _as_candidates(recorded.get(query_id, [])),
            }
            failures: dict[str, str] = {}
            for policy, result in zip(usable, harvest, strict=True):
                if isinstance(result, BaseException):
                    failures[policy.provider] = type(result).__name__
                    continue
                ranked[policy.provider] = result
            fused = fuse(ranked, weights=dict.fromkeys(ranked, 1.0))
            rows.append(
                {
                    "arm": "translated",
                    "query_id": query_id,
                    "language": ARABIC,
                    "works": [asdict(work) for work in to_works(fused)],
                    "calls": len(usable),
                    "errors": len(failures),
                    "latency_ms": elapsed,
                    "per_provider": {
                        name: [asdict(work) for work in to_works(result)]
                        for name, result in ranked.items()
                    },
                    "failures": failures,
                    "translated_terms": list(translated),
                }
            )
            print(  # noqa: T201
                f"{query_id} translated={len(fused)} terms={len(translated)} "
                f"errors={sorted(failures)}",
                flush=True,
            )

    RAW_PATH.parent.mkdir(parents=True, exist_ok=True)
    with RAW_PATH.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps({"_set": "free-stack-translated-raw-v1", "_limit": LIMIT}) + "\n")
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"wrote {RAW_PATH} — {len(rows)} discoveries")  # noqa: T201
    return 0


def _as_candidates(works: list[Work]) -> tuple[Any, ...]:
    """Recorded works back into the candidates `fusion.fuse` consumes.

    `as_candidate` is imported from the ablation tool rather than reimplemented: it already solves
    the one subtlety here — the recorded `key` *is* the canonical identity, so re-deriving one
    would be a second identity scheme, which is precisely what a paired measurement must not have.
    """
    return tuple(as_candidate(work) for work in works)


# ---------------------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------------------


def _precision(works: list[Work], grades: dict[tuple[str, str], int], query_id: str) -> float:
    if not works:
        return 0.0
    relevant = sum(1 for work in works if grades.get((query_id, work.key), -1) >= RELEVANT_AT)
    return relevant / len(works)


def _ndcg(works: list[Work], grades: dict[tuple[str, str], int], query_id: str) -> float:
    import math

    gains = [max(0, grades.get((query_id, work.key), 0)) for work in works]
    dcg = sum((2**gain - 1) / math.log2(rank + 2) for rank, gain in enumerate(gains))
    ideal = sorted(
        (max(0, marks) for (qid, _key), marks in grades.items() if qid == query_id),
        reverse=True,
    )[: len(works)]
    idcg = sum((2**gain - 1) / math.log2(rank + 2) for rank, gain in enumerate(ideal))
    return dcg / idcg if idcg else 0.0


async def grade() -> int:
    """Grade the translated arm's own pool, into the canonical grades file.

    **Without this the arm cannot be measured at all.** It returns works the campaign never saw, so
    they have no grade, and an ungraded pair is recorded as irrelevant — which would have made the
    translated arm look catastrophic for the arithmetic reason that nobody had read its results.
    The first pass was reported that way for a few minutes and it was wrong.

    Appends rather than rewrites, and only pairs that are not already graded, so the pooling
    discipline holds: one grader, one file, one scale, and no previously graded pair changed.
    """
    settings = load_settings()
    from openai import AsyncOpenAI

    from tools.paper_retrieval_comparison import GRADE_BATCH

    queries = {row["id"]: row for row in load_queries(0)}
    pool: dict[str, dict[str, Any]] = {}
    for line in RAW_PATH.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        payload = json.loads(line)
        bucket = pool.setdefault(payload["query_id"], {})
        for source in payload.get("works") or ():
            bucket.setdefault(source["key"], source)
        for works in (payload.get("per_provider") or {}).values():
            for work in works:
                bucket.setdefault(work["key"], work)

    done: set[tuple[str, str]] = set()
    if GRADES_PATH.exists():
        for line in GRADES_PATH.read_text(encoding="utf-8").splitlines():
            if line.strip():
                stored = json.loads(line)
                done.add((stored["query_id"], stored["key"]))

    client = AsyncOpenAI(api_key=settings.inference_api_key, base_url=settings.inference_base_url)
    rng = random.Random(SEED)
    added = 0
    async with httpx2.AsyncClient(timeout=30) as http:
        spend = spend_recorder(settings, http, Activity.PAPER_RETRIEVAL_COMPARISON)
        with GRADES_PATH.open("a", encoding="utf-8") as handle:
            for query_id, works in pool.items():
                pending = [
                    Work(**work) for key, work in works.items() if (query_id, key) not in done
                ]
                if not pending:
                    continue
                rng.shuffle(pending)
                for start in range(0, len(pending), GRADE_BATCH):
                    batch = pending[start : start + GRADE_BATCH]
                    marks, usage = await grade_batch(client, settings, queries[query_id], batch)
                    if usage is not None:
                        await spend.record(usage)
                    for work, mark in zip(batch, marks, strict=True):
                        handle.write(
                            json.dumps(
                                {
                                    "query_id": query_id,
                                    "key": work.key,
                                    "grade": mark,
                                    "title": work.title[:200],
                                },
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                        added += 1
                print(f"{query_id} graded {len(pending)}", flush=True)  # noqa: T201
    print(f"added {added} grades")  # noqa: T201
    print(json.dumps(spend.report(), ensure_ascii=False))  # noqa: T201
    return 0


def report() -> int:
    grades: dict[tuple[str, str], int] = {}
    for line in GRADES_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip():
            stored = json.loads(line)
            grades[(stored["query_id"], stored["key"])] = stored["grade"]

    translated: dict[str, list[Work]] = {}
    per_provider: dict[str, dict[str, int]] = {}
    failures: dict[str, int] = {}
    for line in RAW_PATH.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        payload = json.loads(line)
        query_id = payload["query_id"]
        translated[query_id] = [Work(**work) for work in payload["works"]]
        for name, works in payload["per_provider"].items():
            unique = sum(
                1 for work in works if grades.get((query_id, work["key"]), -1) >= RELEVANT_AT
            )
            per_provider.setdefault(name, {})
            per_provider[name]["positions"] = per_provider[name].get("positions", 0) + len(works)
            per_provider[name]["relevant"] = per_provider[name].get("relevant", 0) + unique
        for name in payload["failures"]:
            failures[name] = failures.get(name, 0) + 1

    baseline: dict[str, list[Work]] = {}
    for line in CAMPAIGN_RAW.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        payload = json.loads(line)
        if payload["arm"] == "after" and payload["language"] == ARABIC:
            baseline[payload["query_id"]] = [Work(**work) for work in payload["works"]]

    ids = sorted(set(baseline) & set(translated))
    result: dict[str, Any] = {
        "_set": "free-stack-translation-v1",
        "_what": (
            "The Arabic translation path measured against the current Arabic arm. Both arms share "
            "the campaign's recorded OpenAlex Arabic results; the translated arm adds a live pass "
            "over DOAJ, Crossref, PubMed, arXiv and Springer asked in the router's English terms. "
            "The comparison is therefore paired on the identical Arabic half and isolates what the "
            "newly reachable providers add."
        ),
        "queries": len(ids),
        "provider_failures": failures,
        "provider_positions_and_relevant": per_provider,
    }
    for name, measure in (("precision", _precision), ("ndcg", _ndcg)):
        before = [measure(baseline[q], grades, q) for q in ids]
        after = [measure(translated[q], grades, q) for q in ids]
        interval = paired(after, before, random.Random(SEED))
        result[name] = {
            "before_mean": statistics.mean(before),
            "after_mean": statistics.mean(after),
            "difference": interval["difference"],
            "low": interval["low"],
            "high": interval["high"],
            "separated": interval["low"] > 0 or interval["high"] < 0,
            "n": interval["n"],
        }
    result["reachability"] = {
        "before_mean_returned": statistics.mean(len(baseline[q]) for q in ids),
        "after_mean_returned": statistics.mean(len(translated[q]) for q in ids),
        "before_zero_result": sum(1 for q in ids if not baseline[q]),
        "after_zero_result": sum(1 for q in ids if not translated[q]),
    }

    LAUNCH_PATH.parent.mkdir(parents=True, exist_ok=True)
    LAUNCH_PATH.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({k: v for k, v in result.items() if not k.startswith("_")}, indent=2))  # noqa: T201
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("terms", "arm", "grade", "report"))
    arguments = parser.parse_args(argv)
    if arguments.step == "terms":
        return asyncio.run(terms())
    if arguments.step == "arm":
        return asyncio.run(translated_arm())
    if arguments.step == "grade":
        return asyncio.run(grade())
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
