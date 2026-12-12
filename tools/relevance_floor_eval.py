"""The relevance floor's operating point, measured on the gold set with both arms.

**What this decides, and why it is a command rather than a number in a docstring.**
`retrieval_relevance_floor` used to gate a set-normalised score — a number the best hit of
*any* candidate set cleared at `0.45 + 0.55` — so it rejected nothing, `empty` was
unreachable, and the descent never fell through to the academic and web rungs (Phase 2.1).
It now gates `ranking.relevance`, an absolute per-candidate claim, and what sits beneath it
has to be *derived*: a floor low enough that a real match never dies and high enough that an
incidental one does. That trade-off is measured here — on the labelled gold set, per
language (§10.13, §22.1), with the **hybrid** pipeline, because a floor calibrated on the
lexical arm alone is a floor validated against a pipeline production does not run.

**Two commands, one spend.** `record` embeds the gold corpus and queries through the
production embedders and files its spend like every other evaluation call
(`tools/stop_embeddings.py` is the pattern); `analyse` is free — it replays the recorded
vectors through the real ranking stack on a scratch database, exactly as the memory arm's
Tier 1 replays its recorded vectors instead of calling a provider (`§10.13`). Re-running
`analyse` therefore reproduces every number byte for byte, and every provider call this
measurement ever needs has already been made.

**The embed texts are the product's own.** Chunks are embedded as their `text` alone —
what `ingestion/batch.py` sends — and queries as the question alone — what `chat/turn.py`
sends. `tools/stop_embeddings.py` embeds `title \\n text` for its own comparison and its
chunk vectors are deliberately *not* reused here: a vector of different bytes is a
different vector, and a validation built on one would be validating something production
never embeds.

**What `analyse` reports.** For each pipeline (lexical-only; hybrid with the recorded
vectors) and each language: the two curves the floor trades between — *answerable
grounding* (a labelled pair still clears the floor with its corpus in place) and
*unanswerable fallback* (a labelled pair falls below the floor once its document is
excluded, which is the rung reporting `empty` and the descent walking on) — swept over
floor values, on the bases in play: `ranking.relevance` (the shipped gate — the weighted
absolute arms, whose adoption this measurement decided against the arm maximum), and the
old blended score (kept here only to quantify the defect: its rejection rate is what
`0.05` was measured against), plus the lexical pipeline's own curve so the vector arm's
share of the trade is visible rather than assumed. It also scores recall@k and nDCG@k
under the shipped ordering and under the absolute one, so the trailhead evaluation's
lexical AUC gains are checked against end-to-end ordering before any of them is believed.

Every number lands in `eval/launch/relevance_floor.json`, and the recommended default is
printed rather than written into `config/base.py` by this tool — the derivation is
evidence, and the constant it supports is a commit that cites it.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import sys
import time
import uuid
from dataclasses import asdict, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from eulen.accounts.ledger import ComputePurpose
from eulen.accounts.pricing.catalog import default_catalog
from eulen.accounts.pricing.readiness import meter_for
from eulen.data.engine import Database
from eulen.inference.runtime import build_gateway_client
from eulen.inference.visual_embedding import served_by
from eulen.knowledge import ranking
from eulen.knowledge.corpus import build_embedder
from eulen.knowledge.models import DocumentKind
from eulen.knowledge.silos import Silo
from tools import clients, spend
from tools.evaluation import gold as gold_set
from tools.evaluation import tier1
from tools.scratch import ScratchDatabase
from tools.stop_evidence import journal, prior_spend, require_evaluation_route

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
GOLD_DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "gold" / "v2"
EVIDENCE_DIRECTORY: Final = GOLD_DIRECTORY / "evidence"
OUTPUT_PATH: Final = REPOSITORY_ROOT / "eval" / "launch" / "relevance_floor.json"

REQUEST_BATCH: Final = 32
"""Texts per embedding call — `tools/stop_embeddings.py`'s own batch, for its reason."""

