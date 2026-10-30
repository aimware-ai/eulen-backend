"""The platform-services tier's manifest (`EULEN_MODULAR_MONOLITH.md` §5.1, §3.4).

The tier declares itself exactly as a block does, so every process role's startup check covers
it: `require_available` proves the services blocks reach are able to run in this process, and
the settings they read are claimed once, by the package that reads them rather than by a block
that no longer does.

B4 moves notification delivery in, the one truncation rule that names a task on every surface
with it, and the two settings the mailer reads, claimed here rather than by `retention`, which
no longer reads them. B5 moves the diagram renderer in, and with it the two settings the
composition root builds `MermaidRenderer` from — its browser and its timeout — out of
`workspace`.
"""

from __future__ import annotations

from typing import Final

from eulen.blocks import BlockKind, BlockManifest

MANIFEST: Final = BlockManifest(
    name="services",
    kind=BlockKind.PLATFORM,
    settings=frozenset(
        {
            "diagram_render_browser_url",
            "diagram_render_timeout_seconds",
            "email_api_key",
            "email_from_address",
        }
    ),
)
