"""The platform-services tier's manifest (`EULEN_MODULAR_MONOLITH.md` §5.1, §3.4).

The tier declares itself exactly as a block does, so every process role's startup check covers
it: `require_available` proves the services blocks reach are able to run in this process, and
the settings they read are claimed once, by the package that reads them rather than by a block
that no longer does.

B4 moves notification delivery in, the one truncation rule that names a task on every surface
with it, and the settings the mailer reads, claimed here rather than by `retention`, which
no longer reads them — the key and the sender, and since §32.115 the endpoint, which CI's
end-to-end run of the account emails points at a capture server. B5 moves the diagram renderer
in, and with it the two settings the composition root builds `MermaidRenderer` and
`PictureRenderer` from — their browser and their timeout — out of `workspace`.
"""

from __future__ import annotations

from typing import Final

from eulen.blocks import BlockKind, BlockManifest, Extension
from eulen.services.diagrams import DIAGRAMS_EXTENSION
from eulen.services.mail import MAIL_EXTENSION

MANIFEST: Final = BlockManifest(
    name="services",
    kind=BlockKind.PLATFORM,
    settings=frozenset(
        {
            "diagram_render_browser_url",
            "diagram_render_timeout_seconds",
            "email_api_key",
            "email_api_url",
            "email_from_address",
        }
    ),
    # §3.3's two tier extension points. Both degrade (D5 (b), §32.44): a notification without
    # its email is still the durable row and the stream, and a diagram without its picture is
    # shown, and exported, as its source.
    extensions=(
        Extension(name=MAIL_EXTENSION, point="Mailer"),
        Extension(name=DIAGRAMS_EXTENSION, point="DiagramRenderer"),
    ),
    # Eulen's skill library (§15.6): the instructions it applies and the menu and selection call
    # it chooses them with, which chat, knowledge, agent and workspace all reach downward.
    prompts=("eulen/services/skills.py",),
)