FLOOR_GRID: Final = tuple(index / 100 for index in range(0, 85, 2))
"""The floor values every curve is reported at: 0.00 to 0.84 in steps of 0.02."""

CANDIDATE_LIMIT: Final = 50
"""`retrieval_candidate_limit`'s shipped default — the product's own candidate count."""

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2

logger = logging.getLogger(__name__)


def vectors_path(model: str, evidence: Path = EVIDENCE_DIRECTORY) -> Path:
    """Where `record` files one embedding model's vectors for a gold set's evidence — the
    name `load_vectors` reads the model back out of."""
    safe = model.replace("/", "--")
    return evidence / f"vectors-{safe}.jsonl.gz"


def plan(model: str | None) -> dict[str, Any]:
    """What `record` would embed and what it may cost, without spending anything."""
    gold = gold_set.load(GOLD_DIRECTORY)
    chunks = [
        (f"doc:{document.id}:{chunk.id}", chunk.text)
        for document in gold.documents
        for chunk in document.chunks
    ]
    queries = [(f"query:{pair.id}", pair.query) for pair in gold.pairs]
    rows = chunks + queries
    settings = load_settings(Environment.LOCAL)
    price = meter_for(settings, default_catalog()).model_price(
        model or settings.embedding_model or "", datetime.now(UTC)
    )
    return {
        "model": model or settings.embedding_model,
        "count": len(rows),
        "chunks": len(chunks),
        "queries": len(queries),
        "calls": (len(rows) + REQUEST_BATCH - 1) // REQUEST_BATCH,
        "maximum_provider_usd": str(price.cost_usd(input_tokens=32768 * len(rows))),
        "embed_texts": {
            "chunks": "chunk.text — what ingestion/batch.py embeds",
            "queries": "pair.query — what chat/turn.py embeds",
        },
    }


