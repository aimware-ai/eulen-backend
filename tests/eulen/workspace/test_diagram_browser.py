"""The diagram browser's deployment (`deploy/diagram-browser/`, §16.4.1).

**The server and the client are one Playwright release.** `worker-long-running` reaches the
browser with the Python client `uv.lock` pins, and Playwright refuses — or worse, subtly
misbehaves — across releases. These tests fail the build the moment the image, its npm
package and the lock disagree, so an upgrade is one reviewed change rather than a production
outage discovered on the first export.

**The token is the credential**, so `serve.sh` must refuse to serve without a real one, and
must never put it in an argument list. Run here against stand-in `node` and `playwright`
executables on `PATH`, which record how they were started.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tomllib
from importlib import metadata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy" / "diagram-browser"
DOCKERFILE = (DEPLOY / "Dockerfile").read_text(encoding="utf-8")


def _locked_playwright() -> str:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    (version,) = (
        package["version"] for package in lock["package"] if package["name"] == "playwright"
    )
    return str(version)


def test_the_image_is_the_locked_playwright_release() -> None:
    locked = _locked_playwright()

    assert metadata.version("playwright") == locked
    base = re.search(
        r"^FROM mcr\.microsoft\.com/playwright:v([\d.]+)-noble@sha256:[0-9a-f]{64}$",
        DOCKERFILE,
        re.M,
    )
    assert base is not None, "the base image must be a tagged, digest-pinned Playwright image"
    assert base.group(1) == locked
    assert f"ARG PLAYWRIGHT_VERSION={locked}" in DOCKERFILE


def test_the_image_installs_the_faces_diagrams_are_set_in() -> None:
    """`MERMAID_CONFIGS` and every chart name Noto Sans and Noto Naskh Arabic, and a picture's
    words are set by the browser alone: it must have them."""
    assert "fonts-noto-core" in DOCKERFILE


def test_the_image_ships_the_authenticating_proxy() -> None:
    """`serve.sh` starts `proxy.mjs`; an image missing it would start nothing."""
    assert "COPY --chmod=0644 deploy/diagram-browser/proxy.mjs" in DOCKERFILE
    assert (DEPLOY / "proxy.mjs").is_file()


def test_the_service_config_builds_this_image() -> None:
    import json

    config = json.loads((DEPLOY / "railway.json").read_text(encoding="utf-8"))

    assert config["build"] == {
        "builder": "DOCKERFILE",
        "dockerfilePath": "deploy/diagram-browser/Dockerfile",
        "watchPatterns": ["deploy/diagram-browser/**"],
    }
    assert config["deploy"]["restartPolicyType"] == "ALWAYS"


# ------------------------------------------------------------------------ serve.sh ---

SHELL = shutil.which("sh")
posix_shell = pytest.mark.skipif(
    SHELL is None or os.name == "nt", reason="serve.sh runs under a POSIX shell"
)


def _serve(tmp_path: Path, **environment: str) -> subprocess.CompletedProcess[str]:
    """Run `serve.sh` with a stand-in `node`, which records how it was started.

    `playwright` is stood in for as well, so a `serve.sh` that still started it directly would
    fail rather than quietly serve.
    """
    for name, script in (
        (
            "node",
            '#!/bin/sh\nprintf "%s\\n" "$@"\nprintf "token-in-environment=%s\\n" '
            '"${DIAGRAM_BROWSER_TOKEN:+yes}"\n',
        ),
        ("playwright", '#!/bin/sh\nprintf "playwright-was-started\\n"\n'),
    ):
        stand_in = tmp_path / name
        stand_in.write_text(script, encoding="utf-8")
        stand_in.chmod(0o755)
    assert SHELL is not None
    return subprocess.run(
        [SHELL, str(DEPLOY / "serve.sh")],
        env={"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", **environment},
        capture_output=True,
        text=True,
        check=False,
    )


@posix_shell
@pytest.mark.parametrize(
    "token",
    ["", "short", "x" * 31, "a" * 31 + "/", "a" * 40 + "?x", "a" * 40 + " b"],
)
def test_the_server_refuses_to_start_without_a_real_token(tmp_path: Path, token: str) -> None:
    served = _serve(tmp_path, DIAGRAM_BROWSER_TOKEN=token)

    assert served.returncode == 64
    assert "DIAGRAM_BROWSER_TOKEN" in served.stderr
    assert served.stdout == ""


@posix_shell
def test_the_server_hands_the_token_over_in_the_environment_only(tmp_path: Path) -> None:
    """The credential never reaches an argument list (`proxy.mjs`).

    `playwright run-server --path /<token>` put it in the server's argv, which `ps` and
    `/proc/<pid>/cmdline` expose to every process in the container. `serve.sh` now starts the
    proxy, which authenticates the request itself and starts Playwright with no secret at all.
    """
    token = "Ab0_-" * 8

    served = _serve(tmp_path, DIAGRAM_BROWSER_TOKEN=token, PORT="3000")

    assert served.returncode == 0, served.stderr
    assert served.stdout.split() == [
        "/usr/local/bin/diagram-browser-proxy.mjs",
        "token-in-environment=yes",
    ]
    assert token not in served.stdout
    assert token not in served.stderr
    assert "playwright-was-started" not in served.stdout
