# Supabase Auth, self-hosted

Eulen's identity provider: GoTrue running as one Railway service, with the operational layer that
keeps its signing keys and Apple's client secret current without a restart.

- What it is, and what is upstream's versus ours: `__init__.py` in this directory.
- The rotation engine and why it works the way it does: `rotation/__init__.py`.
- Every variable this deployment sets: `config/auth.env.example`.
- The policy the engine reads: `config/rotation.json.example`.

This file is the runbook: provisioning, startup, rotation, recovery, upgrade.

---

## 1. Where it sits

The backend never talks to this service. Eulen's FastAPI application verifies bearer tokens itself,
locally, against the JWKS document this service publishes (`eulen/accounts/identity.py`,
`AIMWARE_CONCEPT.md` §5.2). Sign-up, sign-in, refresh, Google, Apple, Facebook, Microsoft and X all
happen between the *clients* and this service.

Four backend settings have to agree with four settings here. They are the entire integration
surface, and every one of them is a plain string:

| Backend (`config/base.py`) | This service | Must be |
|---|---|---|
| `IDENTITY_ISSUER` | `GOTRUE_JWT_ISSUER` | byte-for-byte equal, no trailing slash |
| `IDENTITY_AUDIENCE` | `GOTRUE_JWT_AUD` | equal (`authenticated`) |
| `IDENTITY_JWKS_URL` | — | `<GOTRUE_JWT_ISSUER>/.well-known/jwks.json` |
| `IDENTITY_JWKS_CACHE_SECONDS` | — | 600; the rotation's overlap is derived from it |

**Self-hosted GoTrue serves at the root; hosted Supabase serves under `/auth/v1`.** Copying a hosted
project's issuer (`https://<ref>.supabase.co/auth/v1`) into `IDENTITY_ISSUER` gives a service whose
issuer claim never matches and whose JWKS URL 404s. The issuer here is the service's own origin,
e.g. `https://auth.<domain>`, and the JWKS document is at `https://auth.<domain>/.well-known/jwks.json`.

`GOTRUE_JWT_KEYS` appears in neither column: the rotation owns that key set and writes it into the
watched directory. Setting it as an environment variable is not wrong — the watch directory
overrides the environment — but it is a second copy of something with one owner.

---

## 2. Provisioning

Once per environment.

1. **A database for this service alone.** Recommended rather than shared with the backend: the
   refresh grant costs roughly 20 transactions per call (measured; see
   `tools/identity_refresh_diag/`), and a sign-in storm should not queue against Eulen's own
   queries. Any Postgres 15 or newer works; the role bootstrap needs a connection whose user may
   create roles and schemas — the database's owner.
2. **A volume mounted at `/var/lib/auth`.** It holds the signing keys, the audit trail and the
   rotation's state. A volume attaches to one service, which is why the rotation runs inside this
   container rather than as a separate job.
3. **The service**, from `image/railway.json`: that manifest names the Dockerfile, the watch
   pattern and one replica, and deliberately disables sleeping — an identity service that sleeps is
   a sign-in that fails.
4. **The public URL.** Point a domain or use the platform's, then set `API_EXTERNAL_URL`,
   `GOTRUE_SITE_URL`, `GOTRUE_JWT_ISSUER` and every provider's `REDIRECT_URI` to match it. The
   provider consoles need the same values: `<origin>/callback` is where GoTrue receives an OAuth
   redirect, and each provider's own console has to allow it.
5. **The variables**, from `config/auth.env.example`. The deployment refuses to start on a missing
   or placeholder value, so a partially filled environment fails visibly rather than serving a
   half-configured sign-in.
6. **The Apple team key** as `AUTH_APPLE_TEAM_KEY`: the `.p8` contents, downloaded once from the
   Apple Developer portal. Apple allows one download, so keep a copy where the deployment differs —
   a rotated value is what `AUTH_APPLE_TEAM_KEY` is for.
7. **The backend's four settings** from the table above.

