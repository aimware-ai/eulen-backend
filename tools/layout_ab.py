"""Does the cache-optimised prompt layout cost any answer quality? (§8.2.1, §10.12)

```
uv run --env-file .env python -m tools.layout_ab --label layout-ab --concurrency 6
uv run --env-file .env python -m tools.thinking_judge --split layout-ab --judge A --judge B
uv run          python -m tools.layout_ab report --label layout-ab
```

**The question.** Commit `49d9e21` moved the retrieved-passage block from in front of the
conversation history to immediately before the question, which took cached input from 5.9%
to 44.9% and made a conversation cost O(n) instead of O(n²) in turns
(`eval/economics/cache_layout.json`). Content, framing and the order *within* region B are
unchanged; only the block's position moved. That is still a prompt change, and a prompt
change is a quality risk until it is measured.

**Why this corpus and this judge, rather than new ones.** `eval/thinking/corpus.json` is
already the strongest representative evidence in this repository for the thing under test:
18 university-level scenarios, both languages, **three dependent turns each**, with a `key`
of required elements and named `traps` per turn. Depth is the point — at turn 1 the two
layouts are byte-identical, because there is no history for the passages to sit in front
of. A single-turn benchmark could not detect this change at all.

The rows this writes are the shape `tools/thinking_judge.py` already reads, so the judge,
its preregistered seven-dimension rubric and its blinding are reused unchanged. `arm`
carries the layout instead of a wire effort, which is the only difference a reader needs.

**What is measured here that a judge cannot see.** Citation counts and their §10.12
verification outcome, retrieval utilisation (how many rendered passages the answer actually
cited), and the real turn path's own cached-token split. Those come from `message_citations`
and `generations` — facts rather than opinions — and they are the metrics that would move
first if position had broken grounding.

**The legacy arm is reconstructed, not checked out.** `LayoutRunner` calls the real
`assemble()` and then moves the passage block back in front of the history, so both arms
run the same code on the same retrieval with one list re-ordered. Running the old commit
instead would have varied the whole tree between arms.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import sys
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any, Final

import httpx2
from scipy.stats import fisher_exact
from sqlalchemy import select

from config import Environment, load_settings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.analytics.tinybird import build_cost_ledger_stream
from eulen.chat.compaction import SummaryCache
from eulen.chat.models import Generation, MessageCitation
from eulen.chat.runtime import build_embedder, memory_lexing
from eulen.chat.streaming import GenerationStream
from eulen.data.engine import Database
from eulen.data.redis import Cache, RedisConnection
from eulen.inference import context as context_module
from eulen.inference.reasoning import WIRE_EFFORT
from eulen.inference.runtime import build_inference_runtime
from eulen.inference.wire import Message as WireMessage
from eulen.knowledge.evaluation import gold as gold_set
from eulen.knowledge.evaluation import tier1
from eulen.knowledge.passages import GROUNDING_OPEN
from eulen.knowledge.runtime import build_knowledge_runtime
from tools import thinking_effort
from tools.paths import recorded
from tools.scratch import ScratchDatabase
from tools.thinking_effort import ArmEffort, PinnedEffortRunner, Unit, deduplicate
from tools.thinking_judge import DIMENSIONS
from tools.thinking_report import (
    BOOTSTRAP_RESAMPLES,
    BOOTSTRAP_SEED,
    DECIDING_JUDGES,
    bootstrap_difference,
    build_items,
    compare,
    krippendorff_alpha_interval,
    wilcoxon,
)

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
RUNS_DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "thinking" / "runs"
REPORT_DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "layout"

EXIT_OK: Final = 0
EXIT_INCOMPLETE: Final = 1
EXIT_UNRUNNABLE: Final = 2

LAYOUTS: Final[tuple[str, ...]] = ("legacy", "current")
"""The two arms. `current` is what ships; `legacy` is the pre-`49d9e21` emission order."""

DEFAULT_SEED: Final = 20260923
DEFAULT_CONCURRENCY: Final = 6

NON_INFERIORITY_MARGIN: Final = 0.15
"""How far `current` may sit below `legacy` on the composite and still pass (§7).

