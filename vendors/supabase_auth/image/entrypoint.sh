#!/bin/sh
# Supabase Auth's entrypoint for Eulen: become ready, then supervise.
#
# This script is **the environment boundary for this container**. Everything the rotation engine
# and GoTrue need arrives here as a variable and leaves as a command-line argument, because
# `vendors/supabase_auth/rotation/` reads nothing ambient — the same rule `config/` enforces for
# the backend, applied to the one process group that does not run through it.
#
# It does four things, in this order, and the order is the design:
#
# 1. **Refuse to start on a configuration that cannot work.** A missing variable, a value still
#    carrying the `<…>` placeholder from `config/auth.env.example`, a signing secret too short to
#    be one — each is a failure here, named, rather than a GoTrue that boots into a state nobody
#    can sign into. A deploy that copies the template and forgets to fill it in fails loudly.
# 2. **Prepare the volume.** The directories are created `0700` and owned by the user GoTrue runs
#    as, and, with Apple on, its team key is materialised from its variable at `0600`. A rotation
#    writes the file GoTrue reads, so the two must agree on a user: a directory written by root is
#    a directory the service cannot read, which is the failure the rotation engine's own proof hit
#    first.
# 3. **Become ready.** The role bootstrap and the `email_verified` hook are applied (idempotently),
#    an effective rotation policy is composed, and a rotation is applied. **This is fatal if it
#    fails**, unlike every later rotation: with no signing key there is no identity service at all,
#    so a container that started anyway would be healthy and useless.
# 4. **Supervise.** GoTrue runs in the background and its exit status is this script's; an hourly
#    loop applies whatever rotation is due. That loop is never fatal — a rotation that fails leaves
#    GoTrue signing with keys that still work, and taking sign-in down to report a stale-but-valid
#    credential would trade a future problem for a present outage. It alarms instead: an error-level
#    line here, and a Sentry message when a DSN is configured, which is where every other alert in
#    this deployment goes.
#
# The hourly poll is not a calendar. What is *due* is decided by the policy from each secret's own
# deadline (`config/rotation.json.example`), so the interval below only bounds how long after a
# deadline the alarm is raised — and the alarm margins are days wide.
#
# SSH is not involved, no secret is written to a log, and no secret is passed as an argument: the
# database's bootstrap password reaches `psql` through `PGOPTIONS` precisely so it never appears in
# a process listing that another process in this container could read.

set -eu

AUTH_BASE_DIR="${AUTH_BASE_DIR:-/var/lib/auth}"
AUTH_RUN_USER="${AUTH_RUN_USER:-supabase}"
# The directory GoTrue watches is a fact about the rotation engine, not a setting: the engine's
# `Store` writes its document into `<base>/config`, so this is derived from the base and cannot be
# overridden. It used to be a variable, and a stale `ENV AUTH_CONFIG_DIR=/var/lib/auth/conf` in the
# Dockerfile outranked the script's own default for a whole container run — GoTrue watched an empty
# directory, read no rotation, and kept serving whatever key set it had started with. A knob nothing
# legitimately turns is a knob that can only be set wrongly.
AUTH_CONFIG_DIR="${AUTH_BASE_DIR}/config"
AUTH_ROTATION_TEMPLATE="${AUTH_ROTATION_TEMPLATE:-/etc/auth/rotation.json}"
AUTH_SQL_DIR="${AUTH_SQL_DIR:-/etc/auth/sql}"
AUTH_DATABASE_WAIT_SECONDS="${AUTH_DATABASE_WAIT_SECONDS:-120}"
AUTH_HEALTH_WAIT_SECONDS="${AUTH_HEALTH_WAIT_SECONDS:-120}"
AUTH_ROTATION_POLL_SECONDS="${AUTH_ROTATION_POLL_SECONDS:-3600}"
PORT="${PORT:-9999}"
ROTATION_TIMEOUT="${AUTH_ROTATION_TIMEOUT_SECONDS:-120}"