### What the operator must supply

None of this is in source control, and none of it can be derived:

| Variable | Where it comes from |
|---|---|
| `AUTH_DATABASE_ADMIN_URL` | the database's owner connection |
| `AUTH_DATABASE_SERVICE_URL` | the same database, user `supabase_auth_admin` |
| `AUTH_DB_ADMIN_PASSWORD` | the password inside the URL above (the bootstrap sets it) |
| `GOTRUE_JWT_SECRET` | 32+ random bytes; the credential for admin-API tokens only. The entrypoint also writes it to `keys/jwt_secret` (`0600`) so the rotation can keep an HS256 entry in the key set — without one GoTrue refuses every admin call with `signing method HS256 is invalid`, and the admin API is how a student's identity record is deleted on an erasure request |
| `GOTRUE_SMTP_*` | Resend: host `smtp.resend.com`, user `resend`, an API key as the password. A relay that wants no AUTH sets neither `USER` nor `PASS`; a username without a password is refused, because GoTrue switches AUTH on the moment it sees one |
| `GOTRUE_SECURITY_CAPTCHA_SECRET` | Cloudflare Turnstile. Required when `GOTRUE_SECURITY_CAPTCHA_ENABLED=true` — which is how the entrypoint keeps a captcha-free rollout possible |
| `AUTH_APPLE_TEAM_KEY`, `AUTH_APPLE_TEAM_ID`, `AUTH_APPLE_KEY_ID` | the Apple Developer portal |
| `GOTRUE_EXTERNAL_{GOOGLE,FACEBOOK,APPLE,AZURE,X}_{CLIENT_ID,SECRET}` | each provider's console |
| `SENTRY_DSN` | where an alarm goes. Optional to boot, but without it the Apple secret's expiry alarm is an error line in the platform's log and nothing else — the backend's watch (§4) cannot see that credential |

`GOTRUE_EXTERNAL_APPLE_SECRET` is **not** on that list. The rotation mints it from the team key and
writes it into the watched directory before GoTrue starts, which is why an Apple client secret that
expires is nobody's calendar item.

---

## 3. Startup

`image/entrypoint.sh` runs as root under `tini`, and does this in order:

1. **Refuses a configuration that cannot work.** A missing variable, a value still carrying `<>`
   from the template, a secret shorter than 16 characters, the hook disabled, a provider
   half-configured — each exits 64 with the variable named.
2. **Prepares the volume.** `config/`, `state/`, `keys/` at `0700`, owned by the user GoTrue runs as,
   and the Apple team key and the admin credential (`jwt_secret`) written `0600`. The watched
   directory is always `<volume>/config`: it is derived, not configurable, because the rotation
   engine decides its name.
3. **Composes the policy** from `config/rotation.json.example`'s intervals and this deployment's
   identifiers, into `/var/lib/auth/rotation.json`.
4. **Waits for the database**, applies `sql/0001_auth_roles.sql` and `sql/0002_email_verified_hook.sql`
   (idempotent, every boot), and applies the first rotation — *offline*, because nothing is listening
   yet: there is no served JWKS to adopt from and none of it can be verified against anything. **This
   step is fatal if it fails:** with no signing key there is nothing to serve with, so a container
   that started anyway would be healthy and useless.
5. **Starts GoTrue** as the unprivileged user with `auth --config-dir /var/lib/auth/config`, waits for
   `/health`, and then takes the **first live pass**: the same rotation, this time checking the
   document against what the running service actually publishes. It is the pass that turns "we wrote
   a key set" into "the service is serving this key set", and it alarms rather than exits — the
   service is answering, and taking it down would turn a rotation problem into an outage.
6. **Supervises.** GoTrue's exit is the container's exit, and an hourly loop applies whatever rotation
   is due and reports any alarm. The loop asks hourly rather than on a schedule of its own, because
   what is due is decided by the material's own deadlines rather than by the clock on the wall.