**Preregistered before any answer was generated, and the same 0.15 `eval/thinking/` used**
as its materiality threshold on a 0-4 composite — about 3.75% of the scale. The test is
one-sided and framed as non-inferiority rather than as a difference, because the decision
this evidence serves is "may the cache saving ship", not "which layout is better": a
two-sided null result would be consistent with a real regression the sample was too small
to see, and would be the wrong thing to act on.
"""


class LayoutRunner(PinnedEffortRunner):
    """The production runner with the passage block optionally moved back.

    Inherits `PinnedEffortRunner` for its `ground`/`assemble` recorders and its pinned
    wire effort, so this arm differs from `eval/thinking/`'s sweep in exactly one respect
    and from the shipping code in exactly one other.

    **`legacy` reconstructs the pre-`49d9e21` order rather than reverting it.** The real
    `assemble()` runs first — same budget, same priority truncation, same rendered block —
    and only the emitted list is re-ordered. So retrieval, trimming and the context hash
    are identical across arms by construction, and the one thing that varies is position.
    """

    def __init__(self, *, legacy: bool, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._legacy = legacy
        self._rendered: list[tuple[uuid.UUID, ...]] = []

    def assemble(self, prepared: Any, grounding: Any) -> Any:
        assembled = super().assemble(prepared, grounding)
        # The chunk ids actually rendered into region B, for retrieval utilisation. Sliced
        # the way `take()` slices the texts, so a passage trimmed by §8.4 is not counted as
        # one the answer could have used.
        #
        # **Appended per turn rather than held as one value.** One runner serves all three
        # turns of a unit, and the caller reads these only once the unit has finished — a
        # single slot would hand every row the last turn's passages, which is a silent
        # mis-attribution rather than a visible failure.
        included = max(len(grounding.passages) - assembled.dropped_passages, 0)
        self._rendered.append(tuple(p.chunk_id for p in grounding.passages[:included]))
        if not self._legacy:
            return assembled
        return _reordered(assembled)

    def take_rendered(self) -> list[tuple[uuid.UUID, ...]]:
        """One entry per turn this runner assembled, oldest first, clearing the record."""
        held, self._rendered = self._rendered, []
        return held


def _reordered(assembled: Any) -> Any:
    """`assembled` with the passage block moved back in front of the history.

    The shipping order is `[region A, catalog?, snapshot?, *history, passages?, question]`.
    The legacy order put the passages directly after the snapshot. Both leading blocks are
    identified by their own delimiters rather than by index, so a future block inserted
    between them cannot silently change what this reconstructs.
    """
    messages = list(assembled.messages)
    index = next(
        (i for i, m in enumerate(messages) if GROUNDING_OPEN in _text(m)),
        None,
    )
    if index is None:
        return assembled

    passages = messages.pop(index)
    leading = 1  # region A is always first and always present.
    while leading < len(messages) and context_module.CONTEXT_OPEN in _text(messages[leading]):
        leading += 1
    messages.insert(leading, passages)

    moved = type(assembled)(
        messages=tuple(messages),
        estimated_tokens=assembled.estimated_tokens,
        context_hash=assembled.context_hash,
        dropped_history_messages=assembled.dropped_history_messages,
        dropped_memories=assembled.dropped_memories,
        dropped_passages=assembled.dropped_passages,
    )
    # The reconstruction may only permute. Anything else is a bug in this harness rather
    # than a finding about the layout, and it would be invisible in the scores.
    assert sorted(_text(m) for m in moved.messages) == sorted(
        _text(m) for m in assembled.messages
    ), "the legacy reconstruction changed the message set"
    return moved


def _text(message: WireMessage) -> str:
    return message.content or ""


async def _citation_metrics(
    database: Database, generation_id: uuid.UUID, rendered: tuple[uuid.UUID, ...]
) -> dict[str, Any]:
    """§10.12's outcome for one turn, and how much of region B the answer used.

    Read from `message_citations` rather than parsed out of the answer text: the stored
    row is what enforcement actually concluded, and a marker the model wrote that the
    verifier rejected is precisely the case this has to count as a failure.
    """
    async with database.session() as session:
        generation = await session.get(Generation, generation_id)
        if generation is None:
            return {}
        found = await session.execute(
            select(MessageCitation).where(MessageCitation.message_id == generation.message_id)
        )
        citations = list(found.scalars())

    verified = [c for c in citations if c.verified]
    cited_chunks = {c.chunk_id for c in verified}
    return {
        "citations": len(citations),
        "citations_verified": len(verified),
        "citation_verification_rate": (len(verified) / len(citations)) if citations else None,
        "passages_rendered": len(rendered),
        "passages_cited": len(cited_chunks & set(rendered)),
        "retrieval_utilisation": (
            len(cited_chunks & set(rendered)) / len(rendered) if rendered else None
        ),
    }


def _complete_units(path: Path) -> set[str]:
    """Units already generated cleanly, so `--resume` skips exactly those.

    A unit counts as done only when all three of its turns were answered **without an
    error**. A thread whose second turn errored has no third, and its first two were
    answered against a conversation that then stopped — re-running the whole unit is the
    only way to get a comparable thread back, which is the same rule
    `tools/thinking_effort.py` applies for the same reason.

    The judgement is made over the clean rows alone, because a resumed run appends rather
    than rewriting: an errored attempt stays in the file forever next to the good one that
    replaced it, and counting it against the unit would make `--resume` re-run that thread
    on every subsequent invocation. Turn 3 is only ever reached when turns 1 and 2 of the
    *same* attempt succeeded, so a unit holding all three clean turns holds one coherent
    thread rather than a splice of two.
    """
    if not path.exists():
        return set()
    clean: dict[str, set[int]] = defaultdict(set)
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("error") is None:
            clean[row["unit"]].add(int(row["turn"]))
    return {unit for unit, turns in clean.items() if turns >= {1, 2, 3}}


async def sweep(
    *,
    label: str,
    seed: int,
    concurrency: int,
    limit: int | None,
    scenario_filter: tuple[str, ...],
    resume: bool = False,
) -> tuple[int, dict[str, Any]]:
    corpus = thinking_effort.load_corpus()
    scenarios = list(corpus["scenarios"])
    if scenario_filter:
        scenarios = [s for s in scenarios if s["id"] in scenario_filter]
    if not scenarios:
        return EXIT_UNRUNNABLE, {"error": "no scenarios match the filter"}

    settings = load_settings(Environment.LOCAL)
    if settings.inference_base_url is None or settings.inference_model is None:
        return EXIT_UNRUNNABLE, {"error": "The inference provider is not configured."}
    if settings.database_url is None:
        return EXIT_UNRUNNABLE, {"error": "DATABASE_URL is not set, so there is nowhere to run."}

    RUNS_DIRECTORY.mkdir(parents=True, exist_ok=True)
    output = RUNS_DIRECTORY / f"{label}.jsonl"
    done = _complete_units(output) if resume else set()
    if not resume:
        output.write_text("", encoding="utf-8")

    # Every (scenario, language) runs under both layouts, shuffled together under one seed.
    # Interleaved rather than arm-after-arm so provider drift cannot be mistaken for a
    # layout effect, and not back-to-back per pair so one arm cannot warm the other's cache.
    work = [
        (s["id"], language, layout)
        for s in scenarios
        for language in thinking_effort.LANGUAGES
        for layout in LAYOUTS
    ]
    random.Random(seed).shuffle(work)
    work = [item for item in work if f"{item[0]}|{item[1]}|{item[2]}" not in done]
    if limit is not None:
        work = work[:limit]

    def manifest(written: int, failures: list[dict[str, str]]) -> dict[str, Any]:
        """What produced `output`, written next to it as committed evidence.

        It describes the **file** as well as the invocation, because the file is what
        somebody else pulls and reads, and after a resume no single invocation accounts
        for all of it.
        """
        rows = sum(1 for line in output.read_text(encoding="utf-8").splitlines() if line.strip())
        return {
            # Repository-relative: an absolute path from the machine that produced this is
            # noise to every other reader.
            "wrote": recorded(output),
            "label": label,
            "layouts": list(LAYOUTS),
            "scenarios": len(scenarios),
            "units_in_output": len(_complete_units(output)),
            "rows_in_output": rows,
            "units_this_invocation": len(work),
            "rows_written_this_invocation": written,
            "resumed_from_units": len(done),
            "seed": seed,
            "concurrency": concurrency,
            "dial": thinking_effort.DIAL.value,
            "model": settings.inference_model,
            "failures": failures,
        }

    if not work:
        # Nothing left to generate, so there is no reason to stand up a scratch database
        # and load the gold corpus into it. A `--resume` over a finished run reaches here
        # and refreshes the manifest, which is the only work left to do.
        return EXIT_OK, manifest(0, [])

    by_id = {s["id"]: s for s in scenarios}
    scratch_database = ScratchDatabase(settings.database_url, prefix="eulen_layout")
    written = 0
    failures: list[dict[str, str]] = []
    lock = asyncio.Lock()

    await scratch_database.create()
    try:
        scratch = settings.model_copy(update={"database_url": scratch_database.url})
        database = Database(scratch)
        redis = RedisConnection(scratch)
        async with httpx2.AsyncClient() as http:
            metering = CreditService(
                scratch,
                BucketEngine(redis),
                build_cost_ledger_stream(scratch, http),
                database=database,
                overage_purchasable=False,
            )
            inference = build_inference_runtime(scratch, database, redis, metering)
            knowledge = build_knowledge_runtime(scratch, database, redis, metering, http)
            try:
                gold = gold_set.load(gold_set.default_directory(REPOSITORY_ROOT))
                async with database.session() as session:
                    await tier1.load_corpus(session, gold)
                students = await thinking_effort._students(database, scenarios)

                # The wire effort the production default resolves to through `LADDER`,
                # so both arms sit at the setting students actually get (§9.5).
                production_arm = ArmEffort(WIRE_EFFORT[thinking_effort.DIAL].value)

                def build(layout: str) -> LayoutRunner:
                    return LayoutRunner(
                        legacy=layout == "legacy",
                        arm=production_arm,
                        database=database,
                        metered=inference.metered,
                        stream=GenerationStream(redis),
                        knowledge=knowledge,
                        context_budget=scratch.context_budget_tokens,
                        memory_lexing=memory_lexing(scratch),
                        # §8.6's cache, as the product builds it: both arms compact a thread
                        # by the same threshold, so the layout is the only variable.
                        summaries=SummaryCache(Cache(redis)),
                        embed=build_embedder(scratch, inference),
                        embedding_model=scratch.embedding_model,
                    )

                queue: asyncio.Queue[tuple[str, str, str]] = asyncio.Queue()
                for item in work:
                    queue.put_nowait(item)

                async def worker(index: int) -> None:
                    nonlocal written
                    while True:
                        try:
                            scenario_id, language, layout = queue.get_nowait()
                        except asyncio.QueueEmpty:
                            return
                        scenario = by_id[scenario_id]
                        runner = build(layout)
                        unit = Unit(scenario_id=scenario_id, language=language, arm=production_arm)
                        try:
                            rows = await thinking_effort.run_unit(
                                runner,
                                database,
                                unit=unit,
                                scenario=scenario,
                                user_id=students[
                                    (scenario["university"], scenario["major"], language)
                                ],
                            )
                        except Exception as failure:
                            failures.append(
                                {
                                    "unit": f"{scenario_id}|{language}|{layout}",
                                    "error": repr(failure),
                                }
                            )
                            print(  # noqa: T201
                                f"[{index}] FAILED {scenario_id}|{language}|{layout}: {failure!r}",
                                flush=True,
                            )
                            continue

                        rendered = runner.take_rendered()
                        if len(rendered) != len(rows):
                            # A turn that failed before assembly produces no row, and one
                            # that failed after it produces both — so the two lists can only
                            # differ if this harness has mis-recorded, and a silently
                            # mis-paired utilisation figure is worse than a loud stop.
                            failures.append(
                                {
                                    "unit": f"{scenario_id}|{language}|{layout}",
                                    "error": f"recorded {len(rendered)} assemblies for "
                                    f"{len(rows)} rows",
                                }
                            )
                            continue
                        for row, chunk_ids in zip(rows, rendered, strict=True):
                            row["arm"] = layout
                            row["unit"] = f"{scenario_id}|{language}|{layout}"
                            row["pair"] = f"{scenario_id}|{language}"
                            row.update(
                                await _citation_metrics(
                                    database, uuid.UUID(row["generation_id"]), chunk_ids
                                )
                            )
                        async with lock:
                            with output.open("a", encoding="utf-8") as handle:
                                for row in rows:
                                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                            written += len(rows)
                        answered = sum(1 for row in rows if row["error"] is None)
                        print(  # noqa: T201
                            f"[{index}] {scenario_id}|{language}|{layout} {answered}/3 "
                            f"({written} rows)",
                            flush=True,
                        )

                await asyncio.gather(*(worker(i) for i in range(max(1, concurrency))))
            finally:
                await database.dispose()
                await redis.close()
    finally:
        await scratch_database.drop()

    return (EXIT_INCOMPLETE if failures else EXIT_OK), manifest(written, failures)


# ----------------------------------------------------------------- the analysis ---


def _rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _dimension_pairs(
    judgments: list[dict[str, Any]], dimension: str
) -> dict[str, list[tuple[float, float]]]:
    """One (current, legacy) pair per scored turn, for a single rubric dimension.

    Averaged over the deciding judges first, so a turn one judge skipped does not enter as
    a different quantity from one both scored.
    """
    by_key: dict[tuple[str, int, str, str], list[float]] = defaultdict(list)
    for row in judgments:
        if row["judge"] not in DECIDING_JUDGES:
            continue
        value = row["scores"].get(dimension)
        if value is None:
            continue
        by_key[(row["scenario_id"], row["turn"], row["language"], row["arm"])].append(float(value))

    current = {k[:3]: statistics.mean(v) for k, v in by_key.items() if k[3] == "current"}
    legacy = {k[:3]: statistics.mean(v) for k, v in by_key.items() if k[3] == "legacy"}
    out: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for key in sorted(set(current) & set(legacy)):
        out[key[0]].append((current[key], legacy[key]))
    return dict(out)


def _objective(rows: list[dict[str, Any]], *, arm: str, only_grounded: bool) -> dict[str, Any]:
    """The metrics that come from the database rather than from a judge."""
    chosen = [r for r in rows if r["arm"] == arm and r.get("error") is None]
    if only_grounded:
        chosen = [r for r in chosen if r.get("grounded")]
    if not chosen:
        return {}

    citations = sum(int(r.get("citations") or 0) for r in chosen)
    verified = sum(int(r.get("citations_verified") or 0) for r in chosen)
    rendered = sum(int(r.get("passages_rendered") or 0) for r in chosen)
    cited = sum(int(r.get("passages_cited") or 0) for r in chosen)
    cached = sum(int(r.get("generation_cached_input_tokens") or 0) for r in chosen)
    uncached = sum(int(r.get("generation_input_tokens") or 0) for r in chosen)
    return {
        "turns": len(chosen),
        "grounded_rate": round(sum(1 for r in chosen if r.get("grounded")) / len(chosen), 4),
        "citations": citations,
        "citations_verified": verified,
        "citation_verification_rate": round(verified / citations, 4) if citations else None,
        "turns_with_a_citation": sum(1 for r in chosen if (r.get("citations") or 0) > 0),
        "passages_rendered": rendered,
        "passages_cited": cited,
        "retrieval_utilisation": round(cited / rendered, 4) if rendered else None,
        "cached_input_share": round(cached / (cached + uncached), 4)
        if (cached + uncached)
        else None,
        "answer_words_mean": round(statistics.mean(int(r["answer_words"]) for r in chosen), 1),
    }


def _regressions(items: list[Any], *, limit: int) -> list[dict[str, Any]]:
    """The individual turns where `current` scored worst against `legacy`.

    Reported because a mean that passes can still hide a handful of turns that broke, and
    those are the ones worth reading rather than counting (§7).
    """
    current = {i.pair_key: i for i in items if i.arm == "current"}
    legacy = {i.pair_key: i for i in items if i.arm == "legacy"}
    deltas = [
        {
            "scenario": key[0],
            "turn": key[1],
            "language": key[2],
            "current": round(current[key].composite, 3),
            "legacy": round(legacy[key].composite, 3),
            "delta": round(current[key].composite - legacy[key].composite, 3),
            "grounded": current[key].grounded,
        }
        for key in sorted(set(current) & set(legacy))
    ]
    deltas.sort(key=lambda d: d["delta"])
    return deltas[:limit]


def _dimension_robustness(judgments: list[dict[str, Any]], dimension: str) -> dict[str, Any]:
    """Whether a dimension's mean difference survives its own outliers, and which judge it is.

    **Added because the composite passed while `evidence_grounding` tripped failure
    condition 4** (a CI excluding zero). A bootstrap of the *mean* is sensitive to a handful
    of extreme items, and the rank test disagreed with it — so the honest next question is
    whether the signal is the arms or the panel. This answers both halves: the robust
    location statistics, and the per-judge split.
    """
    per_judge: dict[str, Any] = {}
    for judge in DECIDING_JUDGES:
        scored: dict[tuple[str, int, str, str], float] = {}
        for row in judgments:
            if row["judge"] != judge:
                continue
            value = row["scores"].get(dimension)
            if value is not None:
                scored[(row["scenario_id"], row["turn"], row["language"], row["arm"])] = float(
                    value
                )
        current = {k[:3]: v for k, v in scored.items() if k[3] == "current"}
        legacy = {k[:3]: v for k, v in scored.items() if k[3] == "legacy"}
        deltas = [current[k] - legacy[k] for k in sorted(set(current) & set(legacy))]
        per_judge[judge] = {
            "n_paired": len(deltas),
            "scored_share": round(
                sum(
                    1
                    for r in judgments
                    if r["judge"] == judge and r["scores"].get(dimension) is not None
                )
                / max(sum(1 for r in judgments if r["judge"] == judge), 1),
                4,
            ),
            "mean": round(statistics.mean(deltas), 4) if deltas else None,
            "median": round(statistics.median(deltas), 4) if deltas else None,
            "sd": round(statistics.pstdev(deltas), 4) if len(deltas) > 1 else None,
        }

    paired = _dimension_pairs(judgments, dimension)
    deltas = sorted(a - b for pairs in paired.values() for pair in pairs for a, b in [pair])
    if not deltas:
        return {"per_judge": per_judge}
    trim = max(1, len(deltas) // 10)
    return {
        "n_paired": len(deltas),
        "mean": round(statistics.mean(deltas), 4),
        "median": round(statistics.median(deltas), 4),
        "mean_without_worst_pair": round(statistics.mean(deltas[1:]), 4)
        if len(deltas) > 1
        else None,
        "trimmed_mean_10pct": round(statistics.mean(deltas[trim:-trim]), 4)
        if len(deltas) > 2 * trim
        else None,
        "ties": sum(1 for d in deltas if abs(d) < 1e-9),
        "negative": sum(1 for d in deltas if d < 0),
        "positive": sum(1 for d in deltas if d > 0),
        "per_judge": per_judge,
    }


def _citation_significance(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Fisher's exact test on verified-versus-failed citations, per arm (§10.12).

    The objective counterpart to the judged `evidence_grounding` dimension, and the one
    that can actually settle a grounding regression: a citation the verifier rejected is a
    fact, not an opinion.
    """
    table: list[list[int]] = []
    for arm in ("current", "legacy"):
        chosen = [r for r in rows if r["arm"] == arm and r.get("error") is None]
        verified = sum(int(r.get("citations_verified") or 0) for r in chosen)
        total = sum(int(r.get("citations") or 0) for r in chosen)
        table.append([verified, total - verified])
    _odds, p = fisher_exact(table)
    return {
        "current_verified_failed": table[0],
        "legacy_verified_failed": table[1],
        "fisher_exact_p": round(float(p), 4),
        "citations_total": sum(sum(row) for row in table),
    }


