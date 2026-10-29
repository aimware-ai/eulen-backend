"""The platform-services tier's manifest (`EULEN_MODULAR_MONOLITH.md` §5.1, §3.4).

The tier declares itself exactly as a block does, so every process role's startup check covers
it: `require_available` proves the services blocks reach are able to run in this process, and
the settings they read are claimed once, by the package that reads them rather than by a block
that no longer does.

Nothing but itself, so far: WP-P creates the tier, and B4 and B5 move into it, each bringing the
settings its own manifest claims — `email_api_key` and `email_from_address` out of `retention`
for notification delivery, `diagram_render_browser_url` out of `workspace` for the diagram
renderer.
"""

from __future__ import annotations

from typing import Final

from eulen.blocks import BlockKind, BlockManifest

MANIFEST: Final = BlockManifest(name="services", kind=BlockKind.PLATFORM)