async def record(destination: Path, evidence: Path, budget: Decimal, priors: list[Path]) -> None:
    """Embed the gold corpus and queries once, journalling every call.

    The model is whatever the deployment configures — the same one the product embeds
    with — and the vectors are stored at full precision, rounded only at the fifth decimal
    (a cosine error an order of magnitude below the int8 quantisation
    `tools/stop_embeddings.py` measures and reports).
    """
    settings = load_settings(Environment.LOCAL)
    require_evaluation_route(settings)
    if not settings.embedding_model:
        raise ValueError("The relevance floor is measured against the deployment's embedder.")
    if not budget.is_finite() or budget <= 0 or evidence.exists() or destination.exists():
        raise ValueError("A finite approved cap and new evidence paths are required.")
    model = settings.embedding_model
    gold = gold_set.load(GOLD_DIRECTORY)
    rows = [
        (f"doc:{document.id}:{chunk.id}", chunk.text)
        for document in gold.documents
        for chunk in document.chunks
    ] + [(f"query:{pair.id}", pair.query) for pair in gold.pairs]
    reserved = prior_spend(priors)
    meter = meter_for(settings, default_catalog())
    client = build_gateway_client(settings.model_copy(update={"inference_max_retries": 0}))
    embed = build_embedder(client, model)
    assert embed is not None
    evidence.parent.mkdir(parents=True, exist_ok=True)
    journal(evidence, {"event": "registration", **plan(model), "provider_cap_usd": str(budget)})
    stored: dict[str, list[float]] = {}
    tokens = 0
    async with clients.web() as http:
        recorder = spend.recorder(settings, http, Activity.RETRIEVAL_EVAL_TIER2)
        try:
            for start in range(0, len(rows), REQUEST_BATCH):
                batch = rows[start : start + REQUEST_BATCH]
                started = datetime.now(UTC)
                price = meter.model_price(model, started)
                bound = price.cost_usd(input_tokens=32768 * len(batch))
                if reserved + bound > budget:
                    raise ValueError("The approved aggregate budget cannot hold this batch.")
                reserved += bound
                identifier = str(start)
                journal(
                    evidence,
                    {
                        "event": "intent",
                        "id": identifier,
                        "bound_usd": str(bound),
                        "model": model,
                        "started": started.isoformat(),
                        "texts": [text for _, text in batch],
                    },
                )
                clock_started = time.perf_counter()
                answered = await embed([text for _, text in batch])
                journal(
                    evidence,
                    {
                        "event": "receipt",
                        "id": identifier,
                        "calls": [
                            {
                                "model_requested": call.model_requested,
                                "model_served": call.model_served,
                                "input_tokens": call.input_tokens,
                                "cached_input_tokens": call.cached_input_tokens,
                                "output_tokens": call.output_tokens,
                                "occurred_at": call.occurred_at.isoformat(),
                            }
                            for call in answered.calls
                        ],
                        "finished": datetime.now(UTC).isoformat(),
                        "latency_seconds": time.perf_counter() - clock_started,
                    },
                )
                if answered.vectors is None or len(answered.vectors) != len(batch):
                    raise ValueError("The embedder must answer with one vector per text.")
                used = spend.Usage()
                for call in answered.calls:
                    # The gateway answers in the upstream's own name for the model
                    # (`visual_embedding.SERVED_AS`), never anything else.
                    if not served_by(model, call.model_served):
                        raise ValueError("Embedding usage must match the registered model.")
                    used = used + spend.Usage(
                        input_tokens=call.input_tokens,
                        cached_input_tokens=call.cached_input_tokens,
                        output_tokens=call.output_tokens,
                    )
                priced = meter.price_call(
                    model_requested=model,
                    model_served=model,
                    at=started,
                    input_tokens=used.input_tokens,
                    cached_input_tokens=used.cached_input_tokens,
                    output_tokens=used.output_tokens,
                )
                journal(
                    evidence,
                    {
                        "event": "priced",
                        "id": identifier,
                        "usage": asdict(used),
                        "catalogued_usd": str(priced.usd),
                        "price_version": priced.price_version,
                    },
                )
                await recorder.record(
                    used, at=started, model=model, purpose=ComputePurpose.EMBEDDING
                )
                reserved -= bound - priced.usd
                tokens += used.input_tokens
                for (key, _), vector in zip(batch, answered.vectors, strict=True):
                    stored[key] = [round(component, 5) for component in vector]
        finally:
            await client.aclose()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(destination, "wt", encoding="utf-8") as handle:
        for key in sorted(stored):
            handle.write(json.dumps({"key": key, "vector": stored[key]}) + "\n")
    journal(
        evidence,
        {"event": "complete", "tokens": tokens, "count": len(stored), "spend": recorder.report()},
    )
    logger.info("Embedded %s gold texts in %s input tokens", len(stored), tokens)


def load_vectors(path: Path) -> tuple[str | None, dict[str, list[float]]]:
    """The recorded vectors, keyed as `record` wrote them.

    The model is read back out of the file's own name — `vectors-<model>.jsonl.gz`, with
    the slash the model carries spelled `--` so it survives a path. Stripping the whole
    `.jsonl.gz` suffix is load-bearing: `Path.stem` would leave `.jsonl` on the model and
    the name would travel wrong through every report built on the file (measured by
    `tests/tools/test_relevance_floor_eval.py`).
    """
    stored: dict[str, list[float]] = {}
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            row = json.loads(line)
            stored[str(row["key"])] = [float(value) for value in row["vector"]]
    model = path.name.removesuffix(".jsonl.gz").removeprefix("vectors-").replace("--", "/")
    return model, stored


def _blended(candidates: list[ranking.Candidate], silo: Silo) -> list[uuid.UUID]:
    """Chunk ids in `ranking.blend`'s order — the order the rung hands the reranker."""
    return [candidate.chunk_id for candidate, _ in ranking.blend(candidates, silo=silo)]