def _panel_evenness(judgments: list[dict[str, Any]], items: list[Any]) -> dict[str, Any]:
    """Whether a judge missing some items could have moved the headline (§4).

    A truncated judgment leaves that item scored by the other judge alone, and the two
    judges do not share a calibration — so if the losses fall unevenly across arms, the arm
    with more of them is pulled toward the surviving judge's level. This measures the
    imbalance and re-runs the comparison over only the pairs both judges scored in both
    arms, which is the version with no such pull in it.
    """
    scored: dict[tuple[str, int, str, str], set[str]] = defaultdict(set)
    for row in judgments:
        scored[(row["scenario_id"], row["turn"], row["language"], row["arm"])].add(row["judge"])
    incomplete = {key: sorted(judges) for key, judges in scored.items() if len(judges) < 2}

    complete_pairs = {
        key
        for key in {i.pair_key for i in items}
        if all(len(scored.get((key[0], key[1], key[2], arm), set())) == 2 for arm in LAYOUTS)
    }
    return {
        "judge_mean_composite": {
            judge: round(
                statistics.mean([float(r["composite"]) for r in judgments if r["judge"] == judge]),
                4,
            )
            for judge in DECIDING_JUDGES
        },
        "single_judge_items": len(incomplete),
        "single_judge_items_by_arm": {
            arm: sum(1 for key in incomplete if key[3] == arm) for arm in LAYOUTS
        },
        "restricted_to_fully_scored_pairs": compare(
            items, first="current", second="legacy", language=None, keys=complete_pairs
        ),
    }


