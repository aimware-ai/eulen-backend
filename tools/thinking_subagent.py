"""Judge C: blinded packets for an independent Claude sub-agent, and the way back in.

```
uv run python -m tools.thinking_subagent emit   --split primary
uv run python -m tools.thinking_subagent ingest --split primary
```

**Why a sub-agent rather than a third purchased model.** Founder decision, 2026-09-20
(`eval/thinking/PREREGISTRATION.md` §12b): the third judgment source is an independent
Claude sub-agent launched inside the working session, and no DeepInfra credit is spent on
a Claude model. It costs nothing on the provider, and it is genuinely independent of both
DeepInfra-hosted judges.

**Blinding is structural here, not a promise.** A packet carries an opaque `candidate_id`
and nothing else that could identify an arm: no effort value, no arm name, no unit key, no
ordering by arm, no token counts, no latency. The map from `candidate_id` back to
`(unit, turn)` lives in `manifest.json`, which the sub-agent is never given and never reads
— `ingest` is what joins them, after the scores exist. Items are shuffled across arms and
languages under a recorded seed, so neither position nor neighbourhood leaks the arm.

**The rubric travels inside the packet, verbatim.** Judge C grades against the same system
prompt and the same rubric block as judges A and B, byte for byte from
`tools/thinking_judge.py`, so three judges are three readings of one instrument rather than
three instruments. A sub-agent that received a paraphrase would be measuring something else.

**A stratified subsample, and why that is enough.** §12b fixes it at 24 items per arm, 12
per language per arm. A third rater over a subsample is what establishes inter-judge
reliability and what the robustness gate needs; `eval/gold/v1/validation/` settled the
Arabic judge gate the same way, with a second rater over 40 of 212 samples.
"""

from __future__ import annotations

import argparse
import json
import random
from collections import defaultdict
from pathlib import Path
from typing import Any, Final

from tools.thinking_effort import deduplicate
from tools.thinking_judge import (
    DIMENSIONS,
    RUBRIC_BLOCK,
    SYSTEM_PROMPT,
    composite,
    parse_judgment,
)

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
THINKING: Final = REPOSITORY_ROOT / "eval" / "thinking"
SUBAGENT: Final = THINKING / "subagent"

JUDGE_NAME: Final = "C"
JUDGE_MODEL: Final = "claude-subagent"

PER_ARM: Final = 24
PER_ARM_PER_LANGUAGE: Final = PER_ARM // 2
BATCH_SIZE: Final = 21
SEED: Final = 20260920
EVIDENCE_CHARACTERS: Final = 2400


