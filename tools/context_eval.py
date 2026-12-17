"""What a turn gets back from earlier in its own conversation, measured (§8.6, `chat/recall.py`).

```
uv run python -m tools.context_eval [--output eval/context/results-<date>.json]
uv run --env-file .env python -m tools.context_eval --live <dollars> --output <file>
```

The first is free, offline and deterministic: no provider, no database. It runs the shipping
functions (`recall.excerpts`, `recall.evidence`, `citations.verify`) over one long conversation per
language, built from the first recorded answers of `eval/gold/v2` as generated on 2026-10-22
(`eval/context/answers-2026-10-22.jsonl`) and split where compaction splits it, and asks
`eval/context/probes-v1.jsonl`'s questions about it. `eval/context/README.md` says how the probes
were made and what the numbers do not show.

**Three ways to carry the conversation are compared**, each judged by whether the exact words a
question needs are in what the model would read, and by what it costs: the verbatim tail alone,
which is what a turn had beside its summary; the tail and what is brought back; and the whole
conversation. The summary itself is not in any of them, because writing one is a model call. So the
first arm is a floor, not a measurement of the summary.

**And two ways to be wrong.** A message that asks for nothing earlier must bring nothing back:
the 100 authored turns of `eval/router/conversational-v1.jsonl`, and the recorded questions whose
subject the conversation never touched.

**The second asks the served model the same questions**, and is the only part that costs money
(`answered`): it writes each conversation's notes with the instruction compaction used before and
with the one it uses now, answers every probe from each with and without what is brought back, and
once from the whole conversation, which is the most any of them could know. An answer is right
where it holds the exact words the probe names. It stops before spending more than the given
dollars, at the catalogue's price for the hour it runs in.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import statistics
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from config import load_settings
from eulen.accounts.ledger import Purpose
from eulen.accounts.models import Language
from eulen.accounts.pricing.catalog import ModelKey, default_catalog
from eulen.chat import compaction, recall
from eulen.inference.client import InferenceRequest, answer_of
from eulen.inference.context import VERBATIM_TAIL, Profile, Turn, assemble
from eulen.inference.reasoning import effort_for
from eulen.inference.runtime import build_inference_client
from eulen.inference.tokens import count_text
from eulen.inference.wire import Message
from eulen.knowledge import citations
from eulen.knowledge.passages import Passage
from tools.paths import REPOSITORY_ROOT

logger = logging.getLogger(__name__)

ANSWERS: Final = REPOSITORY_ROOT / "eval/context/answers-2026-10-22.jsonl"
"""The answers the measurement was built and recorded on: `eval/gold/v2/answers.jsonl` as generated
on 2026-10-22 (`validation/archive-2026-10-22/generation.json`), pinned here unchanged
when that file was regenerated (2026-12-12), because the probes ask for words those answers hold."""
PROBES: Final = REPOSITORY_ROOT / "eval/context/probes-v1.jsonl"
CONVERSATIONAL: Final = REPOSITORY_ROOT / "eval/router/conversational-v1.jsonl"
LANGUAGES: Final = ("en", "ar")
THREAD_PAIRS: Final = 42
"""Recorded pairs numbered below this are the conversation; the rest are the new subjects."""


PREVIOUS_INSTRUCTION: Final = (
    "Summarise the conversation above for your own future reference. Keep what would "
    "change how you answer later: what the student is working on, decisions reached, "
    "facts established, and anything they asked you to do or avoid. Drop pleasantries "
    "and anything already superseded. Write it as compact notes, not as prose, and do "
    "not address the student — they will never see this."
)
"""What compaction asked for until 2026-12-11, kept as the arm the present one is measured
against."""


def _read(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _number(pair_id: str) -> int:
    return int(pair_id.split("-")[1])


@dataclass(frozen=True, slots=True)
class Conversation:
    """One language's long conversation, with what each of its answers cited."""

    messages: tuple[Message, ...]
    pairs: tuple[str, ...]
    cited: dict[str, tuple[Passage, ...]]

    @property
    def compacted(self) -> tuple[Message, ...]:
        return self.messages[:-VERBATIM_TAIL]

    @property
    def tail(self) -> tuple[Message, ...]:
        return self.messages[-VERBATIM_TAIL:]

    def evidence(self) -> list[recall.Cited]:
        """What the last answers that cited anything cited, as a turn would read it back."""
        recent = [pair for pair in reversed(self.pairs) if self.cited[pair]]
        return [
            recall.Cited(passage, ago)
            for ago, pair in enumerate(recent[: recall.CITED_ANSWERS])
            for passage in self.cited[pair]
        ]