def _rates(values: dict[str, float], threshold: float) -> float:
    return sum(1 for value in values.values() if value >= threshold) / len(values)


async def analyse(vectors_file: Path, database_url: str, out: Path) -> dict[str, Any]:
    """Replay the recorded vectors through the real stack and derive the curves."""
    model, vectors = load_vectors(vectors_file)
    gold = gold_set.load(GOLD_DIRECTORY)
    chunks = gold.chunks()
    owners = {chunk.id: document.id for document in gold.documents for chunk in document.chunks}
    all_documents = [tier1.document_uuid(document.id) for document in gold.documents]
    scratch = ScratchDatabase(database_url, prefix="eulen_relevance")
    await scratch.create()
    settings = load_settings(Environment.LOCAL).model_copy(
        update={"database_url": scratch.url, "embedding_model": model}
    )
    pairs: list[dict[str, Any]] = []
    try:
        database = Database(settings)
        async with database.session() as session:
            await tier1.load_corpus(session, gold)
            await tier1.embed_corpus(session, gold, model=model or "", vectors=vectors)
            for pair in gold.pairs:
                relevant = gold_set.relevant_uuids(pair, tuple(chunks.values()))
                excluded_documents = {
                    owners[chunk_id] for chunk_id in pair.relevant_chunk_ids if chunk_id in owners
                }
                scope = [
                    identifier
                    for identifier, document in zip(all_documents, gold.documents, strict=True)
                    if document.id not in excluded_documents
                ]
                configuration = (
                    tier1.ARABIC_CONFIGURATION
                    if pair.language == gold_set.ARABIC
                    else tier1.ENGLISH_CONFIGURATION
                )
                silo = Silo(
                    university_id=tier1.scope_id(pair.university),
                    major_id=tier1.scope_id(pair.major),
                )
                entry: dict[str, Any] = {"pair_id": pair.id, "language": pair.language}
                for condition, document_ids in (
                    ("answerable", None),
                    ("unanswerable", scope),
                ):
                    lexical = await ranking.lexical_arm(
                        session,
                        query=pair.query,
                        configuration=configuration,
                        kinds=(DocumentKind.BOOK,),
                        user_id=None,
                        document_ids=document_ids,
                        limit=CANDIDATE_LIMIT,
                    )
                    vector = await ranking.vector_arm(
                        session,
                        embedding=vectors[f"query:{pair.id}"],
                        model=model or "",
                        kinds=(DocumentKind.BOOK,),
                        user_id=None,
                        document_ids=document_ids,
                        limit=CANDIDATE_LIMIT,
                    )
                    merged = ranking.merge(lexical, vector)
                    # The rung's own sequence (`library.CorpusSource._candidates`): strengths,
                    # then every candidate's real cosine, so a lexical match the vector arm did
                    # not list is weighed on its similarity rather than on a zero.
                    strengths = await ranking.with_similarities(
                        session,
                        await ranking.with_match_strengths(
                            session, merged, query=pair.query, configuration=configuration
                        ),
                        embedding=vectors[f"query:{pair.id}"],
                        model=model or "",
                    )
                    lexical_strengths = await ranking.with_match_strengths(
                        session, lexical, query=pair.query, configuration=configuration
                    )
                    entry[condition] = {
                        "relevance": max(
                            (ranking.relevance(candidate) for candidate in strengths), default=0.0
                        ),
                        "blend_max": max(
                            (score for _, score in ranking.blend(strengths, silo=silo)),
                            default=0.0,
                        ),
                        # Lexical-arm candidates carry no similarity: judged on strength alone.
                        "lexical_only": max(
                            (ranking.relevance(candidate) for candidate in lexical_strengths),
                            default=0.0,
                        ),
                    }
                    if condition == "answerable":
                        orderings = {
                            "shipped": _blended(strengths, silo),
                            "absolute": [
                                candidate.chunk_id
                                for candidate in sorted(
                                    strengths, key=ranking.relevance, reverse=True
                                )
                            ],
                            "shipped_lexical_only": _blended(lexical_strengths, silo),
                            # The variant `ranking.with_similarities` rejects: the same blend,
                            # ordering every candidate by its similarity rather than by what
                            # the vector arm listed it with.
                            "similarity_ordered": _blended(
                                [
                                    replace(candidate, vector_score=candidate.similarity or 0.0)
                                    for candidate in strengths
                                ],
                                silo,
                            ),
                        }
                        entry["recall"] = {
                            name: tier1.recall(ranked, relevant, tier1.DEFAULT_K)
                            for name, ranked in orderings.items()
                        }
                        entry["ndcg"] = {
                            name: tier1.ndcg(ranked, relevant, tier1.DEFAULT_K)
                            for name, ranked in orderings.items()
                        }
                pairs.append(entry)
        await database.dispose()
    finally:
        await scratch.drop()

    report = _summarise(model, pairs)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


