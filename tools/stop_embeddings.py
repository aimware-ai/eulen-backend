"""The embedding evidence the stop calibration's semantic arm is compared on (§12.3, §32.47).

```
uv run python -m tools.stop_embeddings emit
```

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

- `doc:<document id>` — one per gold-corpus document, its title and one of its chunks, the same
  text the stop condition and the retrievers see.
- `query:<case id>` — one per curated multi-source case (`eval/stop/v1/cases.jsonl`).

Stored as a JSON envelope holding L2-normalised vectors quantised to int8 with a per-vector
scale, base64-encoded. Quantisation is what makes committing them reasonable — a float32 matrix
would be tens of megabytes — and the error it introduces (about 1/127 per component, on unit
vectors) is two orders of magnitude below the differences the comparison reads. The file is
therefore evidence, not a model artifact: it is regenerable from the provider and its sha256 is
recorded by the calibration record.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from eulen.inference.runtime import build_inference_client
from eulen.knowledge.evaluation import gold as gold_set

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
GOLD_DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "gold" / "v2"
STOP_DIRECTORY: Final = REPOSITORY_ROOT / "eval" / "stop" / "v1"
VECTORS_PATH: Final = STOP_DIRECTORY / "vectors.json"

REQUEST_BATCH: Final = 32
"""Texts per provider call: large enough that the call count stays small, small enough that a
retry after one failure does not re-embed a whole corpus."""

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2


def texts_to_embed() -> list[tuple[str, str]]:
    """Every `(key, text)` the comparison needs, in a stable order."""
    gold = gold_set.load(GOLD_DIRECTORY)
    rows: list[tuple[str, str]] = []
    for document in sorted(gold.documents, key=lambda item: item.id):
        for chunk in document.chunks:
            rows.append((f"doc:{document.id}:{chunk.id}", f"{document.title}. {chunk.text}"))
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
    norm = sum(component * component for component in vector) ** 0.5
    if norm == 0.0:
        return 1, base64.b64encode(bytes(len(vector))).decode("ascii")
    unit = [component / norm for component in vector]
    scale = 127.0
    quantised = bytes(max(-127, min(127, round(component * scale))) & 0xFF for component in unit)
    return int(scale), base64.b64encode(quantised).decode("ascii")


def dequantise(scale: int, encoded: str) -> list[float]:
    """The stored vector back to floats, re-normalised. The comparison's only reader."""
    raw = base64.b64decode(encoded)
    values = [((byte + 128) % 256 - 128) / scale for byte in raw]
    norm = sum(value * value for value in values) ** 0.5
    return [value / norm for value in values] if norm else values


async def emit(destination: Path) -> dict[str, Any]:
    settings = load_settings(Environment.LOCAL)
    if not settings.embedding_model:
        print(  # noqa: T201 — this is a CLI
            "EMBEDDING_MODEL is not configured, so there is nothing to embed.", file=sys.stderr
        )
        raise SystemExit(EXIT_UNRUNNABLE)
    client = build_inference_client(settings)
    rows = texts_to_embed()
    vectors: dict[str, Any] = {}
    tokens = 0
    for start in range(0, len(rows), REQUEST_BATCH):
        batch = rows[start : start + REQUEST_BATCH]
        answered = await client.embed([text for _, text in batch], model=settings.embedding_model)
        tokens += answered.usage.input_tokens
        for (key, _), vector in zip(batch, answered.vectors, strict=True):
            scale, encoded = _quantise(list(vector))
            vectors[key] = {"scale": scale, "dim": len(vector), "vector": encoded}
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
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(document, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"embedded {len(vectors)} texts, {tokens} input tokens -> {destination}")  # noqa: T201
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
    parser.add_argument("command", choices=("emit",))
    parser.add_argument("--out", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.command == "emit":
        asyncio.run(emit(arguments.out or VECTORS_PATH))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
