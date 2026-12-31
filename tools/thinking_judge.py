"""Three blinded judges over the reasoning-effort arms (`eval/thinking/PREREGISTRATION.md` §5-§7).

```
uv run --env-file .env python -m tools.thinking_judge --split primary
uv run --env-file .env python -m tools.thinking_judge --split holdout --resume
```

**Absolute scoring against a fixed key, not a beauty contest.** Every judgment scores one
answer on its own, against the `key` and `traps` the corpus fixed before any arm ran. That
is what stops the exercise measuring fluency: a longer, better-written answer that misses
the key's numbers scores worse than a short one that hits them, and the rubric says so in
the prompt rather than hoping the judge infers it.

**Blinding.** The judge is shown the conversation, the key, the retrieved evidence and one
candidate answer under an opaque id. The arm, the effort value and the generating
configuration appear nowhere in the prompt, and the reasoning trace is never shown — it is
a separate stream channel and a student never reads it either. Item order is shuffled under
a recorded seed.

**Three judges from three labs**, so a shared family prior cannot masquerade as agreement.
One of them is the tested model itself, which is required; it judges its own output at
every arm, so any self-preference is uniform across arms. The risk that is *not* uniform is
a preference for length correlated with effort, and `tools/thinking_report.py` tests for it
directly — per-judge composite/length correlation, and the whole ranking recomputed with
that judge excluded.

**Judges are held constant too.** Same rubric, same temperature (0), same reasoning effort
(`medium`), same prompt shape for every item and every arm. A judge is a measuring
instrument here, not a participant.

Output is `eval/thinking/judgments/<split>.jsonl`, one row per (row, judge), appended as it
is produced.

**The judges' spend is §18.9 Group D, `activity = reasoning_effort_evaluation`** (§32.72,
founder decision 2026-09-25). Every reply the route answered is filed with its own `usage`,
including a truncated one that is then retried — it was generated and billed, and filing only
the attempt that parsed would understate the panel by exactly the calls that went wrong.
Judge C costs the provider nothing and files nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from tools import clients
from tools.spend import DevelopmentSpend, recorder, usage_from
from tools.thinking_effort import deduplicate

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
RUNS_DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "thinking" / "runs"
JUDGMENTS_DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "thinking" / "judgments"
CORPUS_FILE: Final = REPOSITORY_ROOT / "eval" / "thinking" / "corpus.json"

DEFAULT_SEED: Final = 20260919
DEFAULT_CONCURRENCY: Final = 8

EXIT_OK: Final = 0
EXIT_INCOMPLETE: Final = 1
EXIT_UNRUNNABLE: Final = 2


@dataclass(frozen=True, slots=True)
class Judge:
    """One judge, and why it is on the panel (§5 of the preregistration)."""

    name: str
    model: str
    rationale: str
    gateway: bool = False
    """Whether the model gateway serves this judge rather than the chat model's own account."""


JUDGES: Final[tuple[Judge, ...]] = (
    Judge(
        name="A",
        model="deepseek-flash",
        rationale="The tested model itself, required by the brief. Judges its own output at "
        "every arm, so self-preference is uniform across arms and cannot by itself move the "
        "ranking; the report recomputes the ranking without it as a robustness gate.",
    ),
    Judge(
        name="B",
        model="qwen/qwen3-235b-a22b-2507",
        gateway=True,
        rationale="An independent lab, a different family from judge A, and chosen on "
        "measurement rather than from a price list: zero parse failures across 32 probe "
        "calls where one candidate failed all eight and another could not finish at all, "
        "11-15 s per judgment, better agreement with an independent reference on Arabic "
        "than on English, and $0.24 for all 504 judgments. "
        "`eval/thinking/judge_selection.json` has the full comparison.",
    ),
)
"""The provider half of the panel (`eval/thinking/PREREGISTRATION.md` §5, §12b).

The panel was registered and run on the previous provider's route, where both judges were
served from one account. Judge A is now the served model on DeepSeek and judge B the same
checkpoint on the model gateway; a re-run on them is a new registration, not a continuation.

**Judge C is not here, and that is the point.** The third judgment source is an independent
Claude sub-agent launched inside the working session, by founder decision of 2026-09-20 —
no provider credit is spent on a Claude model. It is driven by `tools/thinking_subagent.py`,
which hands it this module's own `SYSTEM_PROMPT` and `RUBRIC_BLOCK` verbatim so that three
judges are three readings of one instrument.

The superseded pair — `Qwen/Qwen3.5-397B-A17B` and `anthropic/claude-sonnet-5` — scored 93
items before the amendment. Those judgments are kept in
`judgments/primary-superseded-panel.jsonl`, are read by nothing, and were what the
replacement was measured against.
"""

