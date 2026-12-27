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

The backend calls this service for one thing, its JWKS document: Eulen's FastAPI application
verifies bearer tokens itself, locally, against the keys this service publishes
(`eulen/accounts/identity.py`, `AIMWARE_CONCEPT.md` §5.2). Sign-up, sign-in, refresh, Google, Apple,
Facebook, Microsoft and X all happen between the *clients* and this service.

This service calls the backend for one thing too: **every account email** (founder decision D20,
architecture §32.115). It sends no mail itself. When a student signs up, asks for a password reset
or anything else that needs a message, GoTrue hands the message to the backend's send-email hook,
`POST /webhooks/account-email`, signed with a shared Standard Webhooks secret; the backend writes it
in the student's language, in Eulen's design, with a link to the client's `/verify`, and sends it
through the product's own mail provider (§8 below).

Seven backend settings have to agree with settings here. They are the entire integration surface:

| Backend (`config/base.py`) | This service | Must be |
|---|---|---|
| `IDENTITY_ISSUER` | `GOTRUE_JWT_ISSUER` | byte-for-byte equal, no trailing slash |
| `IDENTITY_AUDIENCE` | `GOTRUE_JWT_AUD` | equal (`authenticated`) |
| `IDENTITY_JWKS_URL` | — | `<GOTRUE_JWT_ISSUER>/.well-known/jwks.json` |
| `IDENTITY_JWKS_CACHE_SECONDS` | — | 600; the rotation's overlap is derived from it |
| `ACCOUNT_EMAIL_HOOK_SECRETS` | `GOTRUE_HOOK_SEND_EMAIL_SECRETS` | byte-for-byte equal, `v1,whsec_<base64>` |
| `CLIENT_ORIGIN` | `GOTRUE_SITE_URL` | equal: the client's origin, where every mail link lands (`/verify`) |
| the `api` service's public origin | `GOTRUE_HOOK_SEND_EMAIL_URI` | `https://<api origin>/webhooks/account-email` |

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
   create roles and schemas — the database's owner. Its owner need not be called `postgres`: one
   of GoTrue's migrations grants to a role of that name, and the bootstrap creates it, `nologin`,
   where it is missing.
2. **A volume mounted at `/var/lib/auth`.** It holds the signing keys, the audit trail and the
   rotation's state. A volume attaches to one service, which is why the rotation runs inside this
   container rather than as a separate job.
3. **The service**, from `image/railway.json`: that manifest names the Dockerfile, the watch
   pattern and one replica, and deliberately disables sleeping — an identity service that sleeps is
   a sign-in that fails.
4. **The public URL.** Point a domain or use the platform's, then set `API_EXTERNAL_URL`,
   `GOTRUE_SITE_URL`, `GOTRUE_JWT_ISSUER` and the `REDIRECT_URI` of every provider that is on to match it. The
   provider consoles need the same values: `<origin>/callback` is where GoTrue receives an OAuth
   redirect, and each provider's own console has to allow it.
5. **The variables**, from `config/auth.env.example`. The deployment refuses to start on a missing
   or placeholder value, so a partially filled environment fails visibly rather than serving a
   half-configured sign-in. Each of the five providers must state `GOTRUE_EXTERNAL_<P>_ENABLED` as
   exactly `true` or `false`; the template has on the two the clients offer, Google and Facebook, and
   one that is off needs nothing else.
6. **Only with Apple on, the Apple team key** as `AUTH_APPLE_TEAM_KEY`: the `.p8` contents, downloaded once from the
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
| `GOTRUE_HOOK_SEND_EMAIL_SECRETS` | generated once (`OPERATIONS.md` §6 has the command), and set to the same value as the backend's `ACCOUNT_EMAIL_HOOK_SECRETS`. No mail credential lives here any more: the mail provider's key is the backend's `EMAIL_API_KEY`, and the entrypoint refuses any `GOTRUE_SMTP_*` but the frequency |
| `GOTRUE_HOOK_SEND_EMAIL_URI` | the backend `api` service's public `https` origin plus `/webhooks/account-email` |
| `GOTRUE_SECURITY_CAPTCHA_SECRET` | Cloudflare Turnstile. Required when `GOTRUE_SECURITY_CAPTCHA_ENABLED=true` — which is how the entrypoint keeps a captcha-free rollout possible |
| `GOTRUE_EXTERNAL_{GOOGLE,FACEBOOK,APPLE,AZURE,X}_{CLIENT_ID,SECRET}` | each provider's console, for the ones that are on |
| `AUTH_APPLE_TEAM_KEY`, `AUTH_APPLE_TEAM_ID`, `AUTH_APPLE_KEY_ID` | the Apple Developer portal, only with Apple on |
| `SENTRY_DSN` | where an alarm goes. Optional to boot, but without it a failed rotation, or with Apple on its secret's expiry alarm, is an error line in the platform's log and nothing else — the backend's watch (§4) cannot see that credential |

