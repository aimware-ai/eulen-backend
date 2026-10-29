"""The per-process memory collaborators, assembled once (§11.4, §30.1).

One field, and it earns the module: a fact's vector is computed by a job the conversation
block registers, on a queue it resolves, and `memory` may not reach up for either
(`EULEN_MODULAR_MONOLITH.md` B7). So the panel is handed the *dispatch* — a callable that
queues the work — and the composition root, which knows both blocks, is the only place that
wires one to the other.

Built in the application's lifespan and read off `app.state`, the shape `BillingRuntime` and
`AccountsRuntime` take, so a test can replace the dispatcher without reaching into a handler.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final

from fastapi import Request

STATE_ATTRIBUTE: Final = "memory"
"""Where the runtime lives on `app.state`."""

EmbeddingDispatch = Callable[[uuid.UUID], Awaitable[None]]
"""Asks for a fact's embedding job to be queued (§11.4)."""


@dataclass(frozen=True, slots=True)
class MemoryRuntime:
    """What the memory routes need from the rest of the process."""

    dispatch_embedding: EmbeddingDispatch
    """The conversation block's own dispatch of its `embed_memory` job, injected.

    Never `None`, and it does not need to be optional: a deployment with no broker or no
    embedding model degrades inside that call — the fact stays rankable on its keyword and
    recency arms (§11.6) — so a write is never refused over its vector.
    """


def memory_runtime(request: Request) -> MemoryRuntime:
    """The memory runtime this application was built with."""
    runtime = getattr(request.app.state, STATE_ATTRIBUTE, None)
    if not isinstance(runtime, MemoryRuntime):  # pragma: no cover — wiring defect
        raise RuntimeError(
            "The memory runtime is not registered on this application; "
            "`create_app` builds it in the lifespan."
        )
    return runtime