def analyse(label: str) -> tuple[int, dict[str, Any]]:
    runs = deduplicate(_rows(RUNS_DIRECTORY / f"{label}.jsonl"))
    judgments = _rows(REPOSITORY_ROOT / "eval" / "thinking" / "judgments" / f"{label}.jsonl")
    if not runs:
        return EXIT_UNRUNNABLE, {"error": f"no generations for label {label!r}"}
    if not judgments:
        return EXIT_UNRUNNABLE, {
            "error": f"no judgments for label {label!r}; run tools.thinking_judge first"
        }

    items = build_items(judgments, judges=DECIDING_JUDGES)

    # Grounding is a per-*arm* fact, not a per-pair one, because routing is a model call
    # and the two arms can disagree about whether a turn needed evidence (Amendment 1).
    # Splitting on either arm alone would put the same pair in both buckets, so a pair
    # counts as grounded only where **both** arms grounded and ungrounded only where
    # neither did. The pairs where they disagree are their own bucket rather than being
    # silently assigned to one side.
    grounded_by_arm: dict[Any, set[str]] = defaultdict(set)
    for item in items:
        if item.grounded:
            grounded_by_arm[item.pair_key].add(item.arm)
    all_keys = {i.pair_key for i in items}
    grounded_keys = {k for k in all_keys if len(grounded_by_arm.get(k, set())) == 2}
    ungrounded_keys = {k for k in all_keys if not grounded_by_arm.get(k)}
    split_keys = all_keys - grounded_keys - ungrounded_keys

    def head_to_head(language: str | None, keys: set[Any] | None = None) -> dict[str, Any]:
        return compare(items, first="current", second="legacy", language=language, keys=keys)

    overall = head_to_head(None)
    low = (overall.get("ci95") or [None, None])[0]
    passes = low is not None and low > -NON_INFERIORITY_MARGIN

    dimensions: dict[str, Any] = {}
    for name, _weight in DIMENSIONS:
        paired = _dimension_pairs(judgments, name)
        flat = [p for pairs in paired.values() for p in pairs]
        if not flat:
            continue
        point, lo, hi = bootstrap_difference(
            paired, resamples=BOOTSTRAP_RESAMPLES, seed=BOOTSTRAP_SEED
        )
        dimensions[name] = {
            "n_items": len(flat),
            "current_mean": round(statistics.mean(a for a, _ in flat), 4),
            "legacy_mean": round(statistics.mean(b for _, b in flat), 4),
            "mean_difference": round(point, 4),
            "ci95": [round(lo, 4), round(hi, 4)],
            "p_wilcoxon": round(wilcoxon(flat), 6),
        }

    ratings = [
        [
            float(r["composite"])
            for judge in DECIDING_JUDGES
            for r in judgments
            if r["judge"] == judge and (r["scenario_id"], r["turn"], r["language"], r["arm"]) == key
        ]
        for key in {(r["scenario_id"], r["turn"], r["language"], r["arm"]) for r in judgments}
    ]
    alpha = krippendorff_alpha_interval([r for r in ratings if len(r) >= 2])

    payload: dict[str, Any] = {
        "question": "does the cache-optimised layout cost answer quality?",
        "label": label,
        "scope": {
            "turns_generated": len(runs),
            "turns_per_arm": {arm: sum(1 for r in runs if r["arm"] == arm) for arm in LAYOUTS},
            "scenarios": len({r["scenario_id"] for r in runs}),
            "languages": sorted({r["language"] for r in runs}),
            "turns_per_thread": 3,
            "dial": runs[0].get("wire_effort"),
            "failures": sum(1 for r in runs if r.get("error") is not None),
        },
        "judges": {
            "deciding": list(DECIDING_JUDGES),
            "rubric_dimensions": [name for name, _ in DIMENSIONS],
            "judgments": len(judgments),
            "krippendorff_alpha_interval": round(alpha, 4),
        },
        "non_inferiority": {
            "margin": NON_INFERIORITY_MARGIN,
            "test": "lower bound of the 95% bootstrap CI on mean(current - legacy) > -margin",
            "ci95_lower": low,
            "passes": passes,
        },
        "composite": {
            "overall": overall,
            "en": head_to_head("en"),
            "ar": head_to_head("ar"),
            "grounded_both_arms": head_to_head(None, grounded_keys),
            "ungrounded_both_arms": head_to_head(None, ungrounded_keys),
            "arms_disagreed_on_grounding": head_to_head(None, split_keys),
        },
        "dimensions": dimensions,
        "objective": {
            "all_turns": {arm: _objective(runs, arm=arm, only_grounded=False) for arm in LAYOUTS},
            "grounded_turns": {
                arm: _objective(runs, arm=arm, only_grounded=True) for arm in LAYOUTS
            },
        },
        "worst_individual_turns": _regressions(items, limit=10),
        # Any dimension whose interval excludes zero is followed up rather than reported
        # and left, because the composite passing does not make a moved dimension noise.
        "dimension_robustness": {
            name: _dimension_robustness(judgments, name)
            for name, detail in dimensions.items()
            if detail["ci95"][1] < 0 or detail["ci95"][0] > 0
        },
        "citation_significance": _citation_significance(runs),
        "panel_evenness": _panel_evenness(judgments, items),
    }
    return EXIT_OK, payload


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="layout_ab",
        description="A/B the cache-optimised prompt layout against the legacy one.",
    )
    sub = parser.add_subparsers(dest="command")
    run = sub.add_parser("run", help="Generate both arms.")
    run.add_argument("--label", default="layout-ab")
    run.add_argument("--seed", type=int, default=DEFAULT_SEED)
    run.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    run.add_argument("--limit", type=int, default=None)
    run.add_argument("--scenario", action="append")
    run.add_argument("--resume", action="store_true")
    run.add_argument("--out", type=Path, default=None)

    analysis = sub.add_parser("report", help="Analyse both arms and write the verdict.")
    analysis.add_argument("--label", default="layout-ab")
    analysis.add_argument("--out", type=Path, default=REPORT_DIRECTORY / "statistics.json")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.command == "report":
        code, payload = analyse(arguments.label)
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        # Written only when the analysis ran: `--out` defaults to the committed record, and
        # an unrunnable invocation must not overwrite that evidence with its error.
        if code == EXIT_OK:
            arguments.out.parent.mkdir(parents=True, exist_ok=True)
            arguments.out.write_text(text + "\n", encoding="utf-8")
        print(text)  # noqa: T201 — this is a CLI
        return code
    if arguments.command != "run":
        _parser().print_help()
        return EXIT_UNRUNNABLE
    code, payload = asyncio.run(
        sweep(
            label=arguments.label,
            seed=arguments.seed,
            concurrency=arguments.concurrency,
            limit=arguments.limit,
            scenario_filter=tuple(arguments.scenario or ()),
            resume=arguments.resume,
        )
    )
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if arguments.out is not None:
        arguments.out.parent.mkdir(parents=True, exist_ok=True)
        arguments.out.write_text(text + "\n", encoding="utf-8")
    print(text)  # noqa: T201 — this is a CLI
    return code


if __name__ == "__main__":
    sys.exit(main())
