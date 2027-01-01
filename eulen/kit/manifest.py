"""The Eulen Kit's manifest (`EULEN_MODULAR_MONOLITH.md` §5).

The keys a person manages and the surface their programs use (§16.7). Every experience it offers is
another block's work, asked for through that block's own functions, so it has no job, schedule or
metered action of its own, and no prompt but the files it writes out for work that reads none.
"""

from __future__ import annotations

from typing import Final

from eulen.blocks import BlockManifest
from eulen.kit.keys_router import router as keys_router
from eulen.kit.protocol_router import router as protocol_router

MANIFEST: Final = BlockManifest(
    name="kit",
    routes=(keys_router, protocol_router),
    prompts=("eulen/kit/runners.py",),
    # Imported: a chat turn and the thread it is in, a Deep Research run and a Council session, and
    # a draft and a card set written without being stored, and what an answer rests on.
    needs=frozenset({"agent", "chat", "knowledge", "workspace"}),
)
