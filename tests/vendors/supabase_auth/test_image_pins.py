"""The identity service's build (`vendors/supabase_auth/image/`, §5.2).

**The image the gates were earned on is the image that deploys.** The identity bake-off measured
the official upstream image at a specific release, and the contract battery behind those 25 gates is
only evidence about *that* artifact. `pins.py` writes the release and the digest down once; the
Dockerfile builds on them and the bake-off's deployed candidate runs what the Dockerfile builds, so
these tests are what keep the three from drifting apart silently.

**The rotation's runtime is the backend's versions.** `rotation/` runs in this image and not in the
application's virtualenv, so nothing but a test keeps `pyjwt`, `cryptography`, `httpx2` and
`sentry-sdk` in step with `uv.lock` — and the failure a drift causes is a JWK this tool signs that
GoTrue or the backend refuses, which is a sign-in outage rather than an import error.

**What the image ships is what the rotation imports.** A module added to the package and left out of
the Dockerfile's COPY list fails at boot in production and nowhere earlier, so the COPY list is
compared against the package's actual imports, and the pip line against the packages those imports
come from.
"""

from __future__ import annotations

import ast
import json
import re
import tomllib
from pathlib import Path
from typing import Final

from vendors.supabase_auth import pins

ROOT = Path(__file__).resolve().parents[3]
VENDOR = ROOT / "vendors" / "supabase_auth"
DOCKERFILE = (VENDOR / "image" / "Dockerfile").read_text(encoding="utf-8")
MANIFEST = json.loads((VENDOR / "image" / "railway.json").read_text(encoding="utf-8"))

# What the rotation's third-party imports are distributed as. `jwt` is the import name and `pyjwt`
# is what installs it, which is the distinction that makes an import scan necessary rather than a
# list of package names.
DISTRIBUTIONS: Final = {
    "jwt": "pyjwt",
    "cryptography": "cryptography",
    "httpx2": "httpx2",
    "sentry_sdk": "sentry-sdk",
}

# `proof.py` belongs to CI: it imports the bake-off harness, which is not in this image, and the
# Dockerfile deliberately leaves it out.
RUNTIME_MODULES: Final = ("__init__", "apple", "keys", "store", "rotate")


def _locked_versions() -> dict[str, str]:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    return {str(package["name"]): str(package["version"]) for package in lock["package"]}


def _dockerfile_arg(name: str) -> str:
    match = re.search(rf"^ARG {name}=(.+)$", DOCKERFILE, re.M)
    assert match is not None, f"the Dockerfile must pin {name}"
    return match.group(1).strip()


def test_the_base_image_is_the_pinned_release_and_digest() -> None:
    """The artifact the bake-off measured, named the same way in both places."""
    assert f"FROM {pins.IMAGE_REFERENCE}" in DOCKERFILE
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", pins.IMAGE_DIGEST), "a digest is a sha256"
    assert (
        f"{pins.IMAGE_REPOSITORY}:{pins.UPSTREAM_RELEASE}@{pins.IMAGE_DIGEST}"
        == pins.IMAGE_REFERENCE
    )


def test_the_bakeoff_ran_the_release_this_image_builds_on() -> None:
    """The link between the evidence and the artifact: same upstream image, same release.

    The bake-off's candidate pulls `supabase/gotrue` by tag, and this image builds `FROM` the same
    repository at the same release (plus the digest, which a rebuild cannot change). If an upgrade
    moves one and not the other, the gate battery stops being evidence about what deploys — which is
    the whole reason the battery is re-run against the built image.
    """
    from tools.identity_bakeoff.candidates import supabase as bakeoff

    assert f"{pins.IMAGE_REPOSITORY}:{pins.UPSTREAM_RELEASE}" == bakeoff.IMAGE


def test_the_rotation_runtime_is_the_locked_versions() -> None:
    """Four pins, four packages, each equal to what `uv.lock` resolves for the backend."""
    locked = _locked_versions()

    for argument, package in (
        ("PYJWT_VERSION", "pyjwt"),
        ("CRYPTOGRAPHY_VERSION", "cryptography"),
        ("HTTPX2_VERSION", "httpx2"),
        ("SENTRY_SDK_VERSION", "sentry-sdk"),
    ):
        assert _dockerfile_arg(argument) == locked[package], (
            f"{argument} must be the version uv.lock pins for {package}; the rotation runs in this "
            "image and must sign what the backend verifies"
        )


def test_the_pip_line_installs_every_version_argument() -> None:
    """An ARG nothing references is a pin that silently stops being applied."""
    for argument in (
        "PYJWT_VERSION",
        "CRYPTOGRAPHY_VERSION",
        "HTTPX2_VERSION",
        "SENTRY_SDK_VERSION",
    ):
        assert f"${{{argument}}}" in DOCKERFILE


def _imported_distributions() -> set[str]:
    """Every third-party distribution the rotation's runtime modules import."""
    found: set[str] = set()
    for module in RUNTIME_MODULES:
        source = (VENDOR / "rotation" / f"{module}.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                if name in DISTRIBUTIONS:
                    found.add(DISTRIBUTIONS[name])
    return found


def test_every_distribution_the_rotation_imports_is_installed() -> None:
    """The import scan the Dockerfile's comment promises: nothing imported, nothing missing."""
    assert _imported_distributions() == set(DISTRIBUTIONS.values())


def test_every_runtime_module_is_copied_into_the_image() -> None:
    """A module the package needs and the Dockerfile forgets fails at boot, in production."""
    for module in RUNTIME_MODULES:
        assert f"vendors/supabase_auth/rotation/{module}.py" in DOCKERFILE


def test_the_image_does_not_ship_the_harness() -> None:
    """`proof.py` imports the bake-off harness, which is not in this image.

    Asserted against the COPY instructions rather than the file's text: the comment above them
    explains at length *why* it is left out, and explaining an exclusion is not shipping it.
    """
    copies = [line for line in DOCKERFILE.splitlines() if line.startswith("COPY")]

    assert copies, "the image must copy the rotation in"
    assert not any("proof.py" in line for line in copies)


def test_the_image_does_not_name_the_directory_gotrue_watches() -> None:
    """The watched directory is the rotation engine's to name, so no ENV in the image may.

    `ENV AUTH_CONFIG_DIR=/var/lib/auth/conf` sat in this Dockerfile after the entrypoint's own
    default had been corrected to `config`, and the Dockerfile's value won: GoTrue watched an empty
    directory, so no rotation could reach it and the deployment's gate waited three minutes for a
    key that could never be published. Every entrypoint test passed, because none of them runs
    under the image's environment. This reads the image's environment instead.
    """
    environment = "\n".join(
        line
        for line in DOCKERFILE.splitlines()
        if line.lstrip().startswith(("ENV", "AUTH_", "PYTHONPATH"))
    )

    assert "AUTH_CONFIG_DIR" not in environment
    assert not re.search(r"/conf\b", environment)


def test_the_service_manifest_builds_this_image() -> None:
    """One replica, no sleeping, and the healthcheck GoTrue actually answers."""
    assert MANIFEST["build"] == {
        "builder": "DOCKERFILE",
        "dockerfilePath": "vendors/supabase_auth/image/Dockerfile",
        "watchPatterns": ["vendors/supabase_auth/**"],
    }
    assert MANIFEST["deploy"]["numReplicas"] == 1, "a volume attaches to one service"
    assert MANIFEST["deploy"]["sleepApplication"] is False, (
        "a sleeping identity service is a failed sign-in"
    )
    assert MANIFEST["deploy"]["healthcheckPath"] == "/health"