fatal() {
    printf 'auth-entrypoint: %s\n' "$1" >&2
    exit 64
}

alarm() {
    printf 'auth-entrypoint: ALARM %s\n' "$1" >&2
}

# Indirect expansion, which POSIX sh has no `${!name}` for.
value_of() {
    eval "printf '%s' \"\${$1:-}\""
}

require() {
    _value="$(value_of "$1")"
    [ -n "$_value" ] || fatal "$1 is required"
    case "$_value" in
        *'<'* | *'>'*)
            fatal "$1 still carries a placeholder: fill it in, or remove it from the environment"
            ;;
    esac
}

# A secret is required *and* long enough to be one, because the failure this prevents is a
# deployment that runs with something a person typed for convenience.
require_secret() {
    require "$1"
    _value="$(value_of "$1")"
    [ "${#_value}" -ge "$2" ] || fatal "$1 must be at least $2 characters"
}

# Whitespace or a quote in one of these two breaks either the `psql` setting it travels in or the
# connection string it is also part of, and both failures look like a database problem.
require_unquoted() {
    require_secret "$1" "$2"
    _value="$(value_of "$1")"
    case "$_value" in
        *[[:space:]]* | *"'"* | *'"'* | *=*)
            fatal "$1 must not contain whitespace, a quote or '='"
            ;;
    esac
}

run_rotation() {
    su-exec "$AUTH_RUN_USER" python3 -m vendors.supabase_auth.rotation.rotate \
        --base "$AUTH_BASE_DIR" \
        --sentry-dsn "${SENTRY_DSN:-}" \
        "$@"
}

# ─────────────────────────────────────────────────────────────── 1. the configuration ─────
for _name in \
    AUTH_DATABASE_ADMIN_URL \
    AUTH_DATABASE_SERVICE_URL \
    API_EXTERNAL_URL \
    GOTRUE_SITE_URL \
    GOTRUE_JWT_ISSUER \
    GOTRUE_JWT_AUD \
    GOTRUE_HOOK_SEND_EMAIL_URI; do
    require "$_name"
done

for _name in \
    AUTH_DB_ADMIN_PASSWORD \
    GOTRUE_JWT_SECRET; do
    require_secret "$_name" 16
done

# Account email is the backend's (§32.115, founder decision D20): GoTrue hands every message to the
# send-email hook instead of its own mailer (`internal/api/mail.go:816-880`), and the backend renders
# it in the student's language and sends it through the product's own mail provider. The hook is
# required for the access-token hook's reason below, and a sharper one: with no SMTP host GoTrue's
# own mailer is a no-op client (`internal/mailer/templatemailer/template.go:42-45`), so a deployment
# with the hook switched off would accept every sign-up and send nobody a link.
[ "$(value_of GOTRUE_HOOK_SEND_EMAIL_ENABLED)" = "true" ] ||
    fatal "GOTRUE_HOOK_SEND_EMAIL_ENABLED must be true: the backend sends every account email"
# `v1,whsec_` and at least 32 base64 characters, GoTrue's own floor (`configuration.go:35`); GoTrue
# checks the whole format again at boot and refuses to start on a secret it cannot sign with.
require_secret GOTRUE_HOOK_SEND_EMAIL_SECRETS 41
case "$GOTRUE_HOOK_SEND_EMAIL_SECRETS" in
    v1,whsec_*) : ;;
    *) fatal "GOTRUE_HOOK_SEND_EMAIL_SECRETS must be v1,whsec_<base64>, as the backend holds it" ;;
esac