`GOTRUE_EXTERNAL_APPLE_SECRET` is **not** on that list. The rotation mints it from the team key and
writes it into the watched directory before GoTrue starts, which is why an Apple client secret that
expires is nobody's calendar item.

---

## 3. Startup

`image/entrypoint.sh` runs as root under `tini`, and does this in order:

1. **Refuses a configuration that cannot work.** A missing variable, a value still carrying `<>`
   from the template, a secret shorter than 16 characters, either hook disabled, a hook secret not
   in Standard Webhooks form, a `GOTRUE_SMTP_*` transport left over from before the send-email hook,
   a password change that does not need the emailed code on a session over a day old
   (`GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION` not `true`), a provider that does not
   say whether it is on, or is on and half-configured — each exits 64 with the variable named.
2. **Prepares the volume.** `config/`, `state/`, `keys/` at `0700`, owned by the user GoTrue runs as,
   and the admin credential (`jwt_secret`) and, with Apple on, its team key written `0600`. With
   Apple off a team key from an earlier boot is removed. The watched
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
With `GOTRUE_EXTERNAL_APPLE_ENABLED=false` there is none: nothing is minted, due or alarmed on. Turning
Apple on or off is a variable change on the same volume: the next boot mints a secret, or drops the
one it finds.

### By hand

A shell in the running service, then:

```sh
# Such a shell is root's. Become the service's own user first: what root writes, neither GoTrue nor
# the hourly pass can read until the next restart.
su-exec supabase sh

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

`status` exits 2 when a credential is inside its alarm margin. `apply` exits non-zero when a
rotation it attempted did not verify and, where nothing was due, when the running service is not
publishing exactly the managed keys. Both are usable from a monitoring script as well as by hand.
Passes take turns: an `apply` started while another is under way says so and waits for it.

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
previous document, records the rollback, and exits non-zero. The exception is a pass that withdrew
a key: the previous document would trust that key again, so it is not restored, and no later pass
takes the key back in. A document GoTrue itself refuses is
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
variable changes; the rotation re-mints on the next boot, however long the old secret still had.

**Sign-up or a password reset fails, and no email arrives.** The send-email hook answered with an
error, which GoTrue turns into the student's request failing — by design: the token is rolled back
with it, so nothing half-issued is left and the student simply asks again. The backend's log names
the cause without any value from the request (`Account email …` lines, with `mail_outcome` and
`email_action_type`), and its Sentry has the error-level ones. In GoTrue's own log, `Hook requires
authorization token` means the two services hold different secrets, `Failed to reach hook within
maximum time` means the backend was unreachable or slower than five seconds, and an error that
quotes a message is the backend's own refusal.

**GoTrue will not start.** The entrypoint exits 64 with the variable named, and the platform
restarts the service up to ten times. Read that line: it is one of the checks in §3.1, and every one
of them is a configuration mistake rather than a code failure.

**A key is compromised.** `apply --force` publishes a replacement; the next pass promotes it and the
old key starts its overlap; then `apply --retire <old kid>` drops it at once instead of waiting out
the overlap, and succeeds only once the service has stopped publishing it. If it fails, the key is
out of the document for good but the running service still trusts it: restart the service. Until that
last command the old key is still published, so if the compromise is believed active, expect that
trade: dropping it early refuses the live tokens it signed.

---

## 6. Upgrade

Upstream Supabase Auth is consumed as the official image, pinned by tag **and** digest. Upgrading is
one reviewed change:

1. Read the upstream release notes for the version you are moving to.
2. Update the digest and tag in three places that a test keeps in agreement: `image/Dockerfile`,
   `pins.py`, and — if the bake-off's candidate still names it — `tools/identity_bakeoff`. The
   send-email hook's payload is validated strictly against this release's fields (§8), so the pull
   request's `Account email (end to end)` job is what says whether the new release still speaks
   the same contract.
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

---

## 8. Account email

GoTrue v2.197.0 hands each account message to an HTTP hook instead of its mailer when
`GOTRUE_HOOK_SEND_EMAIL_ENABLED` is set (`internal/api/mail.go:816-880`). The contract, read from
the pinned source and implemented by `eulen/accounts/send_email_hook.py`:

- **Request.** `POST` of `{metadata, user, email_data}` (`internal/hooks/v0hooks/v0hooks.go:244-260`),
  signed under Standard Webhooks: `webhook-id`, `webhook-timestamp`, and `webhook-signature` =
  `v1,<base64 HMAC-SHA256 of "{id}.{timestamp}.{body}">`, keyed with the secret's base64 body
  (`internal/hooks/hookshttp/hookshttp.go:136-155, 259-287`).
- **Answer.** `204` is success; a `200` whose JSON body is `{"error": {"http_code", "message"}}`
  fails the student's request with that status (`hookshttp.go:186-233`,
  `internal/hooks/hookserrors/hookserrors.go`). The backend answers `429` (the mail provider's
  per-second limit), `503` (anything else that might clear) or `500` (a type it does not send) this
  way, never as a bare status, because GoTrue re-asks at once on a bare `429` or `503`.
- **Time.** Five seconds in all, retries included (`hookshttp.go:27, 115`); the backend answers
  within four.
- **Failure fails the request.** GoTrue calls the hook inside the transaction that stores the new
  token and rolls it back on an error (`mail.go:335-347`), so a message that could not be sent
  leaves no half-issued link.
- **What still applies.** `GOTRUE_SMTP_MAX_FREQUENCY` (checked before every message, whatever sends
  it: `mail.go:323-327, 402, 441-445, 487, 528`) and `GOTRUE_RATE_LIMIT_EMAIL_SENT`
  (`mail.go:793-814`). What stops applying: every other `GOTRUE_SMTP_*` (GoTrue's own mailer, a
  no-op without a host: `internal/mailer/templatemailer/template.go:42-45`) and
  `GOTRUE_MAILER_URLPATHS_*` (its own templates' links; `/verify` was also their default).

**Which messages exist.** Under this configuration GoTrue can ask for `signup`, `recovery`,
`magiclink` (through `POST /otp` and `POST /magiclink`: magic-link sign-in stays enabled and
supported, and its message is intended product behaviour — founder decision D21, 2026-11-28), `email_change` (one message to the new address and,
with secure email change on by default, one to the current address) and `reauthentication` (a
code: `GET /reauthenticate` asks for it, and with
`GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION=true` a password change from a session
created more than 24 hours ago needs it — `config/auth.env.example` has the exact rule). The backend sends each in the student's language. It refuses `invite` (only the admin
credential can ask, and Eulen invites no one) and the seven `*_notification` types (each needs a
`GOTRUE_MAILER_NOTIFICATIONS_*_ENABLED` this configuration does not set), so if one is ever asked
for, the request fails visibly instead of sending a message nobody designed.

**The links** are `<CLIENT_ORIGIN>/verify?token_hash=<hash>&type=<type>`, which the client consumes
once by posting both to this service's `POST /verify` — not this service's own `GET /verify`, which
GoTrue's templates used to link to. The hash goes in verbatim, `pkce_` prefix included: that is the
value `POST /verify` looks up (`internal/api/verify.go:644-658`).

**Go-live (founder decision D24, 2026-11-28).** The backend is deployed first with its four
settings and verified ready; then this service gets the hook variables; then every
`GOTRUE_SMTP_*` except `GOTRUE_SMTP_MAX_FREQUENCY` is removed. Real delivery is enabled only after
three mandatory acceptance tests pass — (a) rendering verified in Gmail, Outlook and Apple Mail; (b) real delivery through Resend verified; (c) link tracking disabled, with proof that links are not rewritten and one-time tokens are not exposed — which have not been run yet
(`OPERATIONS.md`, account email). Every email is in the language saved from sign-up until the
student changes it (D23).

**Proven in CI** on every pull request: the `Account email (end to end)` job runs this pinned image
against the real backend and a capture of its mail-provider request, and follows each link through
`POST /verify` (`tools/account_email_e2e.py`).