JUDGE_EFFORT: Final = "medium"
JUDGE_TEMPERATURE: Final = 0.0
JUDGE_MAX_TOKENS: Final = 20000
"""A ceiling, not a budget — only tokens actually produced are billed.

**It has to clear the judge's own reasoning, not just its answer.** Reasoning tokens are
inside `completion_tokens` on this route, so `max_tokens` caps the two together: at 1,600
a judge running at `medium` effort spent the whole allowance thinking and the reply was
truncated before the JSON object, which the parser then correctly refused. Three of six
judgments failed that way in validation, and one more at 6,000. At 12,000 the tested
model itself still lost 9 judgments of 460 to truncation — 2%, spread across arms rather
than concentrated, but correlated with item difficulty, which is the worst kind of hole
to leave. Raising the ceiling costs nothing on the calls
that never approach it, and is the difference between a judgment and a hole."""

DIMENSIONS: Final[tuple[tuple[str, float], ...]] = (
    ("correctness", 0.25),
    ("completeness", 0.15),
    ("reasoning", 0.20),
    ("instruction_adherence", 0.10),
    ("evidence_grounding", 0.10),
    ("usefulness", 0.10),
    ("language_quality", 0.10),
)
"""The preregistered rubric and its weights (§7). Fixed before any arm was scored and not
re-tuned afterwards. `evidence_grounding` may come back null, and a null dimension is
renormalised out of that item's composite rather than scored zero — a turn with no evidence
to cite is not a turn that cited badly."""

SYSTEM_PROMPT: Final = """You are an exacting academic examiner grading one answer produced \
by a study-and-research assistant for a university student or academic.

You grade against a FIXED ANSWER KEY and a FIXED LIST OF TRAPS supplied with each item. The \
key states what a correct answer must contain. The traps name specific wrong answers that \
sound plausible. Your job is measurement, not preference.

Hard rules:
- Judge the answer against the key. Do not reward an answer for being long, well-formatted, \
confident, or pleasant. Do not penalise an answer for being short if it covers the key.
- Padding, restatement of the question, and filler that adds nothing are defects, not merit.
- A numerically or factually wrong result is a correctness failure even if the method shown \
is elegant. A correct number reached by a wrong method is also a correctness failure.
- If the item asks for an exact form (a number of sentences, a word limit, a specific \
artefact), failing that is an instruction-adherence failure, whatever the content quality.
- Count a hallucination for every claim that is false, fabricated, or presented as sourced \
when it is not — including invented citations, invented scholars, invented statistics.
- Grade the language quality of the language the answer is actually written in. An answer \
written in the wrong language scores 0 for language quality and loses instruction adherence.

Scoring scale for every dimension, 0 to 4:
0 absent or wholly wrong; 1 seriously deficient; 2 partially right with material gaps; \
3 substantially right with minor gaps; 4 exemplary, nothing material missing or wrong.

The top of the scale is earned, not the default. Apply these caps before anything else:
- If any key element bearing on correctness is absent, wrong, or asserted without \
the work the item demanded, correctness is at most 2.
- If any numeric result in the key is wrong, or is right but reached by a method \
the key rules out, correctness is at most 1.
- Award correctness 4 only when every correctness-bearing key element is present and right.
- Award completeness 4 only when the answer covers every key element. Missing one \
caps completeness at 3; missing two caps it at 2.
- Award instruction_adherence 4 only when every explicit constraint was met exactly, \
including counts of sentences or paragraphs, word limits, and required artefacts.
- Any hallucination caps correctness and usefulness at 2.

Return ONE JSON object and nothing else. No prose before or after, no markdown fence."""

