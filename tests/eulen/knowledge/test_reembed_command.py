"""`python -m eulen.knowledge.reembed` says whether its pass completed (§30.1)."""

from __future__ import annotations

from typing import Any

import pytest

from config import Environment, load_settings
from eulen.knowledge import reembed


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (reembed.ReembedReport(memories=1), reembed.EXIT_OK),
        (reembed.ReembedReport(failed=True), reembed.EXIT_PARTIAL),
        (RuntimeError("no database"), reembed.EXIT_UNRUNNABLE),
    ],
)
def test_the_command_says_whether_the_pass_completed(
    monkeypatch: pytest.MonkeyPatch, outcome: object, status: int
) -> None:
    async def run(_settings: Any) -> reembed.ReembedReport:
        if isinstance(outcome, Exception):
            raise outcome
        assert isinstance(outcome, reembed.ReembedReport)
        return outcome

    monkeypatch.setattr(reembed, "run", run)
    monkeypatch.setattr(reembed, "configure_observability", lambda _settings: None)
    monkeypatch.setattr(reembed, "get_settings", lambda: load_settings(Environment.TEST))

    assert reembed.main() == status
