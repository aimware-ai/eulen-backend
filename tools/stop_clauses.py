"""Judge which documents satisfy each clause of each curated question.

The relevance labels say a document answers *part* of a question. This says **which** part, and
— the point of the exercise — which *other* documents answer the same part. A run that reads a
different document which genuinely answers clause 3 has covered clause 3, and judging it on
whether a particular listed document arrived would call that run premature.

The pool is each question's neighbourhood — the documents the stand-in retriever would actually
hand a run, plus the case's own sources — rather than the whole corpus, because a document
outside it is one no simulated run can read.

    uv run python -m tools.stop_clauses rate --out eval/stop/v1/clauses.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel

from config import Environment, load_settings
from eulen.accounts.ledger import Purpose
from eulen.inference.client import InferenceRequest
from eulen.inference.reasoning import ReasoningEffort
from eulen.inference.runtime import build_inference_client
from eulen.inference.structured import StructuredOutput
from eulen.inference.wire import Message
from eulen.knowledge.evaluation import gold as gold_set
from tools import stop_calibration as calibration

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
STOP_DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "stop" / "v1"
CLAUSES_PATH: Final = STOP_DIRECTORY / "clauses.json"

DOCUMENTS_PER_CALL: Final = 12
CONCURRENCY: Final = 12
NEIGHBOURHOOD: Final = 16
"""How deep into the retriever's ranking a simulated run can reach. A document below this is
one no run in the calibration reads, so judging it would add cost without adding evidence."""

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2

RUBRIC: Final = """\
You are labelling documents for an evaluation of a research assistant's stopping rule.

A student asked:
{query}

One part of what they asked is:
{clause}

A document satisfies this part when its abstract states at least one finding that answers this
part specifically: a result, a method, a definition, or a measured outcome reported by the
document itself.

A document does NOT satisfy it when it merely shares the field or vocabulary, mentions the topic
in passing, or answers a different part of the question. Be strict: the part is what the student
needs, not the document's subject area.

For each document below return its id and whether it satisfies this part.
"""


class ClauseVerdict(BaseModel):
    document: str
    satisfies: bool


class ClauseVerdicts(BaseModel):
    verdicts: list[ClauseVerdict]


def _batch_body(query: str, clause: str, rows: list[tuple[str, str, str]]) -> str:
    rendered = "\n\n".join(
        f"--- document {identifier}\ntitle: {title}\nabstract: {abstract}"
        for identifier, title, abstract in rows
    )
    return RUBRIC.format(query=query, clause=clause) + "\n" + rendered


async def _rate_batch(
    structured: StructuredOutput, query: str, clause: str, rows: list[tuple[str, str, str]]
) -> tuple[dict[str, bool], int]:
    request = InferenceRequest(
        messages=(Message.user(_batch_body(query, clause, rows)),),
        purpose=Purpose.CHAT,
        effort=ReasoningEffort.LOW,
    )
    result = await structured.parse(request, ClauseVerdicts)
    wanted = {identifier for identifier, _, _ in rows}
    found = {
        verdict.document: verdict.satisfies
        for verdict in result.value.verdicts
        if verdict.document in wanted
    }
    return found, result.usage.input_tokens + result.usage.output_tokens


async def rate(destination: Path) -> dict[str, Any]:
    settings = load_settings(Environment.LOCAL)
    if not settings.inference_model:
        print(  # noqa: T201 — this is a CLI
            "INFERENCE_MODEL is not configured, so nothing can be judged.", file=sys.stderr
        )
        raise SystemExit(EXIT_UNRUNNABLE)
    gold, curated = calibration.load_cases(STOP_DIRECTORY)
    documents = {
        language: calibration.documents_of(gold, language) for language in gold_set.LANGUAGES
    }
    structured = StructuredOutput(build_inference_client(settings))
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one_clause(
        case: calibration.CuratedCase,
        index: int,
        pool: list[tuple[str, calibration.Document]],
        clause: str,
    ) -> tuple[str, int, list[str], int]:
        satisfied: set[str] = set()
        spent = 0

        async def one_batch(batch: list[tuple[str, calibration.Document]]) -> None:
            nonlocal spent
            rows = [
                (identifier, document.title, document.chunks[0] if document.chunks else "")
                for identifier, document in batch
            ]
            async with gate:
                found, used = await _rate_batch(structured, case.query, clause, rows)
            spent += used
            satisfied.update(identifier for identifier, verdict in found.items() if verdict)
            missing = [item for item in batch if item[0] not in found]
            if missing:
                async with gate:
                    again, used = await _rate_batch(structured, case.query, clause, rows)
                spent += used
                satisfied.update(identifier for identifier, verdict in again.items() if verdict)

        batches = [
            pool[start : start + DOCUMENTS_PER_CALL]
            for start in range(0, len(pool), DOCUMENTS_PER_CALL)
        ]
        await asyncio.gather(*(one_batch(batch) for batch in batches))
        return case.id, index, sorted(satisfied), spent

    work: list[Any] = []
    for case in curated:
        known = documents[case.language]
        ranked = calibration.ranked(case.query, known)[:NEIGHBOURHOOD]
        wanted = sorted(set(ranked) | set(case.document_ids()))
        pool = [(identifier, known[identifier]) for identifier in wanted if identifier in known]
        for index, source in enumerate(case.sources):
            work.append(one_clause(case, index, pool, source.answers))

    results = await asyncio.gather(*work)
    cases: dict[str, Any] = {}
    for case in curated:
        cases[case.id] = {
            "query": case.query,
            "language": case.language,
            "neighbourhood": sorted(
                set(calibration.ranked(case.query, documents[case.language])[:NEIGHBOURHOOD])
                | set(case.document_ids())
            ),
            "clauses": [
                {
                    "clause": source.answers,
                    "curated": source.document,
                    "satisfied_by": sorted(
                        set(next(s for c, i, s, _ in results if c == case.id and i == index))
                        | {source.document}
                    ),
                }
                for index, source in enumerate(case.sources)
            ],
        }
    record = {
        "what": (
            "Which documents satisfy each clause of each curated question, over the documents a "
            "simulated run can reach (§32.47). The ground truth for a premature stop: a run that "
            "stopped with a clause uncovered, whatever documents it read."
        ),
        "model": settings.inference_model,
        "documents_per_call": DOCUMENTS_PER_CALL,
        "neighbourhood": NEIGHBOURHOOD,
        "cases": cases,
        "tokens": sum(spent for _, _, _, spent in results),
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(record, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    counts = {case_id: len(block["clauses"]) for case_id, block in cases.items()}
    print(  # noqa: T201 — this is a CLI
        f"judged {len(cases)} questions, {sum(counts.values())} clauses, "
        f"{record['tokens']} tokens -> {destination}"
    )
    return record


def load(path: Path | None = None) -> dict[str, Any]:
    source = path or CLAUSES_PATH
    if not source.exists():
        return {"cases": {}}
    stored: dict[str, Any] = json.loads(source.read_text(encoding="utf-8"))
    return stored


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stop_clauses", description="§32.47's per-clause answer ground truth."
    )
    parser.add_argument("command", choices=("rate",))
    parser.add_argument("--out", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.command == "rate":
        asyncio.run(rate(arguments.out or CLAUSES_PATH))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
