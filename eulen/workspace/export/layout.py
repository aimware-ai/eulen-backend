"""The measurements every Office renderer lays a document out with (B12).

**Shared because two renderers need them, and the renderers are independent.** DOCX and
PPTX both place a diagram at the size it was drawn, and both set a diagram's source in a
monospaced face when there is no picture. Neither may import the other — `export-renderers`
holds them apart — so what they share lives here, beside `bidi.py` and `metadata.py`, the
same way direction and document properties do.
"""

from __future__ import annotations

MONOSPACE = "Courier New"
"""A face every Office install carries, so a diagram's source keeps its alignment."""

EMU_PER_CSS_PIXEL = 9_525
"""914,400 EMU to the inch over CSS's 96 pixels to the inch."""


__all__ = [
    "EMU_PER_CSS_PIXEL",
    "MONOSPACE",
]