def _cited(answer: dict[str, Any]) -> tuple[Passage, ...]:
    """The passages this recorded answer quoted word for word, by the product's own check."""
    held = []
    for index, context in enumerate(answer["retrieved_contexts"]):
        head, _, text = context.partition("\n")
        disclosure, _, title = head.partition(" — ")
        identifier = uuid.uuid5(uuid.NAMESPACE_OID, f"{answer['pair_id']}:{index}")
        held.append(
            Passage(
                chunk_id=identifier,
                document_id=identifier,
                document_title=title,
                text=text,
                disclosure=disclosure.partition(") ")[2],
                score=0.0,
            )
        )
    checked = citations.verify(
        answer["answer"], held, {passage.chunk_id: (passage.text, None) for passage in held}
    )
    proved = {citation.chunk_id for citation in checked.citations if citation.verified}
    return tuple(passage for passage in held if passage.chunk_id in proved)


def conversation(language: str) -> Conversation:
    answers = [
        answer
        for answer in _read(ANSWERS)
        if answer["language"] == language and _number(answer["pair_id"]) < THREAD_PAIRS
    ]
    return Conversation(
        messages=tuple(
            message
            for answer in answers
            for message in (Message.user(answer["question"]), Message.assistant(answer["answer"]))
        ),
        pairs=tuple(answer["pair_id"] for answer in answers),
        cited={answer["pair_id"]: _cited(answer) for answer in answers},
    )


def _tokens(messages: Sequence[Message]) -> int:
    return sum(count_text(message.content) for message in messages)


def coverage(language: str, split: str) -> dict[str, Any]:
    """How often the exact words a question needs are in front of the model, by arm."""
    held = conversation(language)
    probes = [p for p in _read(PROBES) if p["language"] == language and p["split"] == split]
    whole = "\n".join(message.content for message in held.messages)
    tail = "\n".join(message.content for message in held.tail)
    blocks = [recall.excerpts(probe["question"], (), held.compacted) or "" for probe in probes]
    return {
        "probes": len(probes),
        "found": {
            "tail": sum(probe["needle"] in tail for probe in probes),
            "recall": sum(
                probe["needle"] in tail or probe["needle"] in block
                for probe, block in zip(probes, blocks, strict=True)
            ),
            "whole": sum(probe["needle"] in whole for probe in probes),
        },
        "missed": [
            probe["id"]
            for probe, block in zip(probes, blocks, strict=True)
            if probe["needle"] not in tail and probe["needle"] not in block
        ],
        "tokens": {
            "tail": _tokens(held.tail),
            "recall": round(_tokens(held.tail) + statistics.mean(map(count_text, blocks))),
            "whole": _tokens(held.messages),
        },
    }