# Every SMTP setting but one configures a transport the hook replaces, and the credentials among them
# would be the mail provider's key held by a service that never sends mail. They are refused rather
# than ignored, so a deployment carried over from before the hook sheds them instead of keeping a
# dead key. `GOTRUE_SMTP_MAX_FREQUENCY` is the exception and stays: despite its name it is the
# per-address interval GoTrue checks before *every* account email, whatever carries it
# (`mail.go:323-327, 402, 441-445, 487, 528`).
for _name in $(env | sed -n 's/^\(GOTRUE_SMTP_[A-Z0-9_]*\)=.*/\1/p'); do
    case "$_name" in
        GOTRUE_SMTP_MAX_FREQUENCY) : ;;
        *) fatal "$_name is set: account email goes through the backend's hook, so remove it" ;;
    esac
done

# Turnstile's secret is required exactly when the check it belongs to is switched on. Requiring it
# unconditionally would mean a deployment could not run with the captcha off, which is a legitimate
# way to roll one out.
if [ "$(value_of GOTRUE_SECURITY_CAPTCHA_ENABLED)" = "true" ]; then
    require_secret GOTRUE_SECURITY_CAPTCHA_SECRET 16
fi

# A password change from a session more than a day old needs the code GoTrue emails
# (`config/auth.env.example` has the rule GoTrue applies). Off, which is GoTrue's default, a
# device left signed in changes the password with nothing else, and the deployment looks healthy.
[ "$(value_of GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION)" = "true" ] ||
    fatal "GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION must be true: a stale session changes no password without the emailed code"

# `POST /verify` accepts a one-time code with only the address beside it, so these three settings
# are one defence (`config/auth.env.example` has the derivation). Unset, GoTrue limits nothing per
# client; on a header the client can write, a forged value per request resets the limit; and
# GoTrue's own defaults leave one client a 1.7 % chance of guessing a code in its life. Each is a
# deployment that looks healthy, which is why they are refused here rather than documented.
[ "$(value_of GOTRUE_RATE_LIMIT_HEADER)" = "X-Real-IP" ] ||
    fatal "GOTRUE_RATE_LIMIT_HEADER must be X-Real-IP, the client address Railway's edge writes"
for _name in \
    GOTRUE_RATE_LIMIT_VERIFY \
    GOTRUE_MAILER_OTP_LENGTH \
    GOTRUE_MAILER_OTP_EXP; do
    require "$_name"
    case "$(value_of "$_name")" in
        # A leading zero is octal to shell arithmetic (`060` is 48, `09` an error).
        '' | *[!0-9]* | 0?* | ???????*) fatal "$_name must be a whole number below 1000000" ;;
    esac
done
# GoTrue replaces a length outside 6-10 with 6 without saying so (`configuration.go:1206`).
[ "$GOTRUE_MAILER_OTP_LENGTH" -ge 6 ] && [ "$GOTRUE_MAILER_OTP_LENGTH" -le 10 ] ||
    fatal "GOTRUE_MAILER_OTP_LENGTH must be 6 to 10: GoTrue turns any other length into 6"
[ "$GOTRUE_MAILER_OTP_EXP" -ge 1 ] || fatal "GOTRUE_MAILER_OTP_EXP must be at least one second"
# (30 + VERIFY/300 x EXP) / 10^LENGTH <= 1/1000, in integers: 1000 x (9000 + VERIFY x EXP) <=
# 300 x 10^LENGTH. Every operand is below 10^6 by the check above, so neither side passes 10^16
# and the shell's 64-bit arithmetic holds both.
_codes=1
_digit=0
while [ "$_digit" -lt "$GOTRUE_MAILER_OTP_LENGTH" ]; do
    _codes=$((_codes * 10))
    _digit=$((_digit + 1))
done
[ $((1000 * (9000 + GOTRUE_RATE_LIMIT_VERIFY * GOTRUE_MAILER_OTP_EXP))) -le $((300 * _codes)) ] ||
    fatal "a client could guess a one-time code with over 1/1000 chance: lengthen GOTRUE_MAILER_OTP_LENGTH or lower GOTRUE_MAILER_OTP_EXP or GOTRUE_RATE_LIMIT_VERIFY"

