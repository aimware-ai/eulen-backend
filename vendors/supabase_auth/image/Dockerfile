# syntax=docker/dockerfile:1
# Eulen's self-hosted identity provider: upstream Supabase Auth, plus the operational layer that
# keeps its credentials current.
#
# **What is upstream and what is ours.** The binary, its migrations and its user come from the
# official image, pinned by tag *and* digest in `vendors/supabase_auth/pins.py`. This image does not
# build or patch upstream source: the artifact the identity bake-off measured is the artifact this
# deploys, which is why the bake-off's 25/25 contract gates carry over rather than being re-earned.
# What is added is the rotation engine (`rotation/`), the environment template's bootstrap, and an
# entrypoint that supervises both.
#
# **Why a derived image rather than a stock one.** A rotation writes a file into a directory GoTrue
# watches, and Railway attaches a volume to exactly one service, so the rotation has to run in the
# same container as the server. A stock `supabase/gotrue` cannot do that — it has no Python and no
# entrypoint — so the alternative would be restarting GoTrue to pick up a new key, which the gate
# battery measured at 0.5-1.7 seconds of refusal per rotation (`eval/identity_bakeoff/`, the
# `keys.rotation` check's `downtime_seconds`) and is the outage this mechanism exists to avoid.
#
# **Upgrading upstream is one reviewed change**: the tag and digest here, `pins.py`, and a re-run of
# the bake-off's gate battery against the rebuilt image (`identity-deployed.yml`). The tests beside
# the package fail the change the moment the three disagree, and if a module the rotation imports is
# neither in the COPY list below nor installed by pip.
FROM supabase/gotrue:v2.197.0@sha256:1736a63078f5922b198c4cbe50f80ab9a2d3b54fe8b7b6cfb2e9dc5dbbc12c6b

# The upstream image drops to its own unprivileged user; this one has to prepare the volume before
# dropping back, which is what the entrypoint does with `su-exec`.
USER root

ARG POSTGRES_CLIENT_PACKAGE=postgresql17-client

# `psql` applies the role bootstrap and the `email_verified` hook; `python3` runs the rotation;
# `su-exec` lets the entrypoint start GoTrue as the user above rather than as root; `tini` is PID 1
# so a redeploy's SIGTERM reaches the supervisor and orphaned children are reaped.
#
# Alpine names the PostgreSQL client package after its major version, and the base image's Alpine
# series is not part of this pin — the pin is the upstream image, not its base. `postgresql17-client`
# is the name the base this pin resolves to carries (Alpine 3.24, verified by the build that
# published the deployment's own image), and it is an ARG because an upstream bump that moves the
# base series is the one change that can rename it.
RUN set -eux; \
    apk add --no-cache python3 py3-pip su-exec tini; \
    apk add --no-cache "${POSTGRES_CLIENT_PACKAGE}"

# The rotation engine's runtime. These are separate processes from the application and cannot share
# its virtualenv, so the only thing keeping the two in step is pinning the same numbers:
# `test_image_pins.py` holds each of these to `uv.lock`. `--break-system-packages` because Alpine
# marks its interpreter as externally managed; nothing else in this image uses it.
ARG PYJWT_VERSION=2.15.1
ARG CRYPTOGRAPHY_VERSION=51.0.1
ARG HTTPX2_VERSION=2.18.1
ARG SENTRY_SDK_VERSION=2.68.0
RUN python3 -m pip install --no-cache-dir --break-system-packages \
        "pyjwt[crypto]==${PYJWT_VERSION}" \
        "cryptography==${CRYPTOGRAPHY_VERSION}" \
        "httpx2==${HTTPX2_VERSION}" \
        "sentry-sdk==${SENTRY_SDK_VERSION}"

# Named file by file rather than `COPY vendors/supabase_auth/rotation …`: the package also carries
# `proof.py`, which imports the bake-off harness and belongs to CI rather than to the runtime. The
# import scan in `test_image_pins.py` is what keeps this list complete.
COPY vendors/__init__.py /app/vendors/__init__.py
COPY vendors/supabase_auth/__init__.py /app/vendors/supabase_auth/__init__.py
COPY vendors/supabase_auth/rotation/__init__.py \
    vendors/supabase_auth/rotation/apple.py \
    vendors/supabase_auth/rotation/keys.py \
    vendors/supabase_auth/rotation/store.py \
    vendors/supabase_auth/rotation/rotate.py \
    /app/vendors/supabase_auth/rotation/

# The DDL, reviewed as SQL, and the policy *template*: the entrypoint composes the effective policy
# from these intervals and the deployment's identifiers, so no deployment carries its own copy of
# the numbers the engine's design depends on.
COPY vendors/supabase_auth/sql /etc/auth/sql
COPY vendors/supabase_auth/config/rotation.json.example /etc/auth/rotation.json
COPY --chmod=0755 vendors/supabase_auth/image/entrypoint.sh /usr/local/bin/auth-entrypoint

# AUTH_BASE_DIR is the volume: `config/` is what GoTrue watches, `state/` is the rotation's records,
# `keys/` is private material. AUTH_RUN_USER must be the user upstream drops to, because the
# rotation writes the files GoTrue reads. The volume is attached to the service rather than declared
# here: Railway refuses to build a Dockerfile with a `VOLUME` instruction.
#
# The watched directory is deliberately *not* set here. It is derived from AUTH_BASE_DIR by the
# entrypoint because the rotation engine decides its name, and an `ENV AUTH_CONFIG_DIR` in this file
# once pointed GoTrue at `conf/` while the engine wrote `config/` — a mechanism switched off by one
# character, in a place no test of the entrypoint could see.
ENV PYTHONPATH=/app \
    AUTH_BASE_DIR=/var/lib/auth \
    AUTH_RUN_USER=supabase \
    AUTH_ROTATION_TEMPLATE=/etc/auth/rotation.json \
    AUTH_SQL_DIR=/etc/auth/sql

EXPOSE 9999

# The inherited CMD is deliberately unused: the entrypoint runs `auth --config-dir` itself, because
# a GoTrue started without a watch directory cannot be rotated without a restart, and that is the
# only thing this image exists to prevent.
ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/auth-entrypoint"]