`/health` is GoTrue's own. A deployment whose rotation is failing is still *healthy* — by design.
A rotation that cannot complete leaves GoTrue signing with keys that still work, and taking sign-in
down to report a stale credential would trade a future problem for a present outage. The alarm is
the signal instead.

---

## 4. Rotation

Nothing here reads a calendar. The policy turns each credential's own deadline into a *due* and an
*alarm*, and the hourly loop asks whether anything is due. The margins are days wide, so the poll
interval only bounds how promptly a due rotation is noticed.

**Signing keys** move through three states, one transition per run:

```
publish  ──►  the new kid is in the JWKS, not yet signing
promote  ──►  it signs; the previous key starts its overlap
drop     ──►  the previous key leaves the JWKS, its overlap elapsed
```

The overlap is `GOTRUE_JWT_EXP + IDENTITY_JWKS_CACHE_SECONDS + 60` = 4260 s, derived and unit-tested
rather than chosen. Publishing before signing is what protects a client whose cached JWKS is older
than the change; retiring after the key stops signing is what protects the tokens it already issued.

**Apple's client secret** is re-minted 7 days before its 30-day life ends, against Apple's six-month
maximum. It is checked — signature, `alg`, `iss`, `sub`, `aud`, expiry — *before* it is written,
because Apple cannot be asked and a bad secret would stop sign-ins the moment GoTrue reloaded it.

### By hand

A shell in the running service, then:

```sh
# What is due, what is overdue, and what the provider is publishing right now.
python3 -m vendors.supabase_auth.rotation.rotate --base /var/lib/auth status

# Apply whatever is due.
python3 -m vendors.supabase_auth.rotation.rotate --base /var/lib/auth apply --applied-by "<your name>"

# Rotate now rather than when the lifetime says so. A replacement is published immediately; it
# signs at the next pass, after its propagation delay.
python3 -m vendors.supabase_auth.rotation.rotate --base /var/lib/auth apply --force

# Stop publishing one key without waiting out its overlap. Refused for the key that signs:
# publish and promote a replacement first, then retire the old kid.
python3 -m vendors.supabase_auth.rotation.rotate --base /var/lib/auth apply --retire <kid>
```

`status` exits 2 when a credential is inside its alarm margin and `apply` exits non-zero when a
rotation it attempted did not verify, so both are usable from a monitoring script as well as by
hand.

### Watched from outside

The container's own alarms (an error line, and Sentry when `SENTRY_DSN` is set) are one half. The
other is the backend's: `watch_identity_provider` (`eulen/accounts/jobs.py`) is a recurring
system-owned row in `due_work` (§24.4) that the `scheduler` seeds and `worker-scheduled` runs every
fifteen minutes, like every other piece of platform maintenance — Eulen has no cron, and this is not
an exception to that.