# The database password is also part of a connection string; the others only travel in a setting.
# `AUTH_DATABASE_SERVICE_URL`'s password is `AUTH_DB_ADMIN_PASSWORD` by construction — the
# bootstrap sets the role's password from one and the service connects with the other, and the two
# disagreeing is a service that cannot reach its own database.
require_unquoted AUTH_DB_ADMIN_PASSWORD 16

# Every provider says whether it is on, in so many words: unset would be off without anybody having
# decided it. One that is off needs nothing else. One that is on needs everything it signs in with,
# because half-configured is a button that fails on a deployment that looks healthy. Apple's
# credential is the team key trio: `GOTRUE_EXTERNAL_APPLE_SECRET` is minted from it by the rotation.
for _provider in GOOGLE FACEBOOK APPLE AZURE X; do
    case "$(value_of "GOTRUE_EXTERNAL_${_provider}_ENABLED")" in
        true) : ;;
        false) continue ;;
        *) fatal "GOTRUE_EXTERNAL_${_provider}_ENABLED must be exactly true or false" ;;
    esac
    require "GOTRUE_EXTERNAL_${_provider}_CLIENT_ID"
    require "GOTRUE_EXTERNAL_${_provider}_REDIRECT_URI"
    if [ "$_provider" = "APPLE" ]; then
        require AUTH_APPLE_TEAM_ID
        require AUTH_APPLE_KEY_ID
        require_secret AUTH_APPLE_TEAM_KEY 16
    else
        require "GOTRUE_EXTERNAL_${_provider}_SECRET"
    fi
done

# The two settings that make the token fit Eulen's contract at all. Without the hook there is no
# `email_verified` and §6.2 refuses every student a credit; without the asymmetric key set there is
# no JWKS and every token is refused at the signature check (§5.2).
[ "$(value_of GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_ENABLED)" = "true" ] ||
    fatal "GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_ENABLED must be true: the hook is what adds email_verified"
[ -n "$(value_of GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_URI)" ] ||
    fatal "GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_URI is required"

# ─────────────────────────────────────────────────────────────────── 2. the volume ─────
mkdir -p "$AUTH_BASE_DIR" "$AUTH_CONFIG_DIR" "$AUTH_BASE_DIR/state" "$AUTH_BASE_DIR/keys"
chown -R "$AUTH_RUN_USER" "$AUTH_BASE_DIR"
chmod 0700 "$AUTH_BASE_DIR" "$AUTH_CONFIG_DIR" "$AUTH_BASE_DIR/state" "$AUTH_BASE_DIR/keys"

# With Apple off the volume keeps no team key, one from when it was on included, and the policy
# composed below names no Apple identity, which is what tells the engine to manage the keys alone.
APPLE_TEAM_KEY_FILE="${AUTH_BASE_DIR}/keys/apple_team_key.pem"
if [ "$GOTRUE_EXTERNAL_APPLE_ENABLED" = "true" ]; then
    printf '%s\n' "$AUTH_APPLE_TEAM_KEY" > "$APPLE_TEAM_KEY_FILE"
    chmod 0600 "$APPLE_TEAM_KEY_FILE"
    chown "$AUTH_RUN_USER" "$APPLE_TEAM_KEY_FILE"
    case "$(head -n 1 "$APPLE_TEAM_KEY_FILE")" in
        *"PRIVATE KEY"*) : ;;
        *) fatal "AUTH_APPLE_TEAM_KEY does not look like a PEM private key" ;;
    esac
    # A body damaged on its way into the variable, its newlines lost included, has the same first
    # line, and the rotation that found out would say there is no signing key.
    run_rotation check-apple-key "$APPLE_TEAM_KEY_FILE" >&2 ||
        fatal "AUTH_APPLE_TEAM_KEY is not a readable P-256 private key: paste the whole .p8, newlines included"
    set -- \
        --apple-team-id "$AUTH_APPLE_TEAM_ID" \
        --apple-key-id "$AUTH_APPLE_KEY_ID" \
        --apple-client-id "$GOTRUE_EXTERNAL_APPLE_CLIENT_ID" \
        --apple-team-key-file "$APPLE_TEAM_KEY_FILE"
