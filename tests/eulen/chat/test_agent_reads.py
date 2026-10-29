"""`chat.agent_reads`, the port the blocks read `agent` through (B6).

The implementation is registered by the composition root — `eulen/main.py`'s lifespan for
the API process and `eulen/worker.py`'s `on_startup` for the worker — so the unregistered
state is one no process should reach. Reaching it anyway is answered with a refusal that
names both places rather than with empty results: a Dashboard with no tasks is a wrong
answer, not a degraded one.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from eulen.agent.queries import AgentQueries
from eulen.chat.agent_reads import agent_reads, register_agent_reads


@pytest.fixture(autouse=True)
def unregistered() -> Iterator[None]:
    """Start and end with no registration, whatever a test leaves behind."""
    register_agent_reads(None)
    yield
    register_agent_reads(None)


def test_reading_without_a_registration_names_where_the_registration_belongs() -> None:
    with pytest.raises(RuntimeError) as raised:
        agent_reads()

    assert "main.py's lifespan" in str(raised.value)
    assert "worker.py's on_startup" in str(raised.value)


def test_a_registration_is_returned_until_it_is_withdrawn() -> None:
    reads = AgentQueries()
    register_agent_reads(reads)

    assert agent_reads() is reads

    register_agent_reads(None)
    with pytest.raises(RuntimeError):
        agent_reads()
