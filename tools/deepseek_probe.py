"""The 2026-12-15 measurements of DeepSeek's newer features, run through `tools.reservation_probe`.

```
uv run --frozen python -m tools.reservation_probe run --out eval/reservations/probe/<run> \\
    --budget-usd 0.50 --cases tokenizer,titles,search
```

**Spends money. Only ever dispatched by CI's `reservation_probe` input, with an approved cap.** Each
case uses that tool's `Probe`, so every chat request is held at its worst case before it leaves and
journalled with what came back.

- `tokenizer`: does Eulen's counter (DeepSeek's published tokenizer, `eulen.inference.tokens`)
  count exactly what the route bills? Requests of every layout Eulen sends — one message, a
  system prompt, a multi-turn history, tools offered, a tool call and its result — are sent at
  `max_tokens` 1 and at each reasoning level, and the route's `prompt_tokens` is compared with
  `tokens.count_prompt`.
- `titles`: DeepSeek's built-in conversation title (`title: {"enabled": true}`) against Eulen's
  own title call (`eulen/chat/titles.py`), on the same first turns: what each wrote, whether it is
  in the student's language and inside six words, how long the built-in one held the stream open
  after the answer, and which one a blind judge prefers.
- `search`: DeepSeek's Search API on the same English and Arabic questions, for status, result count
  and latency.
"""

from __future__ import annotations

import json
import random
import time
import unicodedata
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from eulen.accounts.models import Language
from eulen.chat import titles
from eulen.inference.prompt import region_a
from eulen.inference.tokens import count_prompt, count_text
from eulen.inference.wire import Message, ToolCall

if TYPE_CHECKING:
    from tools.reservation_probe import Probe

TOKENIZER_TEXTS_PER_LANGUAGE: Final = 20
TITLE_SCENARIOS: Final = 8
TITLE_ANSWER_TOKENS: Final = 1_200
TITLE_TOKENS: Final = 64
JUDGE_TOKENS: Final = 8
SEARCH_PRICE_USD: Final = Decimal("0.00075")
"""One successful Search API call, as DeepSeek lists it ($0.75 per 1,000)."""

JUDGE_PROMPT: Final = (
    "A student started a conversation with this message:\n\n{question}\n\n"
    "Two titles were written for the conversation. A good title is in the language the student "
    "wrote in, at most six words, says what the student is working on, and has no quotation "
    "marks, prefix or trailing punctuation.\n\nA: {first}\nB: {second}\n\n"
    "Reply with exactly one of: A, B, TIE."
)


def _texts(corpus: Path, language: str, limit: int) -> list[str]:
    found: list[str] = []
    for line in corpus.read_text(encoding="utf-8").splitlines():
        document = json.loads(line)
        if document["language"] != language:
            continue
        for chunk in document["chunks"]:
            found.append(str(chunk["text"]) if isinstance(chunk, dict) else str(chunk))
            if len(found) >= limit:
                return found
    return found


FRAMING_TOOL: Final = {
    "type": "function",
    "function": {
        "name": "search",
        "description": "Search the student's library for passages about a topic.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "What to look for."}},
            "required": ["query"],
        },
    },
}
"""A tool declaration shaped like production's, for measuring what offering one costs."""