else
    rm -f "$APPLE_TEAM_KEY_FILE"
    set --
fi

# `GOTRUE_JWT_SECRET` reaches GoTrue through its environment, as it always has; the rotation engine
# needs the same bytes so that the key set it writes still admits HS256, which is the only thing that
# lets a token signed with that secret — the admin API's credential — through GoTrue's validation of
# a set that is otherwise asymmetric. No newline: the bytes must be exactly the secret.
LEGACY_HMAC_FILE="${AUTH_BASE_DIR}/keys/jwt_secret"
printf '%s' "$GOTRUE_JWT_SECRET" > "$LEGACY_HMAC_FILE"
chmod 0600 "$LEGACY_HMAC_FILE"
chown "$AUTH_RUN_USER" "$LEGACY_HMAC_FILE"

# ───────────────────────────────────────────────────────────────────── 3. readiness ─────
# The policy the engine reads is composed here from the intervals this package ships and the
# identifiers this deployment has, so no deployment carries its own copy of a 90-day lifetime.
run_rotation policy \
    --template "$AUTH_ROTATION_TEMPLATE" \
    --out "${AUTH_BASE_DIR}/rotation.json" \
    --legacy-hmac-file "$LEGACY_HMAC_FILE" \
    --jwks-url "http://127.0.0.1:${PORT}/.well-known/jwks.json" \
    "$@" >&2

# Postgres accepts connections some time after the container exists, and a migration run against a
# server that is starting is a boot failure that looks like a schema problem.
#
# The connection string is `psql`'s argument, and that is worth being explicit about: an argument is
# in `/proc/<pid>/cmdline`, which every process in this container can read, and these credentials are
# the database *owner's*, which may create roles. What makes it acceptable is the ordering, not the
# channel. The only unprivileged process that has run before this point is the policy composition,
# which has exited and never touches the database; both the URL and the password are cleared from the
# environment before `auth` starts as the run user; so while the credential exists in an argument
# list, there is no process in this container that is not root.
#
# `PGDATABASE` is not an alternative, which is what the first deployment attempt tried for 120
# seconds: libpq reads it as a database *name*, so a URL there is a request for a database literally
# called `postgres://...`.
command -v psql >/dev/null 2>&1 ||
    fatal "psql is missing from this image; the build should have installed the PostgreSQL client"
_waited=0
_last_error=""
until _last_error="$(psql "$AUTH_DATABASE_ADMIN_URL" --no-psqlrc --quiet --command 'select 1' 2>&1)"; do
    [ "$_waited" -lt "$AUTH_DATABASE_WAIT_SECONDS" ] ||
        fatal "the database did not accept a connection within ${AUTH_DATABASE_WAIT_SECONDS}s: ${_last_error}"
    sleep 2
    _waited=$((_waited + 2))
done

