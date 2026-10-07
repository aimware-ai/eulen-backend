"""The deployed candidate is a test driver, and a driver can be wrong about the deployment.

`_deployment_environment()` is the only place where what the battery runs meets what the entrypoint
insists on, and getting it wrong costs a six-minute CI round trip per variable. The first `Identity
deployed` run stopped at `GOTRUE_SMTP_USER is required` — the guard working exactly as designed, and
the driver short by one variable that the harness had no reason to set. So the entrypoint is asked
here, locally, with the driver's own environment: the same question, in a second, instead of a
container start later.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Final

import httpx2
import pytest

from tests.vendors.supabase_auth.test_entrypoint import _run_with, _shims
from tools.identity_bakeoff import pki
from tools.identity_bakeoff.candidates.base import Environment
from tools.identity_bakeoff.candidates.supabase_deployed import SupabaseAuthDeployed
from tools.identity_bakeoff.flows import Browser, Mailpit, MockControl
from tools.identity_bakeoff.mock_providers import ALL_HOSTS

SHELL: Final = shutil.which("sh")
posix_shell = pytest.mark.skipif(
    SHELL is None or os.name == "nt", reason="the entrypoint runs under a POSIX shell"
)


@posix_shell
def test_the_driver_supplies_everything_the_entrypoint_insists_on(tmp_path: Path) -> None:
    """A variable the entrypoint insists on and the driver omits is a battery that never starts."""
    certs = tmp_path / "certs"
    pki.write_authority_and_server(certs, list(ALL_HOSTS))
    pki.write_apple_team_key(certs)
    work = tmp_path / "work"
    work.mkdir()
    environment = Environment(
        work=work,
        certs=certs,
        network="diag",
        mock_tls_port=8443,
        browser=Browser(certs / pki.CA_FILE, 8443),
        mail=Mailpit("http://127.0.0.1:1"),
        mock=MockControl("http://127.0.0.1:1"),
        http=httpx2.AsyncClient(timeout=5.0),
    )
    candidate = SupabaseAuthDeployed(environment)
    _shims(tmp_path)
    deployed = {
        **candidate._deployment_environment(),
        # The volume's path belongs to the container; here it only has to be writable, and the
        # supervisor's interval has to be shorter than the stand-in server's life.
        "AUTH_BASE_DIR": str(tmp_path / "auth"),
        "AUTH_ROTATION_POLL_SECONDS": "1",
        "AUTH_TEST_LOG": str(tmp_path / "calls.log"),
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    ran = _run_with(deployed)

    # 7 is the stand-in `auth`'s own exit status: the script got through the whole boot sequence,
    # supervised the server and propagated its failure. A refusal exits 64 and says why on stderr,
    # which is the message worth reading when this fails.
    assert ran.returncode == 7, ran.stderr
