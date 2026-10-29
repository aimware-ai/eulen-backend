"""The agent query interface the retention blocks read through (B6).

The Dashboard and the recap call `agent_reads()` for agent work — the groups a student is
still in, their deadlines, their monitoring results, a suggested skill. The composition
root registers the implementation at startup (`eulen/main.py`'s lifespan,
`eulen/worker.py`'s `on_startup`); these tests call `dashboard.build` and `recap`'s
measurement over a bare session with no application behind them, so the real
implementation is registered here rather than a double. The queries themselves — their
predicates, ordering and limits — are part of what these tests assert on.

Emptied around each test, the same discipline `tests/eulen/analytics/test_streams.py`
applies to its registry: a registration that survived a test would carry into the next.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from eulen.agent.queries import AgentQueries
from eulen.chat.agent_reads import register_agent_reads


@pytest.fixture(autouse=True)
def agent_queries() -> Iterator[None]:
    register_agent_reads(AgentQueries())
    yield
    register_agent_reads(None)
