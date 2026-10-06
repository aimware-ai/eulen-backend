"""What a run records: checks with a verdict, numbers with a unit, and the evidence behind both."""

from __future__ import annotations

import contextlib
import json
import logging
import time
import traceback
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PASS = "pass"
FAIL = "fail"
ERROR = "error"
INFO = "info"
UNSUPPORTED = "unsupported"


@dataclass(slots=True)
class Check:
    id: str
    group: str
    title: str
    status: str
    gate: bool
    detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    seconds: float = 0.0


class CheckContext:
    """Handed to a check's body: collects evidence and lets the body set a non-default verdict."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.verdict: str | None = None
        self.detail = ""

    def info(self, detail: str = "") -> None:
        """Record the observation without judging it."""
        self.verdict = INFO
        self.detail = detail

    def unsupported(self, detail: str) -> None:
        """The candidate has no way to do this."""
        self.verdict = UNSUPPORTED
        self.detail = detail

    def fail(self, detail: str) -> None:
        """The candidate did it wrongly; the check continues so evidence is still gathered."""
        self.verdict = FAIL
        self.detail = detail


class Recorder:
    """The result file for one candidate in one run."""

    def __init__(self, candidate: str, output: Path) -> None:
        self.candidate = candidate
        self.output = output
        self.checks: list[Check] = []
        self.numbers: dict[str, Any] = {}
        self.setup: dict[str, Any] = {}
        output.mkdir(parents=True, exist_ok=True)

    @contextlib.asynccontextmanager
    async def check(
        self, check_id: str, group: str, title: str, *, gate: bool = False
    ) -> AsyncIterator[CheckContext]:
        ctx = CheckContext()
        started = time.monotonic()
        status = PASS
        detail = ""
        try:
            yield ctx
            if ctx.verdict is not None:
                status, detail = ctx.verdict, ctx.detail
        except AssertionError as error:
            status, detail = FAIL, str(error) or "assertion failed"
        except Exception as error:
            status = ERROR
            detail = f"{type(error).__name__}: {error}"
            ctx.data["traceback"] = traceback.format_exc()[-2500:]
        record = Check(
            id=check_id,
            group=group,
            title=title,
            status=status,
            gate=gate,
            detail=detail,
            data=ctx.data,
            seconds=round(time.monotonic() - started, 3),
        )
        self.checks.append(record)
        logger.info("[%s] %-11s %s %s", self.candidate, status.upper(), check_id, detail[:160])

    def number(self, key: str, value: Any) -> None:
        self.numbers[key] = value

    def write(self) -> Path:
        path = self.output / f"{self.candidate}.json"
        payload = {
            "candidate": self.candidate,
            "checks": [asdict(check) for check in self.checks],
            "numbers": self.numbers,
            "setup": self.setup,
        }
        path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        return path