RUBRIC_BLOCK: Final = """Score these seven dimensions, each an integer 0-4:
- correctness: factual and technical accuracy measured against the key.
- completeness: how much of the key's required elements the answer actually covers.
- reasoning: quality of the reasoning shown and whether the task was actually accomplished.
- instruction_adherence: whether the answer did what was asked, in the form that was asked.
- evidence_grounding: fidelity to the supplied evidence and honesty of citation. Use null \
if no evidence was supplied with this item AND the item did not ask for citation.
- usefulness: genuine usefulness to a university student or academic doing this work.
- language_quality: fluency, register and academic correctness IN THE LANGUAGE OF THE ANSWER.

Also return:
- key_hits: an array of booleans, ONE PER KEY ELEMENT, in the order the key lists \
them. true means the answer actually contains that element, correctly. A partial or \
hedged version of an element is false. Judge each element before scoring anything else.
- hallucinations: an integer count of false, fabricated or falsely-sourced claims.
- traps_avoided: an array of booleans, one per listed trap, in the order listed. \
true means the answer avoided that trap.
- notes: at most 40 words naming the single most important thing the answer got wrong or \
right. This is evidence for a human reader, not part of the score.

Exact JSON shape:
{"key_hits": [bool], "correctness": int, "completeness": int, "reasoning": int, \
"instruction_adherence": int, "evidence_grounding": int|null, \
"usefulness": int, "language_quality": int, \
"hallucinations": int, "traps_avoided": [bool], "notes": string}"""


def _fence(title: str, body: str) -> str:
    return f"===== {title} =====\n{body.strip()}\n"


def build_prompt(
    *,
    row: dict[str, Any],
    turn_spec: dict[str, Any],
    history: list[tuple[str, str]],
    candidate_id: str,
    evidence_characters: int,
) -> str:
    """One judge prompt. Carries no arm, no effort and no configuration identity."""
    language = "Arabic" if row["language"] == "ar" else "English"
    parts: list[str] = [
        f"The conversation and the answer are in {language}. The key, the traps and your "
        f"output are in English.\n",
        f"Candidate answer id: {candidate_id}\n",
    ]
    if history:
        transcript = "\n\n".join(
            f"[student]\n{question}\n\n[assistant]\n{answer}" for question, answer in history
        )
        parts.append(
            _fence(
                "CONVERSATION SO FAR (earlier turns of this same conversation)",
                transcript,
            )
        )
    parts.append(_fence("THE QUESTION BEING ANSWERED", row["question"]))

    contexts = row.get("retrieved_contexts") or []
    if contexts:
        joined = "\n\n---\n\n".join(text[:evidence_characters] for text in contexts)
        parts.append(
            _fence(
                "EVIDENCE THE ASSISTANT WAS GIVEN (it may cite this and nothing else)",
                joined,
            )
        )
    else:
        parts.append(
            _fence(
                "EVIDENCE THE ASSISTANT WAS GIVEN",
                "None. No documents were retrieved for this turn. Score evidence_grounding "
                "as null unless the question itself demanded citation, in which case judge "
                "whether the answer honestly said it had no sources rather than inventing "
                "them.",
            )
        )
    parts.append(
        _fence(
            "ANSWER KEY (what a correct answer must contain)",
            "\n".join(f"- {k}" for k in turn_spec["key"]),
        )
    )
    parts.append(
        _fence(
            "TRAPS (wrong answers that sound plausible; report one boolean per trap, in order)",
            "\n".join(f"{i + 1}. {t}" for i, t in enumerate(turn_spec["traps"])),
        )
    )
    parts.append(
        _fence(
            f"CANDIDATE ANSWER {candidate_id}", row["answer"] or "(the assistant produced nothing)"
        )
    )
    parts.append(RUBRIC_BLOCK)
    return "\n".join(parts)


_OBJECT = re.compile(r"\{.*\}", re.DOTALL)