def _summarise(model: str | None, pairs: list[dict[str, Any]]) -> dict[str, Any]:
    """The curves, the operating points, and the defect's own number."""
    languages = sorted({pair["language"] for pair in pairs})
    summary: dict[str, Any] = {
        "what": (
            "The relevance floor's operating point on eval/gold/v2, per language, with the "
            "lexical and the hybrid pipelines. Answerable grounding is the share of labelled "
            "pairs still clearing the floor with their corpus present; unanswerable fallback "
            "is the share falling below it once the pair's own document is excluded — the "
            "rung reporting `empty` and the descent walking on. Derived by "
            "`tools/relevance_floor_eval.py analyse`; `record` filed the embedding spend."
        ),
        "model": model,
        "pairs": len(pairs),
        "k": tier1.DEFAULT_K,
        "derived_at": datetime.now(UTC).isoformat(),
        "languages": {},
        "recommendation": {},
    }
    for language in [*languages, "all"]:
        subset = pairs if language == "all" else [p for p in pairs if p["language"] == language]
        cell: dict[str, Any] = {"pairs": len(subset)}
        for basis in ("relevance", "blend_max"):
            curve = []
            for floor in FLOOR_GRID:
                grounding = _rates({p["pair_id"]: p["answerable"][basis] for p in subset}, floor)
                fallback = 1.0 - _rates(
                    {p["pair_id"]: p["unanswerable"][basis] for p in subset}, floor
                )
                curve.append(
                    {
                        "floor": floor,
                        "answerable_grounding": grounding,
                        "unanswerable_fallback": fallback,
                    }
                )
            cell[basis] = curve
        cell["lexical_only"] = [
            {
                "floor": floor,
                "answerable_grounding": _rates(
                    {p["pair_id"]: p["answerable"]["lexical_only"] for p in subset}, floor
                ),
                "unanswerable_fallback": 1.0
                - _rates({p["pair_id"]: p["unanswerable"]["lexical_only"] for p in subset}, floor),
            }
            for floor in FLOOR_GRID
        ]
        cell["ordering"] = {
            name: {
                "recall_at_k": sum(p["recall"][name] for p in subset) / len(subset),
                "ndcg_at_k": sum(p["ndcg"][name] for p in subset) / len(subset),
            }
            for name in ("shipped", "absolute", "shipped_lexical_only", "similarity_ordered")
        }
        cell["defect"] = {
            "blend_max_rejection_at_0.05": 1.0
            - _rates({p["pair_id"]: p["answerable"]["blend_max"] for p in subset}, 0.05),
            "blend_max_unanswerable_rejection_at_0.05": 1.0
            - _rates({p["pair_id"]: p["unanswerable"]["blend_max"] for p in subset}, 0.05),
        }
        summary["languages"][language] = cell

    # The recommendation: the largest floor that grounds every answerable pair in every
    # language on the shipped basis, and the fallback it buys beside the largest floor that
    # keeps at least 95% of them — the trade-off stated, not hidden in a single number.
    def grounding_at(floor: float, language: str) -> float:
        cell = summary["languages"][language]
        row = next(r for r in cell["relevance"] if r["floor"] == floor)
        return float(row["answerable_grounding"])

    def fallback_at(floor: float, language: str) -> float:
        cell = summary["languages"][language]
        row = next(r for r in cell["relevance"] if r["floor"] == floor)
        return float(row["unanswerable_fallback"])

    for label, bound in (("perfect", 1.0), ("point_95", 0.95)):
        eligible = [
            floor
            for floor in FLOOR_GRID
            if all(grounding_at(floor, language) >= bound for language in languages)
        ]
        chosen = max(eligible, default=0.0)
        summary["recommendation"][label] = {
            "floor": chosen,
            "answerable_grounding": {
                language: grounding_at(chosen, language) for language in languages
            },
            "unanswerable_fallback": {
                language: fallback_at(chosen, language) for language in languages
            },
        }
    summary["reconciliation"] = _reconciliation(summary, languages)
    summary["founder_decision"] = (
        "F1 (2026-10-18): the floor ships at 0.42. The founders chose the production-balanced "
        "operating point over the perfect-grounding point (0.28), the maximum-fallback point "
        "(0.46), and separate per-pipeline floors, on the trade measured under `trade_off`."
    )
    return summary


