"""Run the bake-off suite against one candidate: `python -m tools.identity_bakeoff.run <name>`."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import sys
import time
from pathlib import Path
from typing import Any

import httpx2

from tools.identity_bakeoff import pki
from tools.identity_bakeoff.candidates.base import Candidate, Environment
from tools.identity_bakeoff.candidates.keycloak import Keycloak
from tools.identity_bakeoff.candidates.logto import Logto
from tools.identity_bakeoff.candidates.supabase import SupabaseAuth
from tools.identity_bakeoff.candidates.supabase_deployed import SupabaseAuthDeployed
from tools.identity_bakeoff.dockerx import (
    Container,
    Sampler,
    create_network,
    pull,
    remove_network,
    wait_http,
)
from tools.identity_bakeoff.flows import Browser, Mailpit, MockControl
from tools.identity_bakeoff.mock_providers import ALL_HOSTS
from tools.identity_bakeoff.results import PASS, Recorder
from tools.identity_bakeoff.suite import Suite

logger = logging.getLogger("identity_bakeoff")

CANDIDATES: dict[str, type[Candidate]] = {
    "supabase": SupabaseAuth,
    "keycloak": Keycloak,
    "logto": Logto,
    # Not one of the three: the winner, rebuilt as the deployment ships it. Selected on its own by
    # `.github/workflows/identity-deployed.yml`, which builds the image first, so a job that ran it
    # beside the others would measure a build against three measurements.
    "supabase-deployed": SupabaseAuthDeployed,
}
MAILPIT_IMAGE = "axllent/mailpit:v1.31.4"
MOCK_IMAGE = "python:3.13-slim"
REPOSITORY = Path(__file__).resolve().parents[2]
TLS_PORT = 8443
CONTROL_PORT = 8081
MAIL_PORT = 8025
MOCK_COMMAND = (
    "pip install -q --disable-pip-version-check 'pyjwt[crypto]' && "
    "exec python -m tools.identity_bakeoff.mock_providers --certs /certs"
)


def _host_facts() -> dict[str, Any]:
    facts: dict[str, Any] = {
        "cpu_count": os.cpu_count(),
        "python": platform.python_version(),
        "platform": platform.platform(),
    }
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        first = meminfo.read_text(encoding="utf-8").splitlines()[0]
        facts["mem_total_kib"] = int(first.split()[1])
    return facts


async def _save_logs(out: Path, name: str, containers: list[Container]) -> None:
    logs = out / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    for container in containers:
        text = await container.logs()
        (logs / f"{name}-{container.name}.log").write_text(text[-1_500_000:], encoding="utf-8")


async def run(name: str, out: Path) -> int:
    candidate_class = CANDIDATES[name]
    recorder = Recorder(name, out)
    recorder.number("host", _host_facts())
    network = f"bakeoff-{name}"
    certs = out / "certs"
    pki.write_authority_and_server(certs, list(ALL_HOSTS))
    pki.write_apple_team_key(certs)

    mail = Container("mailpit", MAILPIT_IMAGE)
    mock = Container("mock-providers", MOCK_IMAGE)
    helpers = [mail, mock]
    browser = Browser(certs / pki.CA_FILE, TLS_PORT)
    mailbox = Mailpit(f"http://127.0.0.1:{MAIL_PORT}")
    control = MockControl(f"http://127.0.0.1:{CONTROL_PORT}")
    http = httpx2.AsyncClient(timeout=60.0)
    candidate: Candidate | None = None
    sampler: Sampler | None = None
    exit_code = 0
    try:
        started = time.monotonic()
        pulls: dict[str, float] = {}
        for image in (MAILPIT_IMAGE, MOCK_IMAGE):
            pulls[image] = round(await pull(image), 2)
        await create_network(network)
        await mail.start(
            network=network,
            aliases=["mailpit"],
            ports={MAIL_PORT: 8025},
            env={"MP_SMTP_AUTH_ACCEPT_ANY": "1", "MP_SMTP_AUTH_ALLOW_INSECURE": "1"},
        )
        await mock.start(
            network=network,
            aliases=list(ALL_HOSTS),
            env={"PYTHONPATH": "/repo", "PYTHONDONTWRITEBYTECODE": "1"},
            volumes={str(REPOSITORY / "tools"): "/repo/tools", str(certs): "/certs"},
            ports={TLS_PORT: 443, CONTROL_PORT: 8080},
            command=["sh", "-c", MOCK_COMMAND],
        )
        await wait_http(f"http://127.0.0.1:{CONTROL_PORT}/_ctl/health", timeout=180.0)
        await wait_http(f"http://127.0.0.1:{MAIL_PORT}/api/v1/messages", timeout=60.0)
        recorder.number("helpers_ready_seconds", round(time.monotonic() - started, 2))

        env = Environment(
            work=out,
            certs=certs,
            network=network,
            mock_tls_port=TLS_PORT,
            browser=browser,
            mail=mailbox,
            mock=control,
            http=http,
        )
        candidate = candidate_class(env)
        for image in (candidate.identity_container.image, candidate.database_container.image):
            pulls[image] = round(await pull(image), 2)
        recorder.number("image_pull_seconds", pulls)
        sampler = Sampler([candidate.identity_container.name, candidate.database_container.name])
        sampler.start()
        await Suite(candidate, env, recorder, sampler).run()
        # The JSON was always the verdict; this makes the process one too. Every check's status has
        # been written out all along, but the step stayed green while gates failed — which is how
        # the deployment's own run reported success with two of its gates failed, and a step
        # nobody can rely on is worse than no step.
        failed_gates = [
            check.id for check in recorder.checks if check.gate and check.status != PASS
        ]
        if failed_gates:
            logger.error(
                "[%s] gates that did not pass: %s", candidate.name, ", ".join(failed_gates)
            )
            exit_code = 1
    except Exception:
        logger.exception("the run stopped early")
        recorder.number("run_error", "see logs")
        exit_code = 1
    finally:
        if sampler is not None:
            await sampler.stop()
            recorder.number(
                "samples",
                [
                    {"t": s.t, "name": s.name, "cpu": s.cpu_percent, "mem": s.memory_bytes}
                    for s in sampler.samples
                ],
            )
        recorder.write()
        try:
            (out / f"{name}-mock-log.json").write_text(
                json.dumps(await control.log(), indent=1), encoding="utf-8"
            )
        except Exception:
            logger.warning("could not save the mock log", exc_info=True)
        await _save_logs(out, name, [*helpers, *(candidate.containers if candidate else [])])
        if candidate is not None:
            await candidate.stop()
        for helper in helpers:
            await helper.stop()
        await remove_network(network)
        await browser.aclose()
        await mailbox.aclose()
        await control.aclose()
        await http.aclose()
    return exit_code


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", choices=sorted(CANDIDATES))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    # Docker bind mounts need absolute host paths; a relative one is read as a volume name.
    raise SystemExit(asyncio.run(run(args.candidate, args.out.resolve())))


if __name__ == "__main__":
    main()