def _read(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _corpus() -> dict[tuple[str, int], dict[str, Any]]:
    corpus = json.loads((THINKING / "corpus.json").read_text(encoding="utf-8"))
    return {(s["id"], t["n"]): t for s in corpus["scenarios"] for t in s["turns"]}


def select(
    rows: list[dict[str, Any]], *, seed: int, exclude: frozenset[str] = frozenset()
) -> list[dict[str, Any]]:
    """The stratified subsample: `PER_ARM_PER_LANGUAGE` items per (arm, language).

    Stratified rather than simply random, because a random draw at this size can leave an
    arm with four items in one language and twenty in the other, and a reliability figure
    computed over that is a figure about the draw.

    `exclude` drops whole scenarios before the draw, so the strata stay balanced across the
    scenarios that remain. It exists for one measured reason, recorded in
    `PREREGISTRATION.md` §12c: a Claude sub-agent's request-level safety filter refuses some
    legitimate biomedical academic content, and the refusal kills the agent rather than the
    item, taking every other answer in the batch with it. Excluding the affected scenarios
    from **judge C's subsample only** is the narrowest available response. It changes
    nothing about the deciding composite, which is judges A and B over every item.
    """
    rng = random.Random(seed)
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row["scenario_id"] in exclude:
            continue
        if row.get("error") is None and (row.get("answer") or "").strip():
            buckets[(row["arm"], row["language"])].append(row)
    chosen: list[dict[str, Any]] = []
    for key in sorted(buckets):
        pool = sorted(buckets[key], key=lambda r: (r["scenario_id"], r["turn"]))
        rng.shuffle(pool)
        chosen.extend(pool[:PER_ARM_PER_LANGUAGE])
    rng.shuffle(chosen)
    return chosen


def build_item(
    row: dict[str, Any],
    *,
    spec: dict[str, Any],
    history: list[tuple[str, str]],
    candidate_id: str,
) -> dict[str, Any]:
    """One blinded item. Every field here is one a judge needs; nothing else is included."""
    contexts = [text[:EVIDENCE_CHARACTERS] for text in (row.get("retrieved_contexts") or [])]
    return {
        "candidate_id": candidate_id,
        "language": "Arabic" if row["language"] == "ar" else "English",
        "conversation_so_far": [
            {"student": question, "assistant": answer} for question, answer in history
        ],
        "question": row["question"],
        "evidence_supplied": contexts,
        "answer_key": spec["key"],
        "traps": spec["traps"],
        "candidate_answer": row["answer"],
    }


def emit(
    split: str, *, seed: int, batch_size: int, exclude: frozenset[str] = frozenset()
) -> dict[str, Any]:
    rows = deduplicate(_read(THINKING / "runs" / f"{split}.jsonl"))
    if not rows:
        return {"error": f"no generations for split {split!r}"}
    specs = _corpus()
    by_unit: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_unit[row["unit"]].append(row)

    selected = select(rows, seed=seed, exclude=exclude)
    rng = random.Random(seed)
    manifest: dict[str, dict[str, Any]] = {}
    items: list[dict[str, Any]] = []
    for row in selected:
        candidate_id = f"X-{rng.randrange(16**10):010x}"
        earlier = sorted(
            (r for r in by_unit[row["unit"]] if r["turn"] < row["turn"]),
            key=lambda r: r["turn"],
        )
        items.append(
            build_item(
                row,
                spec=specs[(row["scenario_id"], row["turn"])],
                history=[(r["question"], r["answer"]) for r in earlier],
                candidate_id=candidate_id,
            )
        )
        manifest[candidate_id] = {
            "unit": row["unit"],
            "turn": row["turn"],
            "scenario_id": row["scenario_id"],
            "family": row["family"],
            "split": row["split"],
            "language": row["language"],
            "arm": row["arm"],
            "answer_characters": row["answer_characters"],
            "answer_words": row["answer_words"],
            "grounded": row["grounded"],
            "trap_count": len(specs[(row["scenario_id"], row["turn"])]["traps"]),
            "key_count": len(specs[(row["scenario_id"], row["turn"])]["key"]),
        }

    directory = SUBAGENT / split
    directory.mkdir(parents=True, exist_ok=True)
    for stale in directory.glob("batch-*.json"):
        stale.unlink()
    batches: list[str] = []
    for index in range(0, len(items), batch_size):
        batch = items[index : index + batch_size]
        number = index // batch_size + 1
        path = directory / f"batch-{number:02d}.json"
        path.write_text(
            json.dumps(
                {
                    "_what": "Blinded academic answers to grade. Every field you need is "
                    "here; nothing identifies the configuration that produced an answer, "
                    "and nothing should be inferred about it.",
                    "instructions": SYSTEM_PROMPT,
                    "rubric": RUBRIC_BLOCK,
                    "output_shape": {
                        "write_to": f"eval/thinking/subagent/{split}/scores-{number:02d}.json",
                        "format": "A JSON array with one object per item, each carrying "
                        "`candidate_id` and the exact JSON shape the rubric specifies.",
                    },
                    "items": batch,
                },
                indent=1,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        batches.append(str(path.relative_to(REPOSITORY_ROOT)).replace("\\", "/"))

    (directory / "manifest.json").write_text(
        json.dumps({"seed": seed, "items": manifest}, indent=1, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    per_arm: dict[str, int] = defaultdict(int)
    for entry in manifest.values():
        per_arm[f"{entry['arm']}/{entry['language']}"] += 1
    return {
        "split": split,
        "items": len(items),
        "excluded_scenarios": sorted(exclude),
        "batches": batches,
        "per_arm_language": dict(sorted(per_arm.items())),
        "seed": seed,
        "manifest": str((directory / "manifest.json").relative_to(REPOSITORY_ROOT)).replace(
            "\\", "/"
        ),
    }


def ingest(split: str) -> dict[str, Any]:
    """Join the sub-agents' scores back onto the run, as judge C.

    Validated through `tools/thinking_judge.parse_judgment`, the same function that
    validates judges A and B: a score that would have been refused from a model is refused
    from a sub-agent too.
    """
    directory = SUBAGENT / split
    manifest_path = directory / "manifest.json"
    if not manifest_path.exists():
        return {"error": f"no manifest for split {split!r}; run `emit` first"}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))["items"]

    written = 0
    failures: list[dict[str, str]] = []
    seen: set[str] = set()
    output = THINKING / "judgments" / f"{split}.jsonl"
    output.parent.mkdir(parents=True, exist_ok=True)
    existing = {f"{r['unit']}#{r['turn']}#{r['judge']}" for r in _read(output)}

    with output.open("a", encoding="utf-8") as handle:
        for path in sorted(directory.glob("scores-*.json")):
            try:
                scored = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as error:
                failures.append({"file": path.name, "error": repr(error)})
                continue
            for entry in scored:
                candidate_id = str(entry.get("candidate_id", ""))
                known = manifest.get(candidate_id)
                if known is None:
                    failures.append({"file": path.name, "error": f"unknown id {candidate_id!r}"})
                    continue
                if candidate_id in seen:
                    failures.append({"file": path.name, "error": f"duplicate id {candidate_id!r}"})
                    continue
                seen.add(candidate_id)
                key = f"{known['unit']}#{known['turn']}#{JUDGE_NAME}"
                if key in existing:
                    continue
                try:
                    scores = parse_judgment(
                        json.dumps(entry, ensure_ascii=False),
                        trap_count=known["trap_count"],
                        key_count=known["key_count"],
                    )
                except (ValueError, KeyError, TypeError) as error:
                    failures.append({"file": path.name, "id": candidate_id, "error": repr(error)})
                    continue
                handle.write(
                    json.dumps(
                        {
                            "unit": known["unit"],
                            "arm": known["arm"],
                            "scenario_id": known["scenario_id"],
                            "family": known["family"],
                            "split": known["split"],
                            "language": known["language"],
                            "turn": known["turn"],
                            "judge": JUDGE_NAME,
                            "judge_model": JUDGE_MODEL,
                            "candidate_id": candidate_id,
                            "answer_characters": known["answer_characters"],
                            "answer_words": known["answer_words"],
                            "grounded": known["grounded"],
                            "trap_count": known["trap_count"],
                            "key_count": known["key_count"],
                            "key_hits_returned": len(scores["key_hits"]),
                            "key_coverage": round(
                                sum(1 for hit in scores["key_hits"] if hit)
                                / max(len(scores["key_hits"]), 1),
                                4,
                            ),
                            "scores": scores,
                            "composite": round(composite(scores), 4),
                            "judge_usage": {},
                            "judge_latency_seconds": None,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                written += 1

    missing = sorted(set(manifest) - seen)
    return {
        "split": split,
        "ingested": written,
        "expected": len(manifest),
        "missing_ids": missing[:20],
        "missing_count": len(missing),
        "failures": failures,
        "rubric_dimensions": [name for name, _ in DIMENSIONS],
    }


def main() -> int:
    parser = argparse.ArgumentParser(prog="thinking_subagent")
    parser.add_argument("action", choices=("emit", "ingest"))
    parser.add_argument("--split", default="primary", choices=("primary", "holdout"))
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    parser.add_argument(
        "--exclude-scenario",
        action="append",
        default=None,
        help="Drop this scenario from judge C's subsample. Repeatable. See "
        "PREREGISTRATION.md §12c — it exists for the sub-agent safety filter, and it "
        "never touches the deciding composite.",
    )
    arguments = parser.parse_args()
    if arguments.action == "emit":
        payload = emit(
            arguments.split,
            seed=arguments.seed,
            batch_size=arguments.batch_size,
            exclude=frozenset(arguments.exclude_scenario or ()),
        )
    else:
        payload = ingest(arguments.split)
    print(json.dumps(payload, indent=2, ensure_ascii=False))  # noqa: T201
    return 2 if "error" in payload else 0


if __name__ == "__main__":
    raise SystemExit(main())
