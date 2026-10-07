"""The upstream version, written down once — and the reason it is a version rather than a branch.

**Pinned twice, on purpose.** A release tag is how upstream names an artifact; a digest is what
the artifact *is*. `supabase/gotrue:v2.197.0@sha256:1736…` therefore survives a tag being
re-pointed (which a release tag should not be, and which a digest makes impossible to care
about) and survives a rebuild of the same tag. The pair is what `image/Dockerfile`'s `FROM`
carries, and `tests/vendors/supabase_auth/test_image_pins.py` refuses a build whose Dockerfile
disagrees with this module or whose version disagrees with the release the bake-off scored.

**The release the gates were proven on is the release that deploys.** The bake-off
(`tools/identity_bakeoff/candidates/supabase.py`) ran `supabase/gotrue:v2.197.0` against Eulen's
contract; `tools/identity_bakeoff/candidates/supabase_deployed.py` runs *this package's image*
through the same battery. Keeping both on `UPSTREAM_RELEASE` is what makes the second run a check
on the integration rather than a check on a different server — so an upstream bump is one reviewed
change to this file, and the battery it must pass is already written.

**How to upgrade.** Bump `UPSTREAM_RELEASE` and `IMAGE_DIGEST` together, in one commit, and let
the gate battery say whether the new release still satisfies the contract. The digest is not
something to derive by hand: resolve it from the registry for the tag being adopted and record
the date, because a digest with no provenance is a number nobody can check.

**What is not pinned here.** The Python runtime the rotation engine needs, and the Alpine
packages the image adds, are pinned in the Dockerfile — where they can be, because a Dockerfile
is executed and this module is imported. What `test_image_pins.py` adds is the agreement check
that a Dockerfile cannot make about itself: each pinned Python version must satisfy the same
constraint `pyproject.toml` already declares for the product, so the identity server can never
run a version of `pyjwt` or `cryptography` the product itself would refuse.
"""

from __future__ import annotations

from typing import Final

UPSTREAM_REPOSITORY: Final = "https://github.com/supabase/auth"
"""The project's source. `supabase/gotrue` is the same project under its former name, which the
container image still carries — so the repository in prose and the image in a `FROM` differ, and
both are correct."""

UPSTREAM_LICENCE: Final = "MIT"
"""The licence we redistribute under by shipping the image. §28's register carries it; nothing in
this package modifies upstream code, which is the assumption the MIT terms are being relied on
for."""

UPSTREAM_RELEASE: Final = "v2.197.0"
"""The release tag. The image's own tag, not a git tag with a different spelling — they agree
here, and the test that reads the bake-off's candidate keeps them agreeing."""

IMAGE_REPOSITORY: Final = "supabase/gotrue"
"""The image repository. Docker Hub, official publisher, no mirror and no private copy: a build
that could not pull the pinned reference should fail rather than silently use something else."""

IMAGE_DIGEST: Final = "sha256:1736a63078f5922b198c4cbe50f80ab9a2d3b54fe8b7b6cfb2e9dc5dbbc12c6b"
"""The digest `supabase/gotrue:v2.197.0` resolved to, read from the registry's own
`Docker-Content-Digest` header on 2026-10-08. It is an OCI image *index*, so both platforms
Railway may schedule onto (`linux/amd64`, `linux/arm64`) resolve from this one reference.

A digest has no meaning without the moment it was read: upstream could, in principle, move the
tag, and this is the artifact the gates were run against. If a future check ever finds the
registry serving a different digest for this tag, the difference is the finding, not the pin."""

IMAGE_REFERENCE: Final = f"{IMAGE_REPOSITORY}:{UPSTREAM_RELEASE}@{IMAGE_DIGEST}"
"""What `image/Dockerfile`'s `FROM` must say, verbatim — tag and digest together, so a reader of
the Dockerfile sees both the human-readable version and the immutable artifact."""

__all__ = [
    "IMAGE_DIGEST",
    "IMAGE_REFERENCE",
    "IMAGE_REPOSITORY",
    "UPSTREAM_LICENCE",
    "UPSTREAM_RELEASE",
    "UPSTREAM_REPOSITORY",
]