# Applied on every boot rather than once at provisioning: it is idempotent, and a bootstrap that
# only ever ran once cannot heal a database somebody changed.
for _file in "${AUTH_SQL_DIR}"/*.sql; do
    PGOPTIONS="-c eulen.auth_admin_password=${AUTH_DB_ADMIN_PASSWORD}" \
        psql "$AUTH_DATABASE_ADMIN_URL" --no-psqlrc --set ON_ERROR_STOP=1 --quiet --file "$_file" >&2 ||
        fatal "applying ${_file} failed"
done

# The first rotation is part of becoming ready: it creates the signing key if there is none, and a
# service with no key can answer /health while refusing every token. It is the one offline pass —
# nothing is listening yet, so there is no served document to adopt from or verify against — and the
# live pass below is what confirms the document it wrote.
run_rotation apply --applied-by bootstrap --offline --timeout "$ROTATION_TIMEOUT" >&2 ||
    fatal "the bootstrap rotation failed: there is no signing key to serve with"

# ─────────────────────────────────────────────────────────────────── 4. supervision ─────
# GoTrue connects as the service's own role, never as the owner this script bootstrapped with, and
# the owner's credentials leave the environment before any process that serves a request inherits it.
export DATABASE_URL="$AUTH_DATABASE_SERVICE_URL"
export GOTRUE_DB_DATABASE_URL="$AUTH_DATABASE_SERVICE_URL"
unset AUTH_DATABASE_ADMIN_URL AUTH_DB_ADMIN_PASSWORD

# The two settings the rotation owns are removed from the environment, so the document in the
# watched directory is their only source. GoTrue's loader does let that document override the
# environment (`internal/conf/confload/loader.go`, `merge(..., true)`), so this is not what makes the
# rotation take effect. It is what makes a wrong directory *loud*: with an inherited key set still in
# the environment, a service watching the wrong directory keeps signing with the inherited keys and
# looks healthy while no rotation can ever reach it, whereas with the variable gone it has no
# asymmetric key at all and Eulen refuses every token at once. It is also the rule this script
# holds for the Apple team key, which goes with them — a private key belongs on disk at 0600, not in
# a process environment that every child inherits and that a platform's dashboard displays.
unset GOTRUE_JWT_KEYS GOTRUE_EXTERNAL_APPLE_SECRET AUTH_APPLE_TEAM_KEY

# The service binds the port the platform routes to. `PORT` is what the platform injects and
# `GOTRUE_API_PORT` is what GoTrue reads, and deriving the second from the first is what stops a
# deployment that binds 9999 from being unreachable behind a proxy that forwards 8080.
export GOTRUE_API_PORT="$PORT"

su-exec "$AUTH_RUN_USER" auth --config-dir "$AUTH_CONFIG_DIR" &
AUTH_PID=$!

stop() {
    kill -TERM "$AUTH_PID" 2>/dev/null || true
    wait "$AUTH_PID" 2>/dev/null || true
    exit 0
}
trap stop TERM INT

printf 'auth-entrypoint: serving on port %s, rotating every %ss\n' "$PORT" \
    "$AUTH_ROTATION_POLL_SECONDS" >&2

# The first live pass. The document was written before the server that reads it existed, so this is
# what turns "we wrote a key set" into "the service is serving this key set". A failure here alarms
# rather than exits: the service is up and answering, and taking it down would turn a rotation
# problem into an outage.
_serving=""
_waited=0
while [ "$_waited" -lt "$AUTH_HEALTH_WAIT_SECONDS" ]; do
    if wget -q -O /dev/null "http://127.0.0.1:${PORT}/health" 2>/dev/null; then
        _serving=yes
        break
    fi
    sleep 2
    _waited=$((_waited + 2))
done
if [ -z "$_serving" ]; then
    alarm "the service did not answer /health within ${AUTH_HEALTH_WAIT_SECONDS}s"
else
    run_rotation apply --applied-by first-live-pass --timeout "$ROTATION_TIMEOUT" >&2 ||
        alarm "the first live pass could not confirm what the service is serving"
fi

while kill -0 "$AUTH_PID" 2>/dev/null; do
    # A sleep that a signal can interrupt: shutdown must not wait out the interval. Started in the
    # background and waited on so the trap fires immediately.
    sleep "$AUTH_ROTATION_POLL_SECONDS" &
    _sleeper=$!
    wait "$_sleeper" 2>/dev/null || true

    kill -0 "$AUTH_PID" 2>/dev/null || break

    run_rotation apply --applied-by daily-loop --timeout "$ROTATION_TIMEOUT" >&2 ||
        alarm "a rotation did not complete, or the service is not serving its keys; see the report above"
    run_rotation status >&2 ||
        alarm "the rotation reports an alarm: a credential is inside its margin"
done

# GoTrue exiting is this container exiting, with its status, so the platform restarts it.
wait "$AUTH_PID"
