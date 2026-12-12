"""The embedding evidence the stop calibration's semantic arm is compared on (§12.3, §32.47).

Run paid embedding only in scoped GitHub Actions under an approved aggregate cap.
`plan` reports the exact texts/digests and conservative maximum before any paid work.

**Why this is a command and not a file somebody once pasted.** The semantic arm exists to be
*measured against* the deterministic one, and a measurement that cannot be re-derived is an
assertion. This writes the vectors the comparison reads, the way every other evidence-producing
tool in this repository writes its own bytes, so the commit that records them carries the
tool's output rather than a hand-assembled table.

**One call per text, batched; the model is the deployment's embedding model.** The vectors are
the production embedder's, taken from `settings.embedding_model`, because a comparison run
against a model the product does not use would answer the wrong question.

## What is embedded, and how it is stored

Two kinds of text, keyed so the comparison can find them:

- `doc:<document id>:<chunk id>` — one per gold-corpus chunk, its title and text, the same
  text the stop condition and the retrievers see.
- `query:<case id>` — one per curated multi-source case (`eval/stop/v1/cases.jsonl`).

The legacy replay reads int8 vectors. Fresh evidence also retains unquantised vectors
and measures quantisation error; small component errors are not proof that cosine error
is negligible. The corpus is development-only and cannot establish acceptance safety.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import sys
import time
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from eulen.accounts.ledger import ComputePurpose
from eulen.agent.stopcondition import unit
from eulen.inference.runtime import build_gateway_client
from eulen.inference.visual_embedding import served_by
from eulen.knowledge.models import EMBEDDING_DIMENSIONS
from tools import clients, spend
from tools.evaluation import gold as gold_set
from tools.stop_evidence import journal, prior_spend, require_evaluation_route

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
GOLD_DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "gold" / "v2"
STOP_DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "stop" / "v1"
VECTORS_PATH: Final = STOP_DIRECTORY / "vectors.json"

REQUEST_BATCH: Final = 32
"""Texts per provider call: large enough that the call count stays small, small enough that a
retry after one failure does not re-embed a whole corpus."""

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2
MODEL: Final = "qwen/qwen3-embedding-4b"
CONTEXT: Final = 32768
MODEL_EVIDENCE: Final = "https://openrouter.ai/qwen/qwen3-embedding-4b"
"""The production embedder on the model gateway (`eval/launch/openrouter_pricing.json`). The
committed `eval/stop/v1/vectors.json` was emitted with the previous provider's model and stays
the record of that collection; a new emission re-embeds with this one."""
logger = logging.getLogger(__name__)


def texts_to_embed() -> list[tuple[str, str]]:
    """Every `(key, text)` the comparison needs, in a stable order."""
    gold = gold_set.load(GOLD_DIRECTORY)
    rows: list[tuple[str, str]] = []
    for document in sorted(gold.documents, key=lambda item: item.id):
        for chunk in document.chunks:
            rows.append((f"doc:{document.id}:{chunk.id}", f"{document.title}\n{chunk.text}"))
    for line in (STOP_DIRECTORY / "cases.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        case = json.loads(line)
        rows.append((f"query:{case['id']}", str(case["query"])))
    # The single-answer scenario's queries too, so the semantic arm is measured on the same two
    # scenarios the deterministic one is.
    for pair in sorted(gold.pairs, key=lambda item: item.id):
        rows.append((f"query:{pair.id}", pair.query))
    return rows


def _quantise(vector: list[float]) -> tuple[int, str]:
    """L2-normalise, scale to int8, and return `(scale, base64 bytes)`.

    The scale is per vector and stored beside it, so a vector is reconstructed without a
    corpus-wide constant that would have to be regenerated with the file.
    """
    normalised = unit(vector)
    scale = 127.0
    quantised = bytes(
        max(-127, min(127, round(component * scale))) & 0xFF for component in normalised
    )
    return int(scale), base64.b64encode(quantised).decode("ascii")


def dequantise(scale: int, encoded: str) -> list[float]:
    """The stored vector back to floats, re-normalised. The comparison's only reader."""
    raw = base64.b64decode(encoded)
    values = [((byte + 128) % 256 - 128) / scale for byte in raw]
    return list(unit(values))


def plan() -> dict[str, Any]:
    rows = texts_to_embed()
    settings = load_settings(Environment.LOCAL)
    price = spend.evaluation_meter(settings).model_price(MODEL, datetime.now(UTC))
    return {
        "model": MODEL,
        "model_evidence": MODEL_EVIDENCE,
        "count": len(rows),
        "calls": (len(rows) + REQUEST_BATCH - 1) // REQUEST_BATCH,
        "context_tokens_per_text": CONTEXT,
        "maximum_provider_usd": str(price.cost_usd(input_tokens=CONTEXT * len(rows))),
        "price_version": price.version,
        "input_usd_per_million": str(price.input_per_million),
        "texts_sha256": hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest(),
        "validity": "Development only; no acceptance labels or quality inference",
    }