def restraint(language: str) -> dict[str, Any]:
    """How often a message that needs nothing earlier brought something back anyway."""
    held = conversation(language)
    sets = {
        "conversational": [c["text"] for c in _read(CONVERSATIONAL) if c["language"] == language],
        "new_subject": [
            answer["question"]
            for answer in _read(ANSWERS)
            if answer["language"] == language and _number(answer["pair_id"]) >= THREAD_PAIRS
        ],
    }
    cited = held.evidence()
    result: dict[str, Any] = {}
    for name, messages in sets.items():
        blocks = [recall.excerpts(message, (), held.compacted) for message in messages]
        carried = [recall.evidence(message, (), cited) for message in messages]
        result[name] = {
            "messages": len(messages),
            "excerpts_shown": sum(block is not None for block in blocks),
            "evidence_shown": sum(bool(passages) for passages in carried),
            "average_tokens": round(
                statistics.mean(
                    count_text(block or "") + sum(count_text(p.text) for p in passages)
                    for block, passages in zip(blocks, carried, strict=True)
                ),
                1,
            ),
        }
    return result


def evidence(language: str) -> dict[str, Any]:
    """How often a question about an answer gets back the passage that answer quoted, over the
    probes whose answer is recent enough to be looked through and quoted anything."""
    held = conversation(language)
    cited = held.evidence()
    within = {entry.passage.chunk_id for entry in cited}
    asked = [
        probe
        for probe in _read(PROBES)
        if probe["language"] == language
        and within & {passage.chunk_id for passage in held.cited[probe["about"]]}
    ]
    right = shown = total = 0
    for probe in asked:
        wanted = {passage.chunk_id for passage in held.cited[probe["about"]]}
        found = [passage.chunk_id for passage in recall.evidence(probe["question"], (), cited)]
        right += bool(wanted & set(found))
        shown += len(wanted & set(found))
        total += len(found)
    return {
        "probes": len(asked),
        "source_back": right,
        "passages_shown": total,
        "passages_from_that_answer": shown,
    }


def short_thread(language: str) -> dict[str, Any]:
    """The same two questions of a conversation that has only begun: one answer, and what it
    cited. Each probe follows the answer it is about; each other message follows every third."""
    held = conversation(language)
    answers = [pair for pair in held.pairs if held.cited[pair]]
    asked = [
        probe
        for probe in _read(PROBES)
        if probe["language"] == language and probe["about"] in answers
    ]

    def back(message: str, pair: str) -> bool:
        cited = [recall.Cited(passage, 0) for passage in held.cited[pair]]
        return bool(recall.evidence(message, (), cited))

    others = [c["text"] for c in _read(CONVERSATIONAL) if c["language"] == language] + [
        answer["question"]
        for answer in _read(ANSWERS)
        if answer["language"] == language and _number(answer["pair_id"]) >= THREAD_PAIRS
    ]
    return {
        "probes": len(asked),
        "source_back": sum(back(probe["question"], probe["about"]) for probe in asked),
        "other_messages": len(others) * len(answers[::3]),
        "evidence_shown": sum(back(message, pair) for message in others for pair in answers[::3]),
    }


def latency(language: str) -> dict[str, float]:
    """Milliseconds to look through the whole conversation once, on this machine."""
    held = conversation(language)
    taken = []
    for probe in _read(PROBES):
        if probe["language"] == language:
            started = time.perf_counter()
            recall.excerpts(probe["question"], (), held.compacted)
            taken.append((time.perf_counter() - started) * 1_000)
    return {"median_ms": round(statistics.median(taken), 1), "longest_ms": round(max(taken), 1)}


def measure() -> dict[str, Any]:
    return {
        language: {
            "coverage": {split: coverage(language, split) for split in ("tune", "held_out")},
            "restraint": restraint(language),
            "evidence": evidence(language),
            "short_thread": short_thread(language),
            "latency": latency(language),
        }
        for language in LANGUAGES
    }


def says(answer: str, needle: str) -> bool:
    """Whether `answer` holds `needle` as words of its own, so `20` is not found in `2015`
    nor `ROSS` in `across`. An Arabic word may carry an attached particle, and is found with it."""
    return (
        re.search(rf"(?<![a-z0-9]){re.escape(needle.casefold())}(?![a-z0-9])", answer.casefold())
        is not None
    )


