"""Two receipt-capped production visual-client calls; transport verification only."""

from __future__ import annotations

import argparse
import asyncio
import io
from decimal import Decimal
from pathlib import Path

import httpx2
from PIL import Image, ImageDraw

from config import Environment, load_settings
from eulen.inference.client import CredentialReference
from eulen.inference.visual_embedding import VisualEmbeddingClient, _image_data_uri
from eulen.knowledge.models import VISUAL_EMBEDDING_DIMENSIONS
from tools import spend as development_spend
from tools.stop_evidence import journal, require_commit, require_evaluation_route
from tools.stop_workload import ACTIVITY, VISUAL, Receipts

PAGE_TEXT = "Mitosis separates replicated chromosomes into two identical nuclei."


async def run(path: Path, cap: Decimal, priors: list[Path], sha: str) -> None:
    require_commit(sha)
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
            "sha": sha,
            "validity": "Synthetic transport fixture; no quality or acceptance claim.",
            "schema": "https://openrouter.ai/docs/api/reference/embeddings",
        },
    )
    # A full page rendered at the production settings. Its data URI is far longer than
    # the model's whole context, so a successful call reporting few input tokens can only
    # mean the provider read the pixels, not the URI as text (the September failure mode).
    page = Image.new("RGB", (1224, 1584), "white")
    draw = ImageDraw.Draw(page)
    for row in range(70):
        draw.text((48, 40 + row * 21), f"{row:02d} {PAGE_TEXT}", fill="black")
    buffer = io.BytesIO()
    page.save(buffer, format="PNG")
    uri = _image_data_uri(
        buffer.getvalue(),
        long_side=settings.visual_embedding_image_long_side,
        jpeg_quality=settings.visual_embedding_jpeg_quality,
    )
    if len(uri) <= 8 * PIXEL_PROOF_TOKENS:
        raise ValueError("The fixture must be too large to fit the context as text.")
    async with (
        httpx2.AsyncClient(
            event_hooks={"request": [receipts.request], "response": [receipts.response]},
            trust_env=False,
        ) as http,
        httpx2.AsyncClient() as register_http,
    ):
        receipts.spend = development_spend.recorder(settings, register_http, ACTIVITY)
        client = VisualEmbeddingClient(
            base_url="https://openrouter.ai/api/v1",
            model=VISUAL,
            credential=CredentialReference(
                entry_point="MODEL_GATEWAY_API_KEY",
                read=lambda: settings.model_gateway_api_key,
            ),
            dimensions=VISUAL_EMBEDDING_DIMENSIONS,
            timeout_seconds=60,
            max_retries=0,
            image_long_side=settings.visual_embedding_image_long_side,
            jpeg_quality=settings.visual_embedding_jpeg_quality,
            page_text_characters=settings.visual_embedding_page_text_characters,
            http_client=http,
        )
        query = await client.embed_query("How are chromosomes separated during mitosis?")
        document = await client.embed_document(image=buffer.getvalue(), text=PAGE_TEXT)
    # The client itself refuses a non-finite or all-zero vector; the index's width is ours.
    if any(len(result.vector) != 2048 for result in (query, document)):
        raise ValueError("The production visual index requires 2048-d vectors.")
    if not query.input_tokens < document.input_tokens < PIXEL_PROOF_TOKENS:
        raise ValueError("The document call did not consume the page as an image.")
    journal(
        path,
        {
            "event": "complete",
            "calls": 2,
            "accounted_usd": str(receipts.reserved),
            "query_tokens": query.input_tokens,
            "document_tokens": document.input_tokens,
            "dimensions": 2048,
            "image_uri_characters": len(uri),
            "image_consumed": True,
            "quality_validated": False,
        },
    )


PIXEL_PROOF_TOKENS = 10_240
"""The token count a page read as pixels stays under, and its data URI read as text exceeds
(at no more than eight characters a token). A document call reporting fewer tokens than this,
for a URI longer than eight times it, can only have read the image — the September failure
mode was the URI read as text. Fixed rather than the model's context, because the page
embedder's context (128,000 tokens) would hold the URI as text and prove nothing."""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--budget-usd", type=Decimal, required=True)
    parser.add_argument("--prior-journal", type=Path, action="append", default=[])
    parser.add_argument(
        "--sha", required=True, help="The commit measured; the workflow passes $GITHUB_SHA."
    )
    args = parser.parse_args()
    asyncio.run(run(args.out, args.budget_usd, args.prior_journal, args.sha))


if __name__ == "__main__":
    main()