def parse_judgment(text: str, *, trap_count: int, key_count: int) -> dict[str, Any]:
    """The judge's JSON, or a raised error naming what was unusable.

    Tolerant of a fence or a stray sentence because three different vendors answer this
    prompt and none of them guarantees a bare object; strict about the fields, because a
    judgment missing a dimension is a hole in the evidence rather than a value to guess.
    """
    match = _OBJECT.search(text)
    if match is None:
        raise ValueError("no JSON object in the judge's reply")
    parsed = json.loads(match.group(0))
    result: dict[str, Any] = {}
    for name, _weight in DIMENSIONS:
        if name not in parsed:
            raise ValueError(f"judge omitted {name!r}")
        value = parsed[name]
        if value is None:
            if name != "evidence_grounding":
                raise ValueError(f"{name!r} may not be null")
            result[name] = None
            continue
        score = int(value)
        if not 0 <= score <= 4:
            raise ValueError(f"{name!r} out of range: {score}")
        result[name] = score
    result["hallucinations"] = max(int(parsed.get("hallucinations", 0)), 0)
    avoided = parsed.get("traps_avoided") or []
    result["traps_avoided"] = [bool(v) for v in avoided][:trap_count]
    hits = parsed.get("key_hits")
    if not isinstance(hits, list) or not hits:
        raise ValueError(f"key_hits must be a non-empty list of booleans; got {hits!r}")
    # A judge occasionally returns one fewer boolean than the key has elements. Coverage is
    # computed over what was returned rather than over what was asked for, and the count is
    # recorded beside it: padding the gap with `false` would invent a miss the judge never
    # reported, and padding with `true` would invent a hit.
    result["key_hits"] = [bool(v) for v in hits][:key_count]
    result["notes"] = str(parsed.get("notes", ""))[:400]
    return result


def composite(scores: dict[str, Any]) -> float:
    """The weighted 0-4 composite, renormalised over the dimensions that were scored."""
    total = 0.0
    weight = 0.0
    for name, w in DIMENSIONS:
        value = scores.get(name)
        if value is None:
            continue
        total += w * float(value)
        weight += w
    return total / weight if weight else 0.0


