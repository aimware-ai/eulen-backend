"""Two receipt-capped production visual-client calls; transport verification only."""

from __future__ import annotations

import argparse
import asyncio
import io
import math
import os
from decimal import Decimal
from pathlib import Path

import httpx2
from PIL import Image, ImageDraw

from config import Environment, load_settings
from eulen.inference.client import CredentialReference
from eulen.inference.visual_embedding import VisualEmbeddingClient
from tools.stop_evidence import journal, require_evaluation_route
from tools.stop_workload import VISUAL, Receipts


async def run(path: Path, cap: Decimal, priors: list[Path]) -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise ValueError("Live contract verification runs only in scoped GitHub Actions.")
    if path.exists():
        raise ValueError("Contract evidence must not overwrite an earlier attempt.")
    settings = load_settings(Environment.TEST)
    require_evaluation_route(settings)
    receipts = Receipts(
        path,
        cap,
        priors,
        Path(".stopping-workload-pool/visual-vectors.jsonl"),
        visual_only=True,
    )
    journal(
        path,
        {
            "event": "registration",
            "model": VISUAL,
            "calls": 2,
            "cap_usd": str(cap),
            "prior_reserved_usd": str(receipts.reserved),
            "sha": os.environ.get("GITHUB_SHA"),
            "validity": "Synthetic transport fixture; no quality or acceptance claim.",
            "schema": "https://docs.deepinfra.com/api-reference/embeddings/openai-embeddings",
        },
    )
    page = Image.new("RGB", (640, 160), "white")
    ImageDraw.Draw(page).text((24, 60), "Mitosis separates chromosomes.", fill="black")
    buffer = io.BytesIO()
    page.save(buffer, format="PNG")
    async with httpx2.AsyncClient(
        event_hooks={"request": [receipts.request], "response": [receipts.response]},
        trust_env=False,
    ) as http:
        client = VisualEmbeddingClient(
            base_url="https://api.deepinfra.com/v1/inference",
            model=VISUAL,
            credential=CredentialReference(
                entry_point="INFERENCE_API_KEY",
                read=lambda: settings.inference_api_key,
            ),
            timeout_seconds=60,
            max_retries=0,
            image_long_side=640,
            jpeg_quality=90,
            page_text_characters=200,
            http_client=http,
        )
        query = await client.embed_query("How are chromosomes separated during mitosis?")
        document = await client.embed_document(
            image=buffer.getvalue(),
            text="Mitosis separates chromosomes.",
        )
    for result in (query, document):
        if (
            len(result.vector) != 2048
            or not all(math.isfinite(value) for value in result.vector)
            or not any(result.vector)
        ):
            raise ValueError("The production visual index requires finite nonzero 2048-d vectors.")
    journal(
        path,
        {
            "event": "complete",
            "calls": 2,
            "accounted_usd": str(receipts.reserved),
            "query_tokens": query.input_tokens,
            "document_tokens": document.input_tokens,
            "dimensions": 2048,
            "quality_validated": False,
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--budget-usd", type=Decimal, required=True)
    parser.add_argument("--prior-journal", type=Path, action="append", default=[])
    args = parser.parse_args()
    asyncio.run(run(args.out, args.budget_usd, args.prior_journal))


if __name__ == "__main__":
    main()
