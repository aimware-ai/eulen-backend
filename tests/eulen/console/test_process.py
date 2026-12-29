"""The console's line in the `Procfile`: how the process is started."""

from __future__ import annotations

import re

from tests.conftest import REPOSITORY_ROOT


def _process(name: str) -> str:
    procfile = (REPOSITORY_ROOT / "Procfile").read_text(encoding="utf-8")
    (command,) = re.findall(rf"^{name}: (.+)$", procfile, flags=re.MULTILINE)
    return str(command)


class TestTheProcfile:
    def test_the_console_is_started_from_its_own_factory(self) -> None:
        command = _process("console")

        assert command.startswith("uvicorn eulen.console.main:create_app --factory ")
        assert "--host 0.0.0.0 --port $PORT" in command

    def test_it_believes_the_same_proxies_as_the_api(self) -> None:
        """The dashboard's server reaches it over the same private network the edge reaches
        the API over, so the two trust the forwarding headers of the same peers."""

        def trusted(command: str) -> str:
            (networks,) = re.findall(r"--forwarded-allow-ips ([\w.:/,]+)", command)
            return str(networks)

        assert trusted(_process("console")) == trusted(_process("api"))