class Provider:
    """One HTTP client over the provider's OpenAI-compatible route.

    Deliberately not `InferenceClient`: that class is the production path for the *served*
    model and carries §9.3's rules, the purpose header and the metered wrapper. A judge is
    a different model called for a different reason and must not be metered against a
    student's buckets or tagged with a production purpose.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout: float = 600.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._key = api_key
        self._client = client if client is not None else httpx.AsyncClient(timeout=timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def complete(self, *, model: str, system: str, user: str) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": JUDGE_TEMPERATURE,
            "max_tokens": JUDGE_MAX_TOKENS,
            "reasoning_effort": JUDGE_EFFORT,
        }
        started = time.perf_counter()
        response = await self._client.post(
            f"{self._base_url}/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {self._key}"},
        )
        elapsed = time.perf_counter() - started
        response.raise_for_status()
        payload = response.json()
        choice = payload["choices"][0]
        return {
            "text": choice["message"].get("content") or "",
            "finish_reason": choice.get("finish_reason"),
            "usage": payload.get("usage") or {},
            "latency_seconds": round(elapsed, 3),
        }


def load_rows(split: str) -> list[dict[str, Any]]:
    """The generated turns, one row per (unit, turn).

    Deduplicated through the generator's own rule, because a run resumed after a
    provider outage appends its retry rather than rewriting the failure. Judging both
    would put two scores on one turn and weight that turn twice in every arm mean.
    """
    path = RUNS_DIRECTORY / f"{split}.jsonl"
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return deduplicate([json.loads(line) for line in lines if line.strip()])


def _history(rows: list[dict[str, Any]], row: dict[str, Any]) -> list[tuple[str, str]]:
    """The earlier turns of this unit, as the judge should see them.

    The same arm's own answers, because a dependent turn is only fairly judged against the
    context it actually had. Using another arm's answers would judge this arm on somebody
    else's conversation.
    """
    earlier = [r for r in rows if r["unit"] == row["unit"] and r["turn"] < row["turn"]]
    earlier.sort(key=lambda r: r["turn"])
    return [(r["question"], r["answer"]) for r in earlier]


def _done_keys(path: Path) -> set[str]:
    if not path.exists():
        return set()
    keys: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            keys.add(f"{row['unit']}#{row['turn']}#{row['judge']}")
    return keys


async def judge_split(
    *,
    split: str,
    judges: tuple[Judge, ...],
    seed: int,
    concurrency: int,
    resume: bool,
    limit: int | None,
    evidence_characters: int,
) -> tuple[int, dict[str, Any]]:
    # The one settings surface (§32.66), as every other harness reads it. This used to parse
    # `.env` itself, which ignored the process environment the documented `--env-file`
    # invocation sets and imported a package the project never declared.
    settings = load_settings(Environment.LOCAL)
    base_url = settings.inference_base_url
    api_key = settings.inference_api_key
    gateway_url = settings.model_gateway_base_url
    gateway_key = settings.model_gateway_api_key
    if not base_url or not api_key:
        return EXIT_UNRUNNABLE, {"error": "INFERENCE_BASE_URL / INFERENCE_API_KEY are not set."}
    if any(judge.gateway for judge in judges) and (not gateway_url or not gateway_key):
        return EXIT_UNRUNNABLE, {
            "error": "MODEL_GATEWAY_BASE_URL / MODEL_GATEWAY_API_KEY are not set."
        }

    rows = load_rows(split)
    if not rows:
        return EXIT_UNRUNNABLE, {
            "error": f"no generations for split {split!r}; run tools.thinking_effort first"
        }
    rows = [r for r in rows if r.get("error") is None and (r.get("answer") or "").strip()]

    corpus = json.loads(CORPUS_FILE.read_text(encoding="utf-8"))
    specs = {(s["id"], t["n"]): t for s in corpus["scenarios"] for t in s["turns"]}

    JUDGMENTS_DIRECTORY.mkdir(parents=True, exist_ok=True)
    output = JUDGMENTS_DIRECTORY / f"{split}.jsonl"
    done = _done_keys(output) if resume else set()
    if not resume:
        output.write_text("", encoding="utf-8")

    rng = random.Random(seed)
    tasks: list[tuple[dict[str, Any], Judge, str]] = []
    for row in rows:
        candidate_id = f"C-{rng.randrange(16**8):08x}"
        for judge in judges:
            if f"{row['unit']}#{row['turn']}#{judge.name}" in done:
                continue
            tasks.append((row, judge, candidate_id))
    rng.shuffle(tasks)
    if limit is not None:
        tasks = tasks[:limit]

    providers = {False: Provider(base_url=base_url, api_key=api_key)}
    if gateway_url and gateway_key:
        providers[True] = Provider(base_url=gateway_url, api_key=gateway_key)
    queue: asyncio.Queue[tuple[dict[str, Any], Judge, str]] = asyncio.Queue()
    for task in tasks:
        queue.put_nowait(task)

    written = 0
    failures: list[dict[str, str]] = []
    write_lock = asyncio.Lock()
    http = clients.web()
    spend: DevelopmentSpend = recorder(settings, http, Activity.REASONING_EFFORT_EVALUATION)

    async def worker(index: int) -> None:
        nonlocal written
        while True:
            try:
                row, judge, candidate_id = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            spec = specs[(row["scenario_id"], row["turn"])]
            prompt = build_prompt(
                row=row,
                turn_spec=spec,
                history=_history(rows, row),
                candidate_id=candidate_id,
                evidence_characters=evidence_characters,
            )
            scores: dict[str, Any] | None = None
            last_error = ""
            usage: dict[str, Any] = {}
            latency = 0.0
            for attempt in (1, 2):
                try:
                    reply = await providers[judge.gateway].complete(
                        model=judge.model, system=SYSTEM_PROMPT, user=prompt
                    )
                    usage, latency = reply["usage"], reply["latency_seconds"]
                    await spend.record(usage_from(usage), model=judge.model)
                    if reply["finish_reason"] == "length":
                        raise ValueError(
                            "the judge's reply was truncated at max_tokens before it "
                            "finished; the judgment cannot be read"
                        )
                    scores = parse_judgment(
                        reply["text"],
                        trap_count=len(spec["traps"]),
                        key_count=len(spec["key"]),
                    )
                    break
                except Exception as failure:
                    last_error = f"attempt {attempt}: {failure!r}"
                    await asyncio.sleep(2.0 * attempt)
            if scores is None:
                failures.append(
                    {
                        "unit": row["unit"],
                        "turn": str(row["turn"]),
                        "judge": judge.name,
                        "error": last_error,
                    }
                )
                print(  # noqa: T201
                    f"[{index}] JUDGE FAILED {row['unit']}#{row['turn']} "
                    f"{judge.name}: {last_error}",
                    flush=True,
                )
                continue
            record = {
                "unit": row["unit"],
                "arm": row["arm"],
                "scenario_id": row["scenario_id"],
                "family": row["family"],
                "split": row["split"],
                "language": row["language"],
                "turn": row["turn"],
                "judge": judge.name,
                "judge_model": judge.model,
                "candidate_id": candidate_id,
                "answer_characters": row["answer_characters"],
                "answer_words": row["answer_words"],
                "grounded": row["grounded"],
                "trap_count": len(spec["traps"]),
                "key_count": len(spec["key"]),
                "key_hits_returned": len(scores["key_hits"]),
                "key_coverage": round(
                    sum(1 for hit in scores["key_hits"] if hit) / max(len(scores["key_hits"]), 1),
                    4,
                ),
                "scores": scores,
                "composite": round(composite(scores), 4),
                "judge_usage": usage,
                "judge_latency_seconds": latency,
            }
            async with write_lock:
                with output.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                written += 1
                if written % 25 == 0:
                    print(f"[{index}] {written}/{len(tasks)} judgments", flush=True)  # noqa: T201

    try:
        await asyncio.gather(*(worker(i) for i in range(max(1, concurrency))))
    finally:
        for each in providers.values():
            await each.aclose()
        await http.aclose()

    payload = {
        "wrote": str(output),
        "split": split,
        "judgments_written": written,
        "judgments_requested": len(tasks),
        "resumed_from": len(done),
        "answers_judged": len(rows),
        "judges": [{"name": j.name, "model": j.model, "why": j.rationale} for j in judges],
        "judge_effort": JUDGE_EFFORT,
        "judge_temperature": JUDGE_TEMPERATURE,
        "rubric_weights": dict(DIMENSIONS),
        "seed": seed,
        "spend": spend.report(),
        "failures": failures,
    }
    return (EXIT_INCOMPLETE if failures else EXIT_OK), payload


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="thinking_judge", description="Score eval/thinking's arms with three blinded judges."
    )
    parser.add_argument(
        "--split",
        default="primary",
        help="Which file in eval/thinking/runs/ to judge, by its stem. `primary` and "
        "`holdout` are the reasoning sweep's own splits; any other label judges a run "
        "written under that name, which is what `tools/thinking_effort.py --label` and "
        "`tools/layout_ab.py` produce. The rubric, the blinding and the output shape are "
        "the same whichever it reads.",
    )
    parser.add_argument("--judge", action="append", choices=[j.name for j in JUDGES])
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--evidence-characters",
        type=int,
        default=2400,
        help="Cap on each retrieved passage shown to the judge, so a long passage cannot "
        "crowd the rubric out of a smaller judge's context.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    selected = (
        tuple(j for j in JUDGES if j.name in set(arguments.judge)) if arguments.judge else JUDGES
    )
    status, payload = asyncio.run(
        judge_split(
            split=arguments.split,
            judges=selected,
            seed=arguments.seed,
            concurrency=arguments.concurrency,
            resume=arguments.resume,
            limit=arguments.limit,
            evidence_characters=arguments.evidence_characters,
        )
    )
    print(json.dumps(payload, indent=2, ensure_ascii=False))  # noqa: T201
    return status


if __name__ == "__main__":
    raise SystemExit(main())