async def emit(
    destination: Path, evidence: Path, budget: Decimal, priors: list[Path]
) -> dict[str, Any]:
    settings = load_settings(Environment.LOCAL)
    require_evaluation_route(settings)
    if settings.embedding_model != MODEL:
        raise ValueError(
            "This registered development collection requires the production embedding model."
        )
    if not budget.is_finite() or budget <= 0 or evidence.exists() or destination.exists():
        raise ValueError("A finite approved cap and new evidence paths are required.")
    reserved = prior_spend(priors)
    meter = spend.evaluation_meter(settings)
    client = build_gateway_client(settings.model_copy(update={"inference_max_retries": 0}))
    rows = texts_to_embed()
    evidence.parent.mkdir(parents=True, exist_ok=True)
    journal(
        evidence,
        {
            "event": "registration",
            **plan(),
            "provider_cap_usd": str(budget),
            "previous_attempts_usd": str(reserved),
        },
    )
    vectors: dict[str, Any] = {}
    raw_vectors: dict[str, list[float]] = {}
    errors: list[float] = []
    tokens = 0
    async with clients.web() as http:
        recorder = spend.recorder(settings, http, Activity.RETRIEVAL_EVAL_TIER2)
        try:
            for start in range(0, len(rows), REQUEST_BATCH):
                batch = rows[start : start + REQUEST_BATCH]
                started = datetime.now(UTC)
                price = meter.model_price(MODEL, started)
                bound = price.cost_usd(input_tokens=CONTEXT * len(batch))
                if reserved + bound > budget:
                    raise ValueError(
                        "The approved aggregate budget cannot hold this embedding batch."
                    )
                reserved += bound
                identifier = str(start)
                journal(
                    evidence,
                    {
                        "event": "intent",
                        "id": identifier,
                        "bound_usd": str(bound),
                        "model": MODEL,
                        "started": started.isoformat(),
                        "texts": batch,
                    },
                )
                clock_started = time.perf_counter()
                answered = await client.embed(
                    [text for _, text in batch], model=MODEL, dimensions=EMBEDDING_DIMENSIONS
                )
                journal(
                    evidence,
                    {
                        "event": "receipt",
                        "id": identifier,
                        "response": {
                            "usage": asdict(answered.usage),
                            "model_requested": answered.model_requested,
                            "vectors_sha256": hashlib.sha256(
                                json.dumps(answered.vectors).encode()
                            ).hexdigest(),
                        },
                        "finished": datetime.now(UTC).isoformat(),
                        "latency_seconds": time.perf_counter() - clock_started,
                    },
                )
                usage = answered.usage
                if (
                    not served_by(MODEL, usage.model_served)
                    or type(usage.input_tokens) is not int
                    or not 0 <= usage.input_tokens <= CONTEXT * len(batch)
                    or usage.cached_input_tokens
                    or usage.output_tokens
                ):
                    raise ValueError(
                        "Embedding usage/model must match the registered priced request."
                    )
                used = spend.Usage(input_tokens=usage.input_tokens)
                priced = meter.price_call(
                    model_requested=MODEL,
                    model_served=MODEL,
                    at=started,
                    input_tokens=used.input_tokens,
                    cached_input_tokens=0,
                    output_tokens=0,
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
                    used, at=started, model=MODEL, purpose=ComputePurpose.EMBEDDING
                )
                reserved -= bound - priced.usd
                tokens += used.input_tokens
                for (key, _), vector in zip(batch, answered.vectors, strict=True):
                    normalised = list(unit(vector))
                    if len(normalised) != 1024:
                        raise ValueError(
                            "The configured Qwen model must return its full 1024 dimensions."
                        )
                    scale, encoded = _quantise(normalised)
                    reconstructed = dequantise(scale, encoded)
                    errors.append(
                        1 - sum(a * b for a, b in zip(normalised, reconstructed, strict=True))
                    )
                    raw_vectors[key] = normalised
                    vectors[key] = {"scale": scale, "dim": len(vector), "vector": encoded}
        finally:
            await client.aclose()
    document = {
        "what": (
            "L2-normalised int8-quantised embeddings of the gold corpus's documents and the "
            "curated multi-source queries, for the stop calibration's semantic comparison "
            "(§12.3). Derived by `tools/stop_embeddings.py emit`; the calibration reads it."
        ),
        "model": settings.embedding_model,
        "provider": settings.inference_provider,
        "tokens": tokens,
        "count": len(vectors),
        "vectors": vectors,
        "raw_vectors": raw_vectors,
        "maximum_self_cosine_quantisation_error": max(errors),
        "registration": plan(),
        "spend": recorder.report(),
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(document, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    journal(
        evidence,
        {"event": "complete", "tokens": tokens, "count": len(vectors), "spend": recorder.report()},
    )
    (destination.parent / "summary.json").write_text(
        json.dumps(
            {
                key: value
                for key, value in document.items()
                if key not in ("vectors", "raw_vectors")
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    logger.info("Embedded %s development texts, %s input tokens", len(vectors), tokens)
    return document


def load(path: Path | None = None) -> dict[str, Any]:
    """Read the committed vectors, or an empty map when the evidence is absent."""
    source = path or VECTORS_PATH
    if not source.exists():
        return {"model": None, "vectors": {}}
    stored: dict[str, Any] = json.loads(source.read_text(encoding="utf-8"))
    return stored


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stop_embeddings", description="§12.3's embedding evidence for the stop comparison."
    )
    parser.add_argument("command", choices=("plan", "emit"))
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--journal", type=Path)
    parser.add_argument("--budget-usd", type=Decimal)
    parser.add_argument("--prior-journal", type=Path, action="append", default=[])
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.command == "plan":
        if arguments.out is None:
            raise ValueError("plan requires an output path.")
        arguments.out.write_text(json.dumps(plan(), indent=2) + "\n", encoding="utf-8")
    else:
        if arguments.out is None or arguments.journal is None or arguments.budget_usd is None:
            raise ValueError("emit requires --out, --journal and an approved --budget-usd.")
        asyncio.run(
            emit(arguments.out, arguments.journal, arguments.budget_usd, arguments.prior_journal)
        )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
