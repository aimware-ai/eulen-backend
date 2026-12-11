"""The contextual memory block's manifest (`EULEN_MODULAR_MONOLITH.md` §5).

The memory panel, the lifecycle that decides what is remembered and the occasional review that
retires what has gone stale (§11). The judge that writes a fact after a turn, and the review, run
as the conversation block's job, because a turn is what causes them; what is
charged to this block is the embedding of a fact the student wrote or corrected themselves.
"""

from __future__ import annotations

from typing import Final

from eulen.accounts.metering import Action
from eulen.blocks import BlockManifest
from eulen.memory.router import router as memory_router

MANIFEST: Final = BlockManifest(
    name="memory",
    routes=(memory_router,),
    prompts=("eulen/memory/lifecycle.py", "eulen/memory/consolidation.py"),
    actions=frozenset({Action.MEMORY_EMBEDDING}),
    # Imported: the corpus and its re-embedding. Handed in: chat's embedding dispatch, the job a
    # stored fact is embedded by.
    needs=frozenset({"chat", "knowledge"}),
)