async def tokenizer(probe: Probe, corpus: Path) -> dict[str, Any]:
    """Whether Eulen's counter (DeepSeek's published tokenizer, `eulen.inference.tokens`) counts
    exactly what the route bills, and what the route adds around the text.

    Every request is sent at `max_tokens` 1, and the route's `prompt_tokens` is compared with
    `tokens.count_prompt`: the counter is exact when they agree on every row. `framing` is what the
    route billed beyond the text of each message, by layout and reasoning level, which is what
    the counter's framing constants are read from."""
    from tools.reservation_probe import wire_body

    rows: list[dict[str, Any]] = []
    english = _texts(corpus, "en", TOKENIZER_TEXTS_PER_LANGUAGE)
    arabic = _texts(corpus, "ar", TOKENIZER_TEXTS_PER_LANGUAGE)
    short = ["Hello!", "مرحبا", "x", "3.14", "Mitosis vs meiosis?", "ما الفرق بين الانقسامين؟"]
    call = ToolCall(id="call_0", name="search", arguments='{"query": "mitosis"}')
    layouts: list[tuple[str, str, list[Message], tuple[dict[str, Any], ...], tuple[str, ...]]] = []
    for language, texts in (("en", english), ("ar", arabic), ("short", short)):
        for text in texts:
            levels: tuple[str, ...] = (
                ("none", "low", "high", "max") if language == "short" else ("none",)
            )
            layouts.append(("user", language, [Message.user(text)], (), levels))
    for language in (Language.EN, Language.AR):
        system = region_a(language)
        question = english[0] if language is Language.EN else arabic[0]
        layouts.append(
            ("system+user", language.value, [system, Message.user(question)], (), ("none",))
        )
        layouts.append(
            (
                "system+user+assistant+user",
                language.value,
                [
                    system,
                    Message.user(question),
                    Message.assistant(short[0]),
                    Message.user(short[1]),
                ],
                (),
                ("none", "high"),
            )
        )
    layouts.append(
        ("user+tools", "short", [Message.user(short[4])], (FRAMING_TOOL,), ("none", "high"))
    )
    layouts.append(
        (
            "user+tools+call+result",
            "short",
            [
                Message.user(short[4]),
                Message.assistant("", tool_calls=(call,)),
                Message.tool_result(tool_call_id=call.id, content=english[1]),
            ],
            (FRAMING_TOOL,),
            ("none", "high"),
        )
    )
    for layout, language, messages, tools, levels in layouts:
        for level in levels:
            body = wire_body(messages, level=level, max_tokens=1)
            if tools:
                body["tools"] = list(tools)
            seen = await probe.complete("tokenizer", body)
            if seen.usage is None:
                rows.append(
                    {"layout": layout, "language": language, "level": level, "status": seen.status}
                )
                continue
            billed = int(seen.usage["prompt_tokens"])
            written = sum(count_text(message["content"]) for message in body["messages"])
            rows.append(
                {
                    "layout": layout,
                    "language": language,
                    "level": level,
                    "messages": len(messages),
                    "billed": billed,
                    "text": written,
                    "framing": billed - written,
                    "counted": count_prompt(body["messages"], tools, effort=level),
                }
            )
    measured = [row for row in rows if "billed" in row]
    framing: dict[str, list[int]] = {}
    for row in measured:
        framing.setdefault(f"{row['layout']}|{row['level']}", []).append(int(row["framing"]))
    return {
        "rows": rows,
        "framing": {key: sorted(set(values)) for key, values in framing.items()},
        "exact": bool(measured) and all(row["counted"] == row["billed"] for row in measured),
        "counted_minus_billed": sorted(
            {int(row["counted"]) - int(row["billed"]) for row in measured}
        ),
    }


def arabic_share(text: str) -> float:
    letters = [character for character in text if character.isalpha()]
    if not letters:
        return 0.0
    arabic = sum(1 for character in letters if "ARABIC" in unicodedata.name(character, ""))
    return arabic / len(letters)


def _assessed(raw: str | None, language: Language) -> dict[str, Any]:
    cleaned = titles.clean(raw) if raw else None
    share = arabic_share(cleaned or "")
    return {
        "raw": raw,
        "cleaned": cleaned,
        "words": len(cleaned.split()) if cleaned else 0,
        "in_language": cleaned is not None
        and ((share > 0.5) if language is Language.AR else (share < 0.1)),
        "within_six_words": cleaned is not None and len(cleaned.split()) <= 6,
        "changed_by_clean": cleaned is not None and raw is not None and cleaned != raw.strip(),
    }


async def _titled_answer(
    probe: Probe, messages: Sequence[Message]
) -> tuple[str, str | None, float | None, Mapping[str, Any] | None]:
    """A first answer streamed with the built-in title on: the answer, the title, and how long the
    stream stayed open after the answer's last token."""
    from tools.reservation_probe import provider_cost, wire_body

    body = wire_body(messages, level="none", max_tokens=TITLE_ANSWER_TOKENS, stream=True)
    body["title"] = {"enabled": True}
    worst = probe._hold(body)
    probe.journal.write("request", case="titles", body=body, held_usd=str(worst))
    answer: list[str] = []
    title: str | None = None
    usage: Mapping[str, Any] | None = None
    last_content: float | None = None
    async with probe.client.stream(
        "POST",
        probe._url("https://api.deepseek.com", "/chat/completions"),
        headers=probe._headers(probe.deepseek_key),
        json=body,
    ) as response:
        async for line in response.aiter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            chunk = json.loads(line.removeprefix("data: "))
            if chunk.get("usage"):
                usage = chunk["usage"]
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    answer.append(str(delta["content"]))
                    last_content = time.monotonic()
                if delta.get("title"):
                    title = str(delta["title"])
        ended = time.monotonic()
    probe.journal.write(
        "stream_end", case="titles", status=response.status_code, title=title, usage=usage
    )
    if usage is not None:
        probe.spend.settle(worst, provider_cost(probe.price, usage))
        await probe._file("titles", usage)
    held_open = None if last_content is None else round(ended - last_content, 3)
    return "".join(answer), title, held_open, usage


