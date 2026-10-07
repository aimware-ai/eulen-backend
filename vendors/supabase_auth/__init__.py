"""Supabase Auth (GoTrue), self-hosted: Eulen's identity provider (§5.2, §32.4).

**What this is.** The service that issues the bearer token every Eulen request carries. The
backend does not authenticate anyone: `eulen/accounts/identity.py` verifies a token's
signature, issuer, audience and expiry against a JWKS endpoint, and this package is the
endpoint. The bake-off (`tools/identity_bakeoff/`, `eval/identity_bakeoff/`) scored three
candidates against Eulen's contract and this one met all of it; the decision and its evidence
are `EVAL_...`'s to state, and `OPERATIONS.md` §7 carries the operator's view.

**This backend never talks to this service's database, and never calls an admin route.** It
reads `auth.users` nowhere; the only rows Eulen keeps about a student's identity are `provider`
and `subject` in its own `user_identities` (§32.4). So the service's database can move, and its
schema can change, without touching the product — which is why the recommendation in
`README.md` is a database of its own rather than a schema beside the app's.

**Provenance, and what we do not own.** Upstream is `supabase/auth` (MIT), published as the
container image `supabase/gotrue`. We do **not** fork it, vendor its source, or patch it: the
image is pinned by release tag *and* digest in `pins.py`, and the artifact this package deploys
is the same one the bake-off's gates were proven against — asserted, not asserted-to-be, by
`tests/vendors/supabase_auth/test_image_pins.py`. What is ours is everything around it: the
configuration, the two SQL objects that make its tokens fit Eulen's contract, the rotation of
its credentials, the file permissions, the alarms, and this documentation. An upstream release
is therefore a reviewed version bump rather than a merge.

**Why we run it at all, given §32.4's interface.** A self-hosted identity provider is a service
to operate: a database, a deployment, credentials that rotate, a version to track. §32.4 accepts
that cost because the alternative — a hosted provider — is a vendor on the sign-in path whose
token shape Eulen does not control, and the contract this service had to be taught two things
to satisfy. What it buys is that the four facts the backend needs arrive as a standard OIDC
token from an endpoint we control, so the migration §32.67 promises is three configuration
values and one interface implementation.

**The two things it has to be taught.** Both are in `sql/`, applied idempotently at boot:

1. **A top-level `email_verified` claim.** A stock token has none, and §6.2's gate is a hard
   entitlement block on it: `identity.py` reads absence as *unverified*, so without the claim
   every student would be unable to spend a credit. The Custom Access Token hook derives it from
   `auth.users.email_confirmed_at`, which is the service's own record of a confirmed address.
2. **Asymmetric signing keys.** The stock configuration signs HS256 and publishes no JWKS, and
   `identity.py` accepts `RS256` or `ES256` from a JWKS and nothing else (§5.2's algorithm
   enumeration is what refuses the classic confusion attack). The key set is therefore supplied
   and rotated by `rotation/`.

**Credentials rotate without a restart, and that is upstream's own mechanism.**
`auth --config-dir <dir>` starts GoTrue's file watcher (`internal/reloader`, `cmd/root_cmd.go`):
a change to a `.json` or `.env` file in that directory rebuilds the whole configuration and swaps
the HTTP handler in place (`reloader.AtomicHandler`), so an in-flight request finishes on the
handler it started with and no student sees a blip. Files in that directory **override the
process environment** (`internal/conf/confload/loader.go`, `merge(..., true)`), which is what
lets a file change a variable the container was started with. `rotation/` writes that file;
`image/entrypoint.sh` is what starts GoTrue with `--config-dir` in the first place.

**One container, one volume, one user.** The rotation and the service read and write the same
directory, so they run in the same container: Railway volumes attach to one service, and a
separate rotation service could not see this filesystem. The entrypoint therefore supervises
both — the SQL bootstrap, the rotation, and GoTrue. The directory holds a private signing key,
so it is `0700` and the user that owns it is the user GoTrue runs as; a rotation that wrote as a
different user would produce a directory the service could not read, which is the failure the
rotation engine's own container proof hit first and `rotation/store.py` now prevents at
construction.

**Layout.**

- `pins.py` — the upstream release and digest, written down once. The Dockerfile and the tests
  both read it.
- `image/Dockerfile` — the pinned upstream image plus the runtime this integration needs
  (`python3`, `psql`, `su-exec`, `tini`) and the rotation engine.
- `image/entrypoint.sh` — validate, prepare the volume, apply the SQL, compose the policy, rotate,
  then run `auth --config-dir` under a supervisor that polls the rotation hourly.
- `image/railway.json` — the Railway service: this Dockerfile, this watch pattern, one replica
  (a volume attaches to one service), and a healthcheck on GoTrue's own `/health`.
- `config/auth.env.example` — every variable the deployment sets, with production values and no
  secrets. `tests/vendors/supabase_auth/test_configuration_template.py` holds it to the
  configuration the bake-off proved.
- `config/rotation.json.example` — the rotation policy: the intervals, the overlap and the alarm
  margins, which ship with the package rather than per deployment.
- `sql/0001_auth_roles.sql` — the role the service connects as, and the roles its tokens name.
- `sql/0002_email_verified_hook.sql` — the hook that puts `email_verified` in the access token.
- `rotation/` — the rotation engine, this package's own code rather than upstream's, plus the
  container proof that exercises it.
- `README.md` — provisioning, startup, recovery, upgrade and rotation procedures.

**Not here, deliberately:** any secret. The Apple team key arrives as an environment variable and
is materialised into the volume as `0600` by the entrypoint; the signing keys are generated by
`rotation/` and never leave the volume; the database password is an environment variable. Nothing
in this package is written to source control except its shape.
"""

from __future__ import annotations

from vendors.supabase_auth.pins import (
    IMAGE_DIGEST,
    IMAGE_REFERENCE,
    IMAGE_REPOSITORY,
    UPSTREAM_LICENCE,
    UPSTREAM_RELEASE,
    UPSTREAM_REPOSITORY,
)

__all__ = [
    "IMAGE_DIGEST",
    "IMAGE_REFERENCE",
    "IMAGE_REPOSITORY",
    "UPSTREAM_LICENCE",
    "UPSTREAM_RELEASE",
    "UPSTREAM_REPOSITORY",
]