CANDIDATE_FLOORS: Final = (0.28, 0.42, 0.46)
"""The three operating points the founders chose between: 0.28 is the largest floor that
grounds every labelled pair on both pipelines, 0.42 the largest holding ≥95% on the
production one (the rule that shipped), and 0.46 the point where grounding and fallback
rates meet."""

TIER1_GROUNDING_FLOOR: Final = 0.78
TIER1_FALLBACK_FLOOR: Final = 0.9
"""The lexical pipeline's acceptance floors, kept in `eval/gold/v2/manifest.json` beside
the pairs they were measured over. Restated here so the reconciliation can say *holds*
without reaching into the gold set; the manifest is their home."""

RECONCILIATION_NOTE: Final = (
    "Two Arabic grounding numbers appear in this record and both are correct: 0.952 is the "
    "production hybrid rung (relevance weighs the strength and cosine arms together) and "
    "0.819 is the same criterion on the rung degraded to its lexical arm alone (§11.6 — no "
    "embedder configured, or no vectors written yet), where relevance renormalises onto "
    "`match_strength` and the vector arm's up-to-0.55 of claim is simply absent. Tier 1 "
    "measures the lexical pipeline because it must stay deterministic and inference-free; "
    "the derivation measures the hybrid because that is what production runs. Both are "
    "gated: the hybrid by the ≥95%-grounding rule that chose 0.42, the lexical by the "
    "manifest floors the tier-one gate enforces per language."
)