It does **not** run the rotation. The rotation's inputs are the volume and the Apple team key, which
exist in this container and nowhere else, and giving the backend a way to command it would be a new
credential-bearing control surface on the service that signs every token. So the scheduler's job is
to look at the one thing a student's request depends on and the backend can see: the JWKS. It raises
(and so reaches ARQ's failure record and Sentry) when the document is unreachable or unparseable, has
no key the verifier accepts, has a key with no `kid` or a duplicated one, holds more than three keys
(`MAX_PUBLISHED_KEYS` — a fourth is a key that should have been dropped), or carries any private
member (`d`, `p`, `q`, `dp`, `dq`, `qi`, `k`) in a document that is public by definition. It reports
nothing about the Apple client secret, which is not published anywhere: that expiry is this
container's alarm alone, which is why §2 asks for `SENTRY_DSN` even though nothing refuses to boot without it.

`worker-scheduled` therefore needs `IDENTITY_JWKS_URL` like `api` does; without it the job runs, finds
no provider configured, and says so.

### The audit trail

`/var/lib/auth/state/audit.jsonl`, append-only, one JSON object per applied rotation: what changed,
the executed steps, the kids and public-key fingerprints before and after, a digest of the document
written, and whether it was verified or rolled back. It carries no token and no private key — a
test asserts that, by scanning the trail for the material a rotation had just written.

### Rollback

Automatic, and the only path that matters. Every write is preceded by a copy of the previous
document, and a rotation is finished only when the *running provider* is observed serving the new
material through its own `/.well-known/jwks.json`. Verification that fails restores the
previous document, records the rollback, and exits non-zero. A document GoTrue itself refuses is
harmless: the reload fails, GoTrue keeps serving the configuration it already had, and the traffic
proves it — that is one of the container proof's assertions.

---

## 5. Recovery

**A rotation is failing, hourly.** The alarm names the credential and its deadline. Run `status` by
hand to see the full report; run `apply` by hand to see the failure rather than the loop's summary.
The service keeps serving throughout.

**A credential is past its alarm margin.** `status` exits 2. Whatever the cause, the fix is a
rotation: `apply` if it is a scheduling lapse, `apply --force` if the key itself is suspect.

**The volume is lost or replaced.** The service boots, bootstraps a new signing key, and publishes
it. Sessions survive: refresh tokens live in the database, not on the volume, so a client whose
access token was signed by the lost key has one request refused (`unknown_key`), refreshes, and
carries on — the refresh token is still valid and the backend refetches the JWKS when it sees a kid
it does not know. Expect one failed request per active client, not a sign-out.

**Apple sign-in refuses with `invalid_client`.** Either the team key was rotated in the Apple portal
without updating `AUTH_APPLE_TEAM_KEY`, or the key id and team id do not match the key. Both are
variable changes; the rotation re-mints on the next boot.

**GoTrue will not start.** The entrypoint exits 64 with the variable named, and the platform
restarts the service up to ten times. Read that line: it is one of the checks in §3.1, and every one
of them is a configuration mistake rather than a code failure.

**A key is compromised.** `apply --force` publishes a replacement; the next pass promotes it and the
old key starts its overlap; then `apply --retire <old kid>` drops it at once instead of waiting out
the overlap. Until that last command the old key is still published, so if the compromise is
believed active, expect that trade: dropping it early refuses the live tokens it signed.

---

## 6. Upgrade

Upstream Supabase Auth is consumed as the official image, pinned by tag **and** digest. Upgrading is
one reviewed change:

1. Read the upstream release notes for the version you are moving to.
2. Update the digest and tag in three places that a test keeps in agreement: `image/Dockerfile`,
   `pins.py`, and — if the bake-off's candidate still names it — `tools/identity_bakeoff`.
3. Push. `test_image_pins.py` fails if the three disagree, the image rebuilds under
   `.github/workflows/identity-deployed.yml`, and that job runs the **25-gate contract battery
   against the built image** — the same battery that chose the provider, now measuring the artifact
   this repository ships.
4. Deploy. The volume and the database are untouched: a key is a key whatever binary reads it.

Nothing in this integration patches upstream source, so an upgrade cannot conflict with our changes:
what we add is a runtime, a supervisor and a rotation, none of which lives in the auth binary.

**Rolling back** is the same change in reverse — the previous digest is in the git history of
`pins.py`, and the volume survives, so the previous image starts with the same keys.

---

## 7. Diagnosing

```sh
# What the provider publishes, and what this tool thinks it manages.
python3 -m vendors.supabase_auth.rotation.rotate --base /var/lib/auth status

# What the backend will fetch. The issuer here must equal IDENTITY_ISSUER exactly.
curl -s "$API_EXTERNAL_URL/.well-known/jwks.json" | head -c 400

# Which providers GoTrue advertises. Note that X is `external.twitter` in this document and not
# `external.x`; a missing `x` key is not a missing X provider.
curl -s "$API_EXTERNAL_URL/settings"
```

The rotation's records are the audit trail (`state/audit.jsonl`) and the document currently in force
(`config/50-managed.json`, which holds the private half of the signing key and is `0600`).