async def title_comparison(
    probe: Probe, scenarios: Sequence[tuple[str, Language]]
) -> dict[str, Any]:
    """The built-in title against Eulen's title call, on the same first turns."""
    from tools.reservation_probe import wire_body

    rng = random.Random(20261215)
    rows: list[dict[str, Any]] = []
    for question, language in scenarios[: TITLE_SCENARIOS * 2]:
        answer, built_in, held_open, _ = await _titled_answer(
            probe, [region_a(language), Message.user(question)]
        )
        own = await probe.complete(
            "titles",
            wire_body(
                list(
                    titles.request_messages(
                        (region_a(language), Message.user(question), Message.assistant(answer))
                    )
                ),
                level="low",
                max_tokens=TITLE_TOKENS * 16,
            ),
        )
        built_in_assessed = _assessed(built_in, language)
        own_assessed = _assessed(own.answer or None, language)
        order = rng.random() < 0.5
        first, second = (
            (built_in_assessed, own_assessed) if order else (own_assessed, built_in_assessed)
        )
        verdict = await probe.complete(
            "titles",
            wire_body(
                [
                    Message.user(
                        JUDGE_PROMPT.format(
                            question=question,
                            first=first["cleaned"] or "(none)",
                            second=second["cleaned"] or "(none)",
                        )
                    )
                ],
                level="none",
                max_tokens=JUDGE_TOKENS,
            ),
        )
        said = (verdict.answer or "").strip().upper()
        preferred = (
            "tie"
            if said.startswith("TIE") or said[:1] not in ("A", "B")
            else ("built_in" if (said[:1] == "A") == order else "eulen")
        )
        rows.append(
            {
                "language": language.value,
                "question": question,
                "built_in": built_in_assessed,
                "built_in_held_open_seconds": held_open,
                "eulen": own_assessed,
                "eulen_output_tokens": None
                if own.usage is None
                else own.usage["completion_tokens"],
                "eulen_input_tokens": None if own.usage is None else own.usage["prompt_tokens"],
                "judge": preferred,
            }
        )

    def share(arm: str, key: str) -> float:
        return round(sum(1 for row in rows if row[arm][key]) / len(rows), 3) if rows else 0.0

    waits = sorted(
        row["built_in_held_open_seconds"]
        for row in rows
        if row["built_in_held_open_seconds"] is not None
    )
    return {
        "rows": rows,
        "built_in_present": round(
            sum(1 for row in rows if row["built_in"]["cleaned"]) / max(len(rows), 1), 3
        ),
        "built_in_in_language": share("built_in", "in_language"),
        "eulen_in_language": share("eulen", "in_language"),
        "built_in_within_six_words": share("built_in", "within_six_words"),
        "eulen_within_six_words": share("eulen", "within_six_words"),
        "judge": {
            arm: sum(1 for row in rows if row["judge"] == arm)
            for arm in ("built_in", "eulen", "tie")
        },
        "built_in_held_open_seconds": {
            "median": waits[len(waits) // 2] if waits else None,
            "max": waits[-1] if waits else None,
        },
    }


async def search(probe: Probe, scenarios: Sequence[tuple[str, Language]]) -> dict[str, Any]:
    """DeepSeek's Search API on the turns' own questions: status, results and latency."""
    rows: list[dict[str, Any]] = []
    for question, language in scenarios[: TITLE_SCENARIOS * 2]:
        probe.spend.hold(SEARCH_PRICE_USD)
        started = time.monotonic()
        response = await probe.client.post(
            probe._url("https://api.deepseek.com", "/v1/tools/search"),
            headers=probe._headers(probe.deepseek_key),
            json={"query": question[:128], "count": 5},
        )
        elapsed = round(time.monotonic() - started, 3)
        payload = response.json() if response.content else {}
        results = payload.get("results") if isinstance(payload, dict) else None
        probe.journal.write(
            "response",
            case="search",
            status=response.status_code,
            body={
                "results": len(results) if isinstance(results, list) else None,
                "error": payload.get("error") if isinstance(payload, dict) else None,
            },
        )
        billed = response.status_code == 200 and bool(results)
        probe.spend.settle(SEARCH_PRICE_USD, SEARCH_PRICE_USD if billed else Decimal(0))
        rows.append(
            {
                "language": language.value,
                "status": response.status_code,
                "results": len(results) if isinstance(results, list) else 0,
                "seconds": elapsed,
                "top_urls": [str(item.get("url")) for item in (results or [])[:3]],
            }
        )
    latencies = sorted(row["seconds"] for row in rows)
    return {
        "rows": rows,
        "answered": sum(1 for row in rows if row["status"] == 200 and row["results"]),
        "p50_seconds": latencies[len(latencies) // 2] if latencies else None,
        "p95_seconds": latencies[int(len(latencies) * 0.95) - 1] if latencies else None,
    }


__all__ = ["search", "title_comparison", "tokenizer"]