def _reconciliation(summary: dict[str, Any], languages: list[str]) -> dict[str, Any]:
    """Why the two Arabic numbers both appear, which criteria each pipeline answers to, and
    what each candidate floor costs in grounded pairs and in external consults.

    Everything here is read out of the cells above rather than restated: a reconciliation
    that carried its own numbers would be a second place for them to drift.
    """

    def row(language: str, basis: str, floor: float) -> dict[str, float]:
        return next(r for r in summary["languages"][language][basis] if r["floor"] == floor)

    acceptance: dict[str, Any] = {}
    trade: dict[str, Any] = {}
    for language in languages:
        hybrid = row(language, "relevance", 0.42)
        lexical = row(language, "lexical_only", 0.42)
        acceptance[language] = {
            "hybrid_grounding_at_0.42": round(float(hybrid["answerable_grounding"]), 4),
            "hybrid_requires": 0.95,
            "hybrid_holds": float(hybrid["answerable_grounding"]) >= 0.95,
            "lexical_grounding_at_0.42": round(float(lexical["answerable_grounding"]), 4),
            "lexical_grounding_requires": TIER1_GROUNDING_FLOOR,
            "lexical_grounding_holds": float(lexical["answerable_grounding"])
            >= TIER1_GROUNDING_FLOOR,
            "lexical_fallback_at_0.42": round(float(lexical["unanswerable_fallback"]), 4),
            "lexical_fallback_requires": TIER1_FALLBACK_FLOOR,
            "lexical_fallback_holds": float(lexical["unanswerable_fallback"])
            >= TIER1_FALLBACK_FLOOR,
        }
        trade[language] = {
            f"{floor:.2f}": {
                "hybrid_answerable_not_grounded_per_100": round(
                    (1 - float(row(language, "relevance", floor)["answerable_grounding"])) * 100, 1
                ),
                "hybrid_unanswerable_falls_through_per_100": round(
                    float(row(language, "relevance", floor)["unanswerable_fallback"]) * 100, 1
                ),
                "lexical_answerable_not_grounded_per_100": round(
                    (1 - float(row(language, "lexical_only", floor)["answerable_grounding"])) * 100,
                    1,
                ),
                "lexical_unanswerable_falls_through_per_100": round(
                    float(row(language, "lexical_only", floor)["unanswerable_fallback"]) * 100, 1
                ),
            }
            for floor in CANDIDATE_FLOORS
        }
    return {
        "note": RECONCILIATION_NOTE,
        "acceptance_criteria": acceptance,
        "trade_off": trade,
        "cost_of_a_fallthrough": (
            "One fall-through per 100 unanswerable turns is one academic-rung consult "
            "(OpenAlex metered at $1 per 1,000 searches; Crossref free) plus one web search "
            "and the seconds they add inside the descent's eight-second budget. One "
            "answerable pair not grounded per 100 is one question answered from the web that "
            "the student's own material could have answered."
        ),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="relevance_floor_eval",
        description="Derive retrieval_relevance_floor from the gold set, with both arms.",
    )
    parser.add_argument("command", choices=("plan", "record", "analyse"))
    parser.add_argument("--out", type=Path, default=OUTPUT_PATH)
    parser.add_argument("--vectors", type=Path, default=None)
    parser.add_argument("--journal", type=Path)
    parser.add_argument("--budget-usd", type=Decimal)
    parser.add_argument("--prior-journal", type=Path, action="append", default=[])
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one command and print its JSON — this is a CLI, and stdout is its output."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    arguments = _parser().parse_args(argv)
    settings = load_settings(Environment.LOCAL)
    try:
        if arguments.command == "plan":
            print(  # noqa: T201 — this is a CLI, and stdout is its output
                json.dumps(plan(settings.embedding_model), indent=2, sort_keys=True)
            )
            return EXIT_OK
        if arguments.command == "record":
            if arguments.journal is None or arguments.budget_usd is None:
                raise ValueError("record requires --journal and an approved --budget-usd.")
            vectors = vectors_path(settings.embedding_model or "embedder")
            asyncio.run(
                record(vectors, arguments.journal, arguments.budget_usd, arguments.prior_journal)
            )
            print(json.dumps({"vectors": str(vectors)}, indent=2))  # noqa: T201
            return EXIT_OK
        if not settings.database_url:
            raise ValueError("analyse runs the gold corpus on a scratch database.")
        vectors = arguments.vectors or vectors_path(settings.embedding_model or "embedder")
        report = asyncio.run(analyse(vectors, settings.database_url, arguments.out))
        print(json.dumps(report["recommendation"], indent=2, sort_keys=True))  # noqa: T201
        return EXIT_OK
    except ValueError as refused:
        print(f"refused: {refused}", file=sys.stderr)  # noqa: T201
        return EXIT_UNRUNNABLE


if __name__ == "__main__":
    raise SystemExit(main())
