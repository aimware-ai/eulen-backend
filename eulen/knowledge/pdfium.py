"""The one lock PDFium is used under (§32.82).

PDFium, the library `pypdfium2` wraps, is not thread-safe: its documentation forbids calling it
from two threads at once, "not even with different documents". Two callers in this process
reach it from `asyncio.to_thread` — the ingestion pipeline's page renderer
(`ingestion/ocr.py`) and the web path's PDF reader (`external/pdf.py`) — so a student's upload
being rendered while another's search is reading a PDF would be two threads inside PDFium. That
is a process crash and not an exception, and no test that runs one caller at a time would ever
show it. Every use of PDFium in this package takes this lock.
"""

from __future__ import annotations

import threading
from typing import Final

PDFIUM_LOCK: Final = threading.RLock()
"""Held for as long as any PDFium object is in use; reentrant so a function that holds it may
call one that also takes it."""

__all__ = ["PDFIUM_LOCK"]
