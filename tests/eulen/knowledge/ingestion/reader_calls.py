"""What `test_apart.py` sends to a child process, which imports it by name
(`tests/eulen/knowledge/external/reader_calls.py`)."""

from __future__ import annotations

import re
from pathlib import Path

from eulen.knowledge.ingestion import apart


def memory_to_probe(data: bytes) -> int:
    apart._probe((data, None, 60.0))
    return most_held(None)


def memory_to_render(data: bytes) -> int:
    apart._render((data, (1, 2, 3), 200, 60.0))
    return most_held(None)


def most_held(_: object) -> int:
    """The most address space this process has held, in bytes (Linux)."""
    status = Path("/proc/self/status").read_text(encoding="utf-8")
    found = re.search(r"VmPeak:\s+(\d+) kB", status)
    assert found is not None
    return int(found[1]) * 1024
