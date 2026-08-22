"""Developer tooling that runs against the repository rather than in the service.

Nothing here is imported by application code or shipped in a process role (§30.1); these
are checks the toolchain runs — `pre-commit` locally and GitHub Actions on every merge
(§29.1).
"""

from __future__ import annotations

__all__: list[str] = []