class SpendLimitError(RuntimeError):
    """The next call could not be made within the dollars this run was given."""


async def answered(limit: Decimal) -> dict[str, Any]:
    """Every probe answered by the served model from each way of carrying the conversation."""
    settings = load_settings()
    if settings.inference_model is None:
        raise RuntimeError("INFERENCE_MODEL is not configured")
    client = build_inference_client(settings)
    started = datetime.now(UTC)
    price = default_catalog().model_price(
        ModelKey(
            provider=settings.inference_provider,
            model=settings.inference_model,
            service_tier=settings.inference_service_tier,
        ),
        started,
    )
    spent = Decimal(0)

    async def ask(messages: Sequence[Message], purpose: Purpose) -> tuple[str, int]:
        nonlocal spent
        if spent >= limit:
            raise SpendLimitError(f"${spent:.4f} of ${limit} spent")
        completion = await client.complete(
            InferenceRequest(
                messages=tuple(messages),
                purpose=purpose,
                effort=effort_for(purpose, "none", client.levels),
            )
        )
        usage = completion.usage
        spent += price.cost_usd(
            input_tokens=usage.input_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            output_tokens=usage.output_tokens,
        )
        return answer_of(completion), usage.input_tokens + usage.cached_input_tokens

    rows: list[dict[str, Any]] = []
    notes: dict[str, dict[str, str]] = {}
    for language in LANGUAGES:
        held = conversation(language)
        notes[language] = {}
        for name, instruction in (
            ("before", PREVIOUS_INSTRUCTION),
            ("now", compaction.COMPACTION_INSTRUCTION),
        ):
            notes[language][name], _ = await ask(
                (*held.compacted, Message.user(instruction)), Purpose.COMPACTION
            )
        for probe in (p for p in _read(PROBES) if p["language"] == language):
            block = recall.excerpts(probe["question"], (), held.compacted)
            arms: dict[str, tuple[Sequence[Message], str | None, str | None]] = {
                "notes_before": (held.tail, notes[language]["before"], None),
                "notes_before_and_recall": (held.tail, notes[language]["before"], block),
                "notes_now": (held.tail, notes[language]["now"], None),
                "notes_now_and_recall": (held.tail, notes[language]["now"], block),
                "whole": (held.messages, None, None),
            }
            for arm, (history, summary, recalled) in arms.items():
                assembled = assemble(
                    language=Language(language),
                    profile=Profile(),
                    memories=(),
                    history_messages=history,
                    turn=Turn(content=probe["question"]),
                    budget=settings.context_budget_tokens,
                    summary=summary,
                    recalled=recalled,
                )
                answer, read = await ask(assembled.messages, Purpose.CHAT)
                rows.append(
                    {
                        "probe": probe["id"],
                        "split": probe["split"],
                        "arm": arm,
                        "right": says(answer, probe["needle"]),
                        "input_tokens": read,
                        "answer": answer,
                    }
                )
        logger.info("%s answered; $%.4f spent", language, spent)
    return {
        "started": started.isoformat(timespec="seconds"),
        "model": settings.inference_model,
        "cost_usd": str(spent.quantize(Decimal("0.0001"))),
        "right": {
            language: {
                arm: sum(
                    row["right"] for row in rows if row["arm"] == arm and language in row["probe"]
                )
                for arm in dict.fromkeys(row["arm"] for row in rows)
            }
            for language in LANGUAGES
        },
        "notes_tokens": {
            language: {name: count_text(text) for name, text in written.items()}
            for language, written in notes.items()
        },
        "notes": notes,
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--output", type=Path)
    parser.add_argument("--live", type=Decimal, metavar="DOLLARS")
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    result = measure() if arguments.live is None else asyncio.run(answered(arguments.live))
    written = json.dumps(result, indent=2, ensure_ascii=False)
    logger.info("%s", written)
    if arguments.output is not None:
        arguments.output.write_text(written + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
