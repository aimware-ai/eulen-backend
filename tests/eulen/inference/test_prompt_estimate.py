"""What a metered call is held for: the prompt *and* the tools the request sends (§9.3, §8.7).

**The estimate is one function on purpose.** `_estimated_input_tokens` is what an action's
hold and its fallback bound are both built from, so what a turn is held for and what it is
recorded as cannot disagree about the prompt's size. Its two addends are counted in
`tests/eulen/inference/test_tokens.py`; this module covers the composition, because the
composition is where the tool array can go missing without any other test noticing.

**No database, deliberately.** `test_metered.py` is Postgres-backed and skips when
`DATABASE_URL` is unset, which would leave the only assertion covering the tool term
unrun in exactly the environment a contributor works in. Every service here is
constructed against an unreachable address: `Database`, `RedisConnection` and
`BucketEngine` open nothing at construction, and this module only ever reads
`metering.settings`.
"""

from __future__ import annotations

import httpx2
import pytest

from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.tinybird import CostLedgerStream
from eulen.accounts.ledger import Purpose
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.inference.client import InferenceRequest
from eulen.inference.metered import _estimated_input_tokens
from eulen.inference.tokens import (
    REQUEST_FRAMING_TOKENS,
    THINKING_FRAMING_TOKENS,
    TOOLS_FRAMING_TOKENS,
    count_messages,
    count_tools,
)
from eulen.inference.tools import ToolDefinition, ToolRegistry, select_tools
from eulen.inference.wire import Message, serialise


@pytest.fixture
def metering(settings: AppSettings) -> CreditService:
    """A real `CreditService` whose collaborators are built and never used.

    Not a stand-in: `_estimated_input_tokens` reads `metering.settings` and nothing else,
    and the collaborators this process would otherwise need are lazy, so the service is
    the same object the deployed path builds.
    """
    return CreditService(
        settings,
        BucketEngine(RedisConnection(settings)),
        CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused"),
        database=Database(settings),
        overage_purchasable=True,
    )


def test_the_prompt_estimate_counts_the_tools_the_request_sends(
    metering: CreditService,
) -> None:
    """§9.3: a request offering tools sends a JSON Schema for each, and the provider counts
    those tokens on every turn — so a hold built from `messages` alone understated every
    tool-bearing call by the size of its array.

    Deleting the `count_tools` term leaves every other metered test green, because every
    request they make carries no tools; that is what this assertion exists for.
    """
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="search_corpus",
            description="Search the student's own sources.",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        )
    )
    request = InferenceRequest(
        messages=(Message.user("question"),),
        purpose=Purpose.CHAT,
        effort="high",
        tools=select_tools(registry),
    )

    assert request.tool_payloads(), "the request must actually offer a tool"
    estimate = _estimated_input_tokens(request, metering)
    messages_only = count_messages(
        serialise(
            request.messages,
            attachment_byte_budget=metering.settings.inference_attachment_byte_budget,
        )
    )

    framing = REQUEST_FRAMING_TOKENS + THINKING_FRAMING_TOKENS[request.effort]
    assert estimate - messages_only - framing == TOOLS_FRAMING_TOKENS + count_tools(
        request.tool_payloads()
    )
    assert estimate > messages_only
