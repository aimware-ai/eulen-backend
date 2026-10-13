"""Completing the multi-source stop set's relevance labels with a judge model (§12.3, §32.47).

```
uv run python -m tools.stop_annotation rate
```

**Why a judge, and not just the curation.** The curated cases (`eval/stop/v1/cases.jsonl`) list
the documents a query needs, but the gold corpus is dense: a curated query's nearest neighbours
are often genuinely relevant too, and a set that labels only the curated documents *counts a run
that read one of the others as having read nothing*. Measured, that defect is large: `ar-stop-001`
("modern teaching strategies") has `ar-doc-016` and `ar-doc-048` among its nearest neighbours,
and both are real answers to it. So the labels are completed by asking a judge about **every**
document in the query's language, one batch at a time, under the criteria the curation used.

**The judge rates; the curation still governs.** A document is labelled relevant when the judge
says so **or** when it is one of the case's curated sources — the curated ones were read and
verified, so a judge that misses one is recorded as a disagreement rather than obeyed. Every
disagreement is written to `eval/stop/v1/labels.json` beside the verdicts, so a reader can see
exactly where the second rater differed and decide for themselves.

**The cost is one call per batch of documents**, batched so a 22-case set over 215 documents is
about two hundred calls rather than two thousand. The verdicts are committed as evidence: the
calibration derives its record from them deterministically, and re-running this command is what
would change them.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, Field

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
LABELS_PATH: Final = STOP_DIRECTORY / "labels.json"

DOCUMENTS_PER_CALL: Final = 16
CONCURRENCY: Final = 12
EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2

RUBRIC: Final = """\
You are labelling documents for an evaluation of a research assistant's stopping rule.

Question:
{query}

A document is RELEVANT when it states at least one finding the question asks for: a result, a
method, a definition, or a measured outcome, reported in the document's own abstract.

A document is NOT relevant when it merely shares vocabulary with the question, mentions the
topic in passing, sits in the same broad field without reporting anything on the question, or
reports something that does not bear on what is asked. Be strict: the question is what a
student asked, not the document's subject area.

For each document below return its id, whether it is relevant, and — only when relevant — the
part of the question it answers, in one short sentence.
"""


class Verdict(BaseModel):
    document: str
    relevant: bool
    answers: str = Field(default="")


class Verdicts(BaseModel):
    verdicts: list[Verdict]


def _batch_body(query: str, rows: list[tuple[str, str, str]]) -> str:
    rendered = "\n\n".join(
        f"--- document {identifier}\ntitle: {title}\nabstract: {abstract}"
        for identifier, title, abstract in rows
    )
    return RUBRIC.format(query=query) + "\n" + rendered


async def _rate_batch(
    structured: StructuredOutput, query: str, rows: list[tuple[str, str, str]]
) -> tuple[dict[str, bool], dict[str, str], int]:
    """One call's verdicts, keyed by document id, plus the tokens it consumed."""
    request = InferenceRequest(
        messages=(Message.user(_batch_body(query, rows)),),
        purpose=Purpose.CHAT,
        effort=ReasoningEffort.LOW,
    )
    result = await structured.parse(request, Verdicts)
    wanted = {identifier for identifier, _, _ in rows}
    found = {
        verdict.document: verdict for verdict in result.value.verdicts if verdict.document in wanted
    }
    relevance = {
        identifier: found[identifier].relevant for identifier in wanted if identifier in found
    }
    answers = {
        identifier: found[identifier].answers
        for identifier in wanted
        if identifier in found and found[identifier].relevant
    }
    return relevance, answers, result.usage.input_tokens + result.usage.output_tokens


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
    tokens = 0

    async def one_case(
        case: calibration.CuratedCase,
    ) -> tuple[str, dict[str, bool], dict[str, str], int]:
        pool = sorted(documents[case.language].items())
        verdicts: dict[str, bool] = {}
        answers: dict[str, str] = {}
        spent = 0

        async def one_batch(batch: list[tuple[str, calibration.Document]]) -> None:
            nonlocal spent
            rows = [
                (identifier, document.title, document.chunks[0] if document.chunks else "")
                for identifier, document in batch
            ]
            async with gate:
                relevance, part, used = await _rate_batch(structured, case.query, rows)
            spent += used
            verdicts.update(relevance)
            answers.update(part)
            # A batch the judge did not answer for is asked once more; a second miss leaves the
            # document unlabelled, which the record reports rather than guessing.
            missing = [item for item in batch if item[0] not in verdicts]
            if missing:
                async with gate:
                    again, part, used = await _rate_batch(structured, case.query, rows)
                spent += used
                for identifier, verdict in again.items():
                    verdicts.setdefault(identifier, verdict)
                for identifier, text in part.items():
                    answers.setdefault(identifier, text)

        batches = [
            pool[start : start + DOCUMENTS_PER_CALL]
            for start in range(0, len(pool), DOCUMENTS_PER_CALL)
        ]
        await asyncio.gather(*(one_batch(batch) for batch in batches))
        return case.id, verdicts, answers, spent

    results = await asyncio.gather(*(one_case(case) for case in curated))
    cases: dict[str, Any] = {}
    curated_labels: dict[str, Any] = {}
    dropped: list[str] = []
    added: list[str] = []
    unanswered: list[str] = []
    judged = 0
    for case_id, verdicts, answers, spent in results:
        tokens += spent
        curated_case = next(case for case in curated if case.id == case_id)
        chosen = set(curated_case.document_ids())
        for document in sorted(documents[curated_case.language]):
            if document not in verdicts:
                unanswered.append(f"{case_id}:{document}")
            judged += 1
        for document in sorted(chosen):
            if document in verdicts and not verdicts[document]:
                dropped.append(f"{case_id}:{document}")
        for document in sorted(verdicts):
            if verdicts[document] and document not in chosen:
                added.append(f"{case_id}:{document}")
        # The curated source is kept whatever the judge said; completeness comes from the rest.
        relevant = {document for document in verdicts if verdicts[document]} | chosen
        cases[case_id] = {
            "relevant": sorted(relevant),
            "curated": sorted(chosen),
        }
        curated_labels[case_id] = {
            "query": curated_case.query,
            "language": curated_case.language,
            "answers": {document: answers.get(document, "") for document in sorted(relevant)},
        }
    payload = {
        "what": (
            "Relevance labels for every gold document against every curated multi-source "
            "query, from a judge model under the curation's criteria (§12.3). Derived by "
            "`tools.stop_annotation.py rate`; the calibration reads it."
        ),
        "model": settings.inference_model,
        "provider": settings.inference_provider,
        "documents_per_call": DOCUMENTS_PER_CALL,
        "tokens": tokens,
        "cases": cases,
        "curated": curated_labels,
        "agreement": {
            "documents_judged": judged,
            "curated_kept_but_judged_irrelevant": dropped,
            "judge_relevant_not_curated": added,
            "unanswered": unanswered,
        },
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(  # noqa: T201 — this is a CLI
        f"judged {judged} document/query pairs, {tokens} tokens, "
        f"{len(added)} added, {len(dropped)} curated disagreements -> {destination}"
    )
    return payload


def load(path: Path | None = None) -> dict[str, Any]:
    source = path or LABELS_PATH
    if not source.exists():
        return {"cases": {}}
    stored: dict[str, Any] = json.loads(source.read_text(encoding="utf-8"))
    return stored


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stop_annotation", description="§12.3's judge-completed relevance labels."
    )
    parser.add_argument("command", choices=("rate",))
    parser.add_argument("--out", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.command == "rate":
        asyncio.run(rate(arguments.out or LABELS_PATH))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
