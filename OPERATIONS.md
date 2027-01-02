# Eulen — Operational Runbook

**Status:** Phase 12 deliverable (`EULEN_BACKEND_IMPLEMENTATION_PLAN.md` §12, "operational
runbook; secret-rotation procedure")
**Applies to:** the Eulen backend as deployed under `EULEN_BACKEND_ARCHITECTURE.md` §30
**Document role:** This document introduces no architecture. Where it states a rule, that
rule is already in the architecture and is cited; where it states a *procedure*, the
procedure is this document's, and it is written against the code as it exists.

---

## 1. What runs, and where

§30.1's four process roles from one codebase (§32.1), with the worker split into one
entry per queue class — seven entries, declared in `Procfile` — and the diagram browser. The
staff console is an eighth `Procfile` entry and a separate service, not one of the roles:

| Process | Command | What it is | Replicas |
|---|---|---|---|
| `api` | `uvicorn eulen.main:create_app --factory` | §26's HTTP + SSE surface | Scaled horizontally |
| `scheduler` | `python -m eulen.scheduler` | §24.4's due-work dispatcher | 1–2, safe under both |
| `worker-interactive` | `python -m eulen.worker interactive` | Every chat turn (§7.9) — a student is watching | Scaled with concurrent answers; always on |
| `worker-post-turn` | `python -m eulen.worker post_turn` | Seconds, must not block a response | Scaled with turn volume |
| `worker-long-running` | `python -m eulen.worker long_running` | Minutes, a student is waiting | Scaled with agentic volume |
| `worker-scheduled` | `python -m eulen.worker scheduled` | Everything the dispatcher hands over | 1–2 |
| `ingest` | `python -m eulen.knowledge.ingest` | The batch book-library image, run-and-release — hours; not a queue worker | On demand |
| `diagram-browser` | `deploy/diagram-browser/` (its own image) | Draws every diagram a client shows, and Mermaid diagrams and Arabic charts for exports (§16.4.1) — see below | 1, always on, private |
| `console` | `uvicorn eulen.console.main:create_app --factory` | The staff console behind `admin.eulen.ai`: staff sign-in, and §5's operator procedures forwarded to `api` — see *The staff console* below | 1, always on, private |

**One worker process consumes one queue** (§24.2). The queue is an argument to the entry
point rather than an environment variable, because it is a fact about which command ran.
A process draining more than one would put a batch of textbooks ahead of an upload
somebody is looking at.

**Every Python service sets `EULEN_ENV=production`**, the workers, the scheduler and `ingest`
as well as `api`: Railway reads variables per service, and nothing in the repository carries them, so
set it once as a shared variable. A hosted process runs only `production`: without it, or with `local`
or `test`, it refuses to start rather than running a profile that requires none of the production
secrets and serves the API's internal documentation. The deploy log names the variable
(`config/__init__.py`, `HOSTED_MARKER`).

**A proxy outside the private address space is named twice**: in `TRUSTED_PROXY_NETWORKS`, and in
`--forwarded-allow-ips` of `api`'s start command (`Procfile`, and `api`'s setting on Railway). Both
default to the private networks the platform's own edge calls from, so today neither needs setting.

### The settings of each Railway service

**This table is the record.** Each service's settings live on the service, set through Railway's API
or dashboard: set them from this table, compare a service against it, and change the two together.
No `railway.json` or `railway.toml` may exist in the repository: Railway's builder reads one at the
root for *every* service built from it, over that service's own settings
(`docs.railway.com/infrastructure-as-code`, read 2026-12-27). `tests/eulen/test_railway_settings.py`
holds that, and that the table names every `Procfile` entry and Dockerfiles that exist.

| Service | Builder | Start command | Pre-deploy command | Health check | Restart policy | Watch patterns | Public domain |
|---|---|---|---|---|---|---|---|
| `api` | `NIXPACKS` | `Procfile` | `bash -c 'alembic upgrade head && python -m eulen.accounts.catalogue sync'` | `/health/ready`, 120 s | `ON_FAILURE`, 3 retries | none | yes |
| `scheduler` | `NIXPACKS` | `Procfile` | none | none | `ALWAYS` | none | no |
| `worker-interactive` | `NIXPACKS` | `Procfile` | none | none | `ALWAYS` | none | no |
| `worker-post-turn` | `NIXPACKS` | `Procfile` | none | none | `ALWAYS` | none | no |
| `worker-long-running` | `NIXPACKS` | `Procfile` | none | none | `ALWAYS` | none | no |
| `worker-scheduled` | `NIXPACKS` | `Procfile` | none | none | `ALWAYS` | none | no |
| `ingest` | `NIXPACKS` | `Procfile` | none | none | `NEVER` | none | no |
| `console` | `NIXPACKS` | `Procfile` | none | `/health`, 30 s | `ON_FAILURE`, 3 retries | none | no |
| `diagram-browser` | `deploy/diagram-browser/Dockerfile` | the image's | none | none | `ALWAYS` | `deploy/diagram-browser/**` | no |
| `auth` | `vendors/supabase_auth/image/Dockerfile` | the image's | none | `/health`, 30 s | `ON_FAILURE`, 10 retries | `vendors/supabase_auth/**` | yes |

- **Every service** builds from the repository root (no root directory) and never sleeps.
- **Start command `Procfile`** means that service's own line in `Procfile`, copied whole. **Never leave
  it unset:** Nixpacks then starts the alphabetically first `Procfile` entry, which is `api`.
- **Every `NIXPACKS` service sets `NIXPACKS_UV_VERSION`** to `UV_VERSION` in
  `.github/workflows/ci.yml`, the uv the lock is tested with: Nixpacks' own default is too old to
  parse `pyproject.toml`'s `[tool.uv]`.
- **Every `NIXPACKS` service sets `UV_PROJECT_ENVIRONMENT=/opt/venv`**, the environment the image runs
  Python from. On 2026-12-28 Railway's builds began installing into `/app/.venv` instead, with the
  same Nixpacks and uv versions as sound builds that evening; why is not known. `api` and
  `worker-long-running` failed to deploy and their previous deployments kept serving; the scheduler
  and the other workers crash-looped on missing modules. Set it from PowerShell and read it back: Git
  Bash on Windows rewrites the value to a Windows path.
- **Railway's `SUCCESS` on a service without a health check does not prove its process started**: it
  reported it for each of those crash-looping services. Read the service's log after every deploy.
- **Replicas** are in *Railway replicas, derived* below; `diagram-browser` and `auth` run one each
  (`auth` has a volume, and a volume attaches to one service).
- **`api`'s health check allows 120 s** because every replica must be healthy inside the one window,
  and replicas do not start together. On 2026-12-28 a sound deploy failed at 30 s: the second
  replica's process started 24 s after the first and was ready about 34 s after the first began. The
  previous deployment kept serving.
- **The scheduler and the workers restart always.** They end on their own only by failing: they wait
  out a Redis outage, and the scheduler a database one, but a process that cannot start exits. A
  bounded policy would leave a queue unread, or nothing dispatched, until somebody redeployed. The
  price is that a misconfigured one restarts until it is corrected, naming the fault in its log.
- **`ingest` never restarts.** It runs once and exits (`eulen/knowledge/ingest.py`), and exit 1 is a
  finished run in which some documents failed: read its report, then run it again. Its deployment is
  its run, so leave its automatic deploys off.

### Region

**Recorded 2026-12-28, the day of the first production deployment: everything runs in EU West
(Amsterdam, `europe-west4-drams3a`).** The Railway project `eulen-backend`, environment
`production`, holds `api`, `auth` (its volume in the same region), `scheduler`, the four workers,
`diagram-browser`, `Postgres`, `Redis` and `auth-postgres`. `ingest` is not created yet, and there is
no `staging` environment. `https://api.eulen.ai/health/ready` reports Postgres, Redis, object storage
and inference `ok`, and `https://auth.eulen.ai` serves one ES256 signing key. **`SENTRY_DSN` is not
set, so error reporting is off in production.**

**The web client runs in EU West (Amsterdam, `europe-west4-drams3a`)**, a founder decision
recorded in `eulen-frontend`'s `FRONTEND_TECH_STACK.md` §8.3. Every signed-in request goes from
the student's browser to this backend, and the client's files are only the first load, so a
backend in another region adds its distance to every request. **Every backend service is provisioned
in EU West as well** (decided 2026-12-03 by the lead, under the founder's instruction); only a
proposal for a different region goes to the founders.

**Railway offers no region in the Middle East.** Its four deploy regions
(`docs.railway.com/deployments/regions`, read 2026-12-03) are US West (California, `us-west2`),
US East (Virginia, `us-east4-eqdc4a`), EU West (Amsterdam, `europe-west4-drams3a`) and Southeast
Asia (Singapore, `asia-southeast1-eqsg3a`). **The nearest of them to the Middle East is EU West
(Amsterdam).** Great-circle distance, in kilometres, from regional capitals and hubs:

| City | EU West (Amsterdam) | Southeast Asia (Singapore) | US East (Virginia) | US West (California) |
|---|---|---|---|---|
| Cairo | **3,283** | 8,260 | 9,373 | 12,018 |
| Beirut | **3,182** | 7,934 | 9,373 | 11,756 |
| Amman | **3,374** | 7,853 | 9,553 | 11,974 |
| Baghdad | **3,782** | 7,123 | 9,986 | 12,031 |
| Tehran | **4,063** | 6,607 | 10,189 | 11,865 |
| Kuwait City | **4,337** | 6,666 | 10,542 | 12,522 |
| Jeddah | **4,512** | 7,336 | 10,606 | 13,180 |
| Riyadh | **4,656** | 6,652 | 10,857 | 13,013 |
| Manama | **4,770** | 6,318 | 10,975 | 12,903 |
| Doha | **4,910** | 6,198 | 11,116 | 13,017 |
| Dubai | **5,160** | 5,837 | 11,349 | 13,055 |
| Muscat | 5,502 | **5,478** | 11,677 | 13,240 |

Amsterdam is nearest for every city but Muscat, where it and Singapore are within 25 km of each
other. Distance is a proxy: real round-trip time follows submarine-cable routes, so measure it
from the students' networks before relying on the comparison. Railway lists no edge location in
the Middle East either (`FRONTEND_TECH_STACK.md` §8.3). Recheck the regions page when Railway adds
one; the region of a service without a volume can be changed without downtime, and one with a
volume needs a migration with downtime (`docs.railway.com/deployments/regions`).

### Browser origins: CORS and sign-in redirects

Two browser clients call the API, both built from the `eulen-frontend` repository (founder
decision, 2026-12-18):

| Client | `production` | `staging` | Pull-request preview (runs against staging) | Calls |
|---|---|---|---|---|
| The web app (Railway service `web`) | `https://app.eulen.ai` | `https://app-staging.eulen.ai` | `https://web-eulen-frontend-pr-<n>.up.railway.app` | everything, with a bearer token |
| The marketing site (Railway service `site`) | `https://eulen.ai` | `https://staging.eulen.ai` | `https://site-eulen-frontend-pr-<n>.up.railway.app` | `GET /v1/plans` only, with no token |

Until 2026-12-18 the app was at `https://eulen.ai` and `https://staging.eulen.ai`; those are now the
site's. Staging and production both run the `production` profile, so these are per-environment
variables, not profile rules (`FRONTEND_TECH_STACK.md` §8.3). Set them on `api` (the only process
that answers a browser) and on the identity service:

| Service | Variable | `production` | `staging` |
|---|---|---|---|
| `api` | `CORS_ALLOWED_ORIGINS` | `["https://app.eulen.ai", "https://eulen.ai"]` | `["https://app.eulen.ai", "https://app-staging.eulen.ai", "https://eulen.ai", "https://staging.eulen.ai"]` |
| `api` | `CORS_ALLOWED_ORIGIN_REGEX` | **unset** (not blank: a blank value stops the boot) | `^https://(web\|site)-eulen-frontend-pr-[1-9][0-9]{0,3}\.up\.railway\.app$` |
| `api`, workers | `CLIENT_ORIGIN` | `https://app.eulen.ai` | `https://app-staging.eulen.ai` |
| identity | `GOTRUE_SITE_URL` | `https://app.eulen.ai` | `https://app-staging.eulen.ai` |
| identity | `GOTRUE_URI_ALLOW_LIST` | `https://app.eulen.ai,https://app.eulen.ai/**` | the staging pair, then the preview entries below |

The `\|` in the pattern is this table's escape for `|`; the value is
`^https://(web|site)-eulen-frontend-pr-[1-9][0-9]{0,3}\.up\.railway\.app$`.

**Only the app signs in, sends mail links and is returned to.** `CLIENT_ORIGIN`, `GOTRUE_SITE_URL`
and `GOTRUE_URI_ALLOW_LIST` name the app's origins and never the site's: the site has no session,
and a sign-in redirect allowed to it would deliver a sign-in's result to a page that has no use for
it. Everything a student is sent back to is built from `CLIENT_ORIGIN` — account-email links
(`<CLIENT_ORIGIN>/verify`), notification buttons (`<CLIENT_ORIGIN>/`, `/plan`), and a reference
manager's return (`<CLIENT_ORIGIN>/library/import`) — so moving the app is this variable, not code.
Stripe's return pages are their own three variables, `BILLING_CHECKOUT_SUCCESS_URL`,
`BILLING_CHECKOUT_CANCEL_URL` and `BILLING_PORTAL_RETURN_URL`, full URLs on the app's origin
(`https://app.eulen.ai/…` in production, `https://app-staging.eulen.ai/…` in staging). The Zotero
and Mendeley applications register **this API's** callback (`ZOTERO_REDIRECT_URI`,
`MENDELEY_REDIRECT_URI`, `/v1/reference-managers/<vendor>/callback`), not the client's, so the
app's move changes nothing registered with either vendor.

**Why the site is a CORS origin, and why that is safe.** The site's pricing page reads
`GET /v1/plans` in the browser, so its origin must be admitted. Starlette's CORS middleware is one
policy for the whole application, and scoping an origin to one route would mean a second, hand-built
CORS layer in front of it — more code on the security boundary for no gain, because admitting the
site grants nothing a page without a token could use: the API authenticates only with an
`Authorization` bearer header, never a cookie, and `allow_credentials` is off
(`eulen/security/headers.py`), so a script on the site's origin can read exactly what `curl` can,
which is the routes in `PUBLIC_PATHS` and nothing else. A bearer token lives in the app's origin and
is never readable from the site's.

**Why staging also admits the production origins.** Staging's list has carried production's origin
beside its own since it was written (2026-12-03); no record states why. The move keeps that shape
rather than deciding it: each client's production origin is admitted by staging as well as by
production. It grants nothing beyond what the paragraph above describes — no credential crosses
environments, since each has its own identity service.

**Status, 2026-12-28:** `production` exists and `staging` does not (Region, above), so staging's
values are applied when it is provisioned. Four of production's values were compared with this table
and match it exactly: `CORS_ALLOWED_ORIGINS` and `CLIENT_ORIGIN` on `api`, and `GOTRUE_SITE_URL` and
`GOTRUE_URI_ALLOW_LIST` on `auth`.

**The preview hostname.** Railway names a pull request's environment `<repository>-pr-<number>`
and gives each service with a Railway-provided domain `<service>-<environment>.up.railway.app`.
So the web app's preview for pull request 24 would be
`https://web-eulen-frontend-pr-24.up.railway.app`, and the site's
`https://site-eulen-frontend-pr-24.up.railway.app`. Established from the Railway GitHub bot's
comments on the public example repository of Railway's own PR-environments guide
(`WillRaphaelson/railway-content`, pull requests 1–4: environment `railway-content-pr-2`, service
`frontend`, `https://frontend-railway-content-pr-2.up.railway.app`); Railway's documentation does
not state the shape. **It has not yet been observed on an `eulen-frontend` preview (none exists on
2026-12-03); confirm it against the first one** — the bot's comment
on the pull request names it — and correct this table and `tests/eulen/security/test_headers.py`
together if it differs. A preview whose hostname does not match is refused by both services, so a
wrong pattern fails closed: the preview cannot call the API or finish signing in.

**`CORS_ALLOWED_ORIGIN_REGEX`** is matched against the whole `Origin` header. It admits only the
`web` and `site` services of `eulen-frontend`'s previews, pull requests 1–9999: a fixed
alternative of the two service names, escaped dots, a fixed `.up.railway.app` suffix, and digits
where the number goes, so neither another service's preview, another repository's, a longer
hostname ending in someone else's domain, nor plain `http` passes.
The settings refuse a pattern that does not compile or that admits an unrelated origin
(`config/base.py`, `_cors_origin_pattern_is_narrow`), and the tests prove the staging value against
the lookalikes. Production sets none.

**`GOTRUE_URI_ALLOW_LIST` in staging** is, as one comma-separated value with no spaces — the app's
previews only (`web-…`), because the site never signs in:

```
https://app-staging.eulen.ai,https://app-staging.eulen.ai/**,https://web-eulen-frontend-pr-[1-9].up.railway.app,https://web-eulen-frontend-pr-[1-9].up.railway.app/**,https://web-eulen-frontend-pr-[1-9][0-9].up.railway.app,https://web-eulen-frontend-pr-[1-9][0-9].up.railway.app/**,https://web-eulen-frontend-pr-[1-9][0-9][0-9].up.railway.app,https://web-eulen-frontend-pr-[1-9][0-9][0-9].up.railway.app/**,https://web-eulen-frontend-pr-[1-9][0-9][0-9][0-9].up.railway.app,https://web-eulen-frontend-pr-[1-9][0-9][0-9][0-9].up.railway.app/**
```

Written against GoTrue v2.197.0's own matching, read from its source: the variable is split on
every comma and nothing is trimmed (`envconfig` v1.4.0), each entry is compiled with
`glob.MustCompile(uri, '.', '/')` (`internal/conf/configuration.go`), and a `redirect_to` with its
fragment removed must match an entry whole (`internal/utilities/request.go`,
`IsRedirectURLValid`). In that glob syntax `*` matches any run of characters up to a `.` or `/`,
so `pr-*` would admit `pr-anything`; `[1-9][0-9]…` admits only a pull-request number, one entry
per length because a `{a,b}` alternative would be split at its comma. Each length needs the bare
origin and the `/**` form, as the template does (`vendors/supabase_auth/config/auth.env.example`).
A redirect to `GOTRUE_SITE_URL`'s own scheme, host and port is allowed before the list is read,
so the staging pair keeps the template's form rather than adding anything.

**The accepted risk in staging, and the rule that bounds it.** A `*.up.railway.app` hostname
belongs to whichever Railway project claims it first, so while no preview holds
`web-eulen-frontend-pr-<n>` (or `site-eulen-frontend-pr-<n>`), another Railway user can create it.
For CORS that matters little: the
API takes bearer tokens and no cookies, so a page at that hostname gains nothing a page anywhere
else lacks. For the identity service it matters: a sign-in link whose `redirect_to` names such a
hostname delivers that sign-in's result to it, which is why the identity service's list names the
app's previews (`web-…`) and never the site's. Production allows none of these hostnames, and
staging's identity service and database are staging's own, so the exposure is staging accounts
only.

**Decided 2026-12-03 by the lead, under the founder's instruction to add the preview pattern to
staging's allow list: the preview entries are accepted, and staging holds only the team's test
accounts — never real student data and never real credentials.** This is binding on every
operator. It is revisited if staging ever holds real users, or if the previews move to custom
domains under `eulen.ai`.

### The Turnstile widget's hostnames

The web app renders Cloudflare's Turnstile widget (sign-up, sign-in, password reset, and §6.3's
security check); the marketing site renders none. A Turnstile widget runs only on the hostnames
listed under its **Hostname Management** in the Cloudflare dashboard (*Turnstile → the widget →
Settings*), and that list is the only hostname check there is: neither the API
(`eulen/security/turnstile.py` reads Siteverify's `success` and nothing else) nor the identity
service (GoTrue v2.197.0, `internal/api/middleware.go`, `verifyCaptcha`, which decodes `hostname`
and checks only `success`) compares the token's `hostname`. So the list is set here, per
environment, and nothing in either service changes with it.

One widget per environment. Its site key is the web app's `VITE_TURNSTILE_SITE_KEY`, and its secret
is both `TURNSTILE_SECRET_KEY` on `api` and `GOTRUE_SECURITY_CAPTCHA_SECRET` on the identity
service, because a token the widget issues is verified by whichever of the two the request reaches.

| Widget | Hostname Management lists exactly |
|---|---|
| `production` | `app.eulen.ai` |
| `staging` | `app-staging.eulen.ai`, plus each open `web` preview that needs to sign in (below) |

**Never list `eulen.ai` itself.** Cloudflare's rule is that "adding a hostname automatically
authorizes all of its subdomains", and wildcard characters are not accepted
(`developers.cloudflare.com/turnstile/additional-configuration/hostname-management/`, read
2026-12-18): listing the apex would authorize every subdomain, the marketing site included. The
same page sets the size of the list: at most 10 hostnames per widget on the free plan, 200 on
Enterprise.

**Pull-request previews cannot be covered by a pattern.** A preview's hostname,
`web-eulen-frontend-pr-<n>.up.railway.app`, has no parent Eulen owns: the only parent that would
cover every preview is `up.railway.app`, which by the subdomain rule would authorize the widget on
every site anyone hosts on Railway, so it is never listed. On a hostname that is not listed the
widget fails with error `110200`, "Domain not authorized" (Cloudflare's client-side error-code
table, `developers.cloudflare.com/turnstile/troubleshooting/client-side-errors/error-codes/`, read
2026-12-18), no token is issued, and staging's identity service refuses sign-up, password sign-in
and password reset for want of one (GoTrue's `verifyCaptcha` guards `/signup`, `/token` for the
password grant, `/recover`, `/otp`, `/magiclink` and `/resend`). Cloudflare's test site key
(`1x00000000000000000000AA`) runs on any hostname, but it issues a dummy token that "production
secret keys will reject" (`developers.cloudflare.com/turnstile/troubleshooting/testing/`, read
2026-12-18), so it would work on a preview only if staging's secrets were the matching test secret —
which would switch staging's bot defence off, so staging keeps its real keys.

**Each preview that needs to sign in is added by hand (founder, 2026-12-18).** When a pull-request
preview of the `web` service needs sign-up or password sign-in, its exact hostname,
`web-eulen-frontend-pr-<n>.up.railway.app`, is added to the **staging** widget's Hostname Management
list in the Cloudflare dashboard, and removed when the preview closes (the pull request is merged or
closed). The staging list therefore holds `app-staging.eulen.ai` and at most nine open previews,
inside the free plan's ten. Production's widget never lists a preview. A preview whose hostname is
not listed still shows its signed-out screens; its sign-up, sign-in and password reset fail with
`110200` until the hostname is added. The site's previews (`site-…`) render no widget and are never
listed.

### The attachment bucket's CORS rule

The web client uploads an attachment's bytes straight to the bucket with the presigned `PUT`
`POST /v1/attachments` returns, and reads a ready one with the presigned `GET`
`GET /v1/attachments/{id}` returns (`data/objects.py`). Both are cross-origin requests the
**bucket** answers, so the variables above do nothing for them: without a CORS rule on the bucket,
every upload from the web client fails at its preflight. The rule is `tools/bucket_cors.py`'s, and
its docstring gives the reason for each part (founder decision, 2026-12-06: `PUT` and `GET` from
Eulen's web origins, on the attachment bucket only — Eulen has one bucket, `OBJECT_STORAGE_BUCKET`,
and a CORS rule belongs to a bucket, not a prefix). Only the app's origins: the marketing site
never touches storage. Staging admits the production app as the API's staging list does (above):

| Bucket serving | `AllowedOrigins` |
|---|---|
| `production` | `https://app.eulen.ai` |
| `staging` | `https://app.eulen.ai`, `https://app-staging.eulen.ai`, `https://web-eulen-frontend-pr-*.up.railway.app` |
| a development or test stack (`local`) | `http://localhost:5173`, `http://localhost:8080`, `http://127.0.0.1:4180` |

Every bucket: `AllowedMethods` `PUT`, `GET`; `AllowedHeaders` `content-type`; no
`ExposeHeaders`; `MaxAgeSeconds` 300. `Content-Length`, the other header the `PUT` is signed over,
is a forbidden request-header the browser sets itself and never lists in a preflight
(`fetch.spec.whatwg.org`, "forbidden request-header"), so naming it would allow nothing. A preflight
is cached per URL, and every presigned URL is unique and dies after 300 seconds, so a longer cache
could never be used.

**The preview origin is wider than the API's pattern, and that is accepted.** The API matches
previews with a regular expression; a bucket cannot. Cloudflare R2 takes at most one `*` per origin,
and it may span dots (`developers.cloudflare.com/r2/buckets/cors/`, read 2026-12-06); S3 the same.
`https://web-eulen-frontend-pr-*.up.railway.app` is the narrowest such pattern that admits every
preview, and it also admits any other `web-eulen-frontend-pr-<anything>.up.railway.app` — a name
another Railway user could claim (the accepted risk above). In CORS that is small: an admitted page
could read a bucket response only with a presigned URL, which only the API issues, after a staging
sign-in; the rule grants no access, the signature does. Staging holds only the team's test accounts
(the decision above), and production admits no preview.

**Applying it needs a token the backend does not run with.** The backend's own R2 token is scoped
to reading and writing objects (`data/objects.py`), and R2 refuses it `GetBucketCors` and
`PutBucketCors`. Create an R2 API token with **Admin Read & Write** on the one bucket, use it for
this command only, and delete it afterwards — never set it on a service:

```
OBJECT_STORAGE_ENDPOINT=… OBJECT_STORAGE_REGION=auto OBJECT_STORAGE_BUCKET=… \
OBJECT_STORAGE_ACCESS_KEY_ID=<admin token id> OBJECT_STORAGE_SECRET_ACCESS_KEY=<admin token secret> \
uv run python -m tools.bucket_cors --environment production          # or staging, local
uv run python -m tools.bucket_cors --environment production --check  # read only
```

It reads the bucket's rule first and writes only when it differs, then reads it back: `0` means the
bucket holds the rule (`unchanged` or `applied`), `1` that it does not (`--check`, or a store that
reported something else after the write), `2` that it never reached the question (storage not
configured, or the credential refused). R2 can take up to 30 seconds to propagate a rule. The same
rule can be set from the dashboard (*R2 → bucket → Settings → CORS Policy*) as the JSON the command
prints under `wanted`.

**Checking it from outside**, with a presigned `PUT` URL from `POST /v1/attachments`: a preflight
from an allowed origin is `200` with `Access-Control-Allow-Origin` naming it, and from any other
origin it is `403` with no CORS headers.

```
curl -si -X OPTIONS "<presigned PUT url>" -H "Origin: https://app.eulen.ai" \
  -H "Access-Control-Request-Method: PUT" -H "Access-Control-Request-Headers: content-type"
```

**Status, 2026-12-07: the development bucket `eulen-storage-dev` (R2, Eastern Europe) holds the
`local` rule.** It was set from the Cloudflare dashboard (*R2 → bucket → Settings → CORS Policy*) as
the JSON `tools/bucket_cors.py` gives for `local`, at the founder's instruction, rather than with an
admin token, so no bucket-administration credential was created. It replaced a rule set by hand
earlier that admitted `https://eulen.ai`, `https://staging.eulen.ai` and `http://localhost:5173`
with a 3600-second cache; those origins belong to the production and staging buckets, which did not
exist then. It was verified from outside with URLs presigned by `ObjectStorage` using the backend's
own object-scoped token, over HTTPS against R2: preflights for `PUT` from `http://localhost:5173`
and `http://127.0.0.1:4180` answered `204` with `Access-Control-Allow-Origin` naming the origin and
`Access-Control-Allow-Methods: PUT, GET`. Preflights from `https://evil.example` and
`https://eulen.ai`, one asking for `DELETE`, and one asking for an extra header `x-extra` were each
refused `403` with no CORS headers. A `PUT` with the signed headers from `http://localhost:5173`
returned `200` with `Access-Control-Allow-Origin`. The presigned `GET` returned the same bytes with
`Access-Control-Allow-Origin` for `http://localhost:5173` and none for `https://evil.example`. The
test object under `tmp/` was deleted. `--check` could not be run against it: the only credential
available is the object-scoped token, which R2 refuses `GetBucketCors` (`AccessDenied`, exit `2`).

**Status, 2026-12-28: the production bucket's rule is confirmed by its behaviour.** It was set from
the Cloudflare dashboard and probed from outside with preflights for `PUT` and `GET`. From
`https://app.eulen.ai` they answered `204`, with `Access-Control-Allow-Origin` naming the origin,
`Access-Control-Allow-Methods: PUT, GET` and `content-type` allowed; from `https://evil.example`,
`403`. `--check` itself was not run. Still to do: apply `--environment staging` (or its dashboard
JSON) to the `staging` bucket when it is provisioned, and update this paragraph.

**Observed on a store, not only stubbed.** `tests/tools/test_bucket_cors.py` proves the rule and the
reconcile logic against `botocore`'s stubber. On 2026-12-06 the command was also run against
VersityGW v1.11.0
(`versity/versitygw:v1.11.0@sha256:8319a530d08d537426e2f855bae5280709795dc73a3f0c347973ef915d6343c5`),
an S3 gateway that enforces bucket CORS, with URLs presigned by `ObjectStorage` itself: `--check` on
a bare bucket reported `differs` (exit 1), the first apply `applied`, the second `unchanged`. Under
the `local` rule a preflight from `http://127.0.0.1:4180` passed, and one from an unlisted origin,
one asking for another header and one asking for `DELETE` were each refused `403`; a `PUT` with the
signed headers succeeded with `Access-Control-Allow-Origin`, one with a different `Content-Length`
or `Content-Type` failed `SignatureDoesNotMatch`; the presigned `GET` carried
`Access-Control-Allow-Origin` for the allowed origin and none for an unlisted one. Under the
`staging` rule a preview hostname and `https://staging.eulen.ai` (then the app's staging origin) passed, and
`https://web-eulen-frontend-pr-24.up.railway.app.example.com` and `http://127.0.0.1:4180` were
refused.

### The diagram browser

`diagram-browser` is the one service not built from `Procfile`: Playwright's official server
(`mcr.microsoft.com/playwright`, pinned by digest to the release `uv.lock` pins for the Python
client) with Noto fonts added, reachable only on the project's private network. `serve.sh`
starts `proxy.mjs` in front of it, which checks the request path against the token and starts
Playwright on loopback with the token in neither its arguments nor its environment — so the
credential cannot be read from a process list.
`worker-long-running` connects once per export that contains a Mermaid diagram or a chart with
Arabic in it, is handed a fresh browser, draws them there, Mermaid with the build vendored in
`eulen/services/assets/`, and closes it. An export's other charts never touch it. `api` keeps one
connection per process, opened on the first picture asked for, and draws every diagram a client
shows on it — charts and Mermaid, a picture for each color scheme (`POST /v1/diagrams/preview`,
since 2026-11-23). Chosen 2026-09-27 over a hosted-browser vendor — the reasoning is §16.4.1 of
the architecture.

**Setting it up** (once per environment):

1. New service from this repository, with `diagram-browser`'s row of *The settings of each Railway
   service* above. **Do not generate a public domain** — the service is private.
2. Variable `DIAGRAM_BROWSER_TOKEN`: 48 characters from `openssl rand -hex 24`, or Railway's
   secret generator restricted to letters and digits. `serve.sh` refuses to start with fewer
   than 32 characters, or with anything but `A–Z a–z 0–9 _ -`, because the token is the URL
   path the server accepts and the only thing standing between the private network and a
   browser.
3. Variable `PORT=3000`, on `diagram-browser` itself. `proxy.mjs` listens on `PORT`, and Railway
   sets one of its own choosing on a service that sets none (`8080` on 2026-12-28), which
   replaces the image's `3000`. The address in step 4 names 3000, so without this variable the
   service starts, logs `listening on 8080`, and refuses every connection: `api` logs
   `A diagram's pictures could not be drawn` with `ECONNREFUSED …:3000`, and every diagram is
   shown as its source. Production ran that way from 2026-12-27 to 2026-12-29. The line to look
   for after a deploy is `diagram-browser: listening on 3000`.
4. On **`api` and `worker-long-running`**, and no other service:
   `DIAGRAM_RENDER_BROWSER_URL=ws://${{diagram-browser.RAILWAY_PRIVATE_DOMAIN}}:3000/${{diagram-browser.DIAGRAM_BROWSER_TOKEN}}`.
   Reference variables, so rotating the token updates both values too. Without it on `api`,
   no client sees a diagram's picture: every diagram is shown as its source.
5. **Never** point `BROWSER_CDP_URL` (§10.9's fetch ladder) at this service. That browser
   visits pages a turn chose on the open internet; this one sits beside the database.

**If rung 3 is ever switched on, where its browser runs decides what it needs.** The ladder
validates every request the browser makes (the navigation, each redirect hop, each subresource)
against the SSRF guard, and refuses WebSockets, downloads, service workers and media. A browser
resolves names itself, though, so that validation is a check at an instant and not a pin on
the connection that follows. A **hosted browser on somebody else's network** (Browserbase) can
reach nothing of Eulen's and needs nothing more. A **self-run Chromium on Railway's private
network** can reach the database and Redis, and needs an egress policy on its own service: deny
the private ranges (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `fd00::/8`, `fe80::/10`,
`169.254.0.0/16`) and `*.railway.internal` at the network layer, as §21.4 allows. The setting is
refused nowhere in code, because the code cannot know where a URL points; this is the control
that does.

**Checking it works.** Export a Writer document containing a Mermaid diagram as PDF. The
diagram is a picture, not its labelled source, and `worker-long-running` logs
`Mermaid diagrams rendered` with `diagram_rendered` equal to `diagram_count` and a
`diagram_render_seconds` of about 1.5 plus 0.2 per diagram. Then open an answer with a diagram
in the app: it shows as a picture, and `api` logs `Diagram pictures drawn` with a
`diagram_render_seconds` of about 1.5 for its first picture after a start (the connection and
Mermaid's load) and well under a second after that. The service's own log shows
`Listening on ws://[::]:3000/…` once per start.

**Sizing.** One Chromium per concurrent export, and `worker-long-running` runs exports in its
ten-job pool (Deep Research and Council have a pool of their own beside it, which opens no
browser); and one Chromium for each `api` replica, kept open, with two pages
(`PICTURE_PAGES`). One browser drawing a 61-node flowchart measured 254 MB (2026-09-27), so the
service peaks near 2.5 GB with ten exports drawing at once, plus about that much for each `api`
replica; idle, it holds the Node server and the `api` replicas' browsers. Every client counts
against `DIAGRAM_BROWSER_MAX_CLIENTS` (default 10): with more than one or two `api` replicas,
raise it by their number, and raise it with the export pool's concurrency too — a connection
past the limit waits rather than fails, and a picture that waits past
`DIAGRAM_RENDER_TIMEOUT_SECONDS` is shown as its source.

**When it is down**, nothing fails: an export's Mermaid diagrams, and its charts with Arabic in
them, carry their labelled source (§32.44), and the worker logs `Mermaid rendering was
unavailable` with the exception; its other charts are unaffected. A client shows every diagram
it has no picture for as its source, and `api` logs `A diagram's pictures could not be drawn`,
trying the browser again at most every five seconds; pictures drawn before the outage are still
answered from memory.

**Upgrading Playwright** is one change: `uv.lock`, the Dockerfile's tag, digest and
`PLAYWRIGHT_VERSION` together. `tests/eulen/workspace/test_diagram_browser.py` fails the build
while any of the three disagree, and CI renders every Mermaid test through the rebuilt image.

**Upgrading Mermaid** is a deliberate change of how every student's diagram looks, in chat
and in exports alike: replace `eulen/services/assets/mermaid.min.js` with the new release's
`dist/mermaid.min.js`, and update `MERMAID_VERSION` and `MERMAID_SCRIPT_INTEGRITY` in
`eulen/services/diagrams.py`. No client changes: every client shows the server's pictures.

**Two scheduler replicas are safe by construction** (§32.8). The claim is a single
`FOR UPDATE SKIP LOCKED` statement with a lease; there is no leader election and no lock
key, and running exactly one replica is not a requirement.

### The staff console

`console` is the service behind the staff dashboard at `https://admin.eulen.ai` (founder,
2026-12-28). It is a separate service built from this repository (`eulen/console`, whose
docstring is its contract with the dashboard). It does three things: signs staff in with Google,
checks every request against a list of staff addresses, and forwards a fixed table of operations
to `api`'s signed operator surface, `/internal/v1/admin` (§5's institution, announcement, picture
and standing procedures, and its account lookup, free plans and renewal stops), signing each with
`ADMIN_API_SECRET` and naming the signed-in address as its `operator`. The table is `OPERATIONS`
in `eulen/console/forwarding.py`, and `tests/eulen/console/test_api_seam.py` fails if a row names
a route `api` does not mount. The account export and the events feed are not in the table. Staff
are not Eulen users: the console never touches a user account or the identity service.

**It holds no database, storage, payment or mail credential, and is given none.** It reads the
seven variables below and how to log (`LOG_LEVEL`, `SENTRY_DSN`, `SENTRY_RELEASE`,
`SENTRY_TRACES_SAMPLE_RATE`), and nothing else: not `EULEN_ENV`, and none of the backend's shared
variables, so do not attach them to it. All seven are required. With one missing, blank or
malformed the process exits before it listens, and the deploy log names the variable and never
its value.

| Variable | Value | Where it comes from |
|---|---|---|
| `CONSOLE_PUBLIC_URL` | `https://admin.eulen.ai`: lower case, no path, no trailing slash | The dashboard's address. The sign-in redirect, the `Origin` every change must carry and the redirect after sign-in are built from it, never from a request |
| `CONSOLE_GOOGLE_CLIENT_ID` | The OAuth client's ID | Google Cloud, below |
| `CONSOLE_GOOGLE_CLIENT_SECRET` | The OAuth client's secret | Google Cloud, below |
| `CONSOLE_STAFF_EMAILS` | A JSON array: `["staff@example.com","lead@example.com"]` | The founders. One role: every address on it may do everything the console offers. Never empty |
| `CONSOLE_SESSION_SECRET` | At least 32 bytes: `openssl rand -base64 48` | Generated here, held by `console` alone |
| `CONSOLE_API_URL` | `http://${{api.RAILWAY_PRIVATE_DOMAIN}}:${{api.PORT}}` | `api`'s private address, as an origin with no path. `${{api.PORT}}` resolves only if `PORT` is set as a variable on `api` (`docs.railway.com/networking/domains/working-with-domains`, read 2026-12-28) |
| `ADMIN_API_SECRET` | `${{api.ADMIN_API_SECRET}}` | The same value `api` verifies with. A reference, so the two cannot drift |

**It has no public domain.** The dashboard's own server answers at `admin.eulen.ai`: it serves the
browser application and passes `/api/*`, path unchanged, to `console` over the private network.
`/health` is for the platform's check and is not passed on. `console` believes the forwarding
headers of the same private networks `api` does (`Procfile`), so behind that server its answers
carry `Strict-Transport-Security` when the server sends `X-Forwarded-Proto: https`.

**Creating the Google OAuth client** (once per environment):

1. In Google Cloud's console, under *Google Auth Platform*, configure the consent screen with the
   audience **Internal** if the staff are all in one Google Workspace organization: Google then
   refuses every other account before the console sees it. With **External**, the allowlist alone
   decides, which it does either way.
2. Create a client of type **Web application**. Authorized redirect URI, exactly:
   `https://admin.eulen.ai/api/auth/callback`. No authorized JavaScript origin is needed: the
   browser never talks to Google's token endpoint.
3. Set the client's ID and secret on `console` and redeploy. The scopes requested are `openid` and
   `email`, and nothing else is ever read from the account.

**Adding or removing a staff member** is an edit to `CONSOLE_STAFF_EMAILS` and a redeploy.
Addresses are compared trimmed and without case. The list is read on every request, so a removed
address is refused on its next request after the deploy, whatever session it holds, with no need
to rotate anything. The address must be the one the person's Google account signs in with.

**Who did what.** Every operation the console forwards, a read as much as a change, is one `info`
line from `eulen.console.forwarding`, `An operation was forwarded`, with `staff`, `operation` (the
method and path, such as `POST /accounts/{id}/standing/suspend`), `target` (the account's,
institution's or announcement's id, empty for a list or a lookup), `upstream_status` and the
correlation id the dashboard's response carried in `X-Correlation-ID`. So the log says which staff
member looked at which account, as well as who changed what. `api` records the same address as
the `operator` of a change itself. No line holds a request or response body, or the address an
account lookup searched for.

**When sign-in fails**, the dashboard is returned to with one of two codes, and `console`'s log
has the reason:

| What staff see | Log line | Check |
|---|---|---|
| `?sign_in=not_allowed` | `A sign-in was refused: the Google account is not on the allowlist`, with `account` | The address in `account` against `CONSOLE_STAFF_EMAILS`: a different Google account, an alias, a typo in the list |
| `?sign_in=failed`, `reason: state_mismatch` | `A sign-in failed` | The sign-in took over ten minutes, the browser blocks cookies, or the dashboard's server is not passing `/api/*` on the same origin |
| `?sign_in=failed`, `reason: code_refused` | `A sign-in failed` | The client's secret, and that the redirect URI in Google Cloud is `CONSOLE_PUBLIC_URL` + `/api/auth/callback` exactly |
| `?sign_in=failed`, `reason: google_unreachable` or `keys_unavailable` | `A sign-in failed` | Outbound access from `console` to `oauth2.googleapis.com` and `www.googleapis.com` |
| `?sign_in=failed`, `reason: InvalidAudienceError` | `A sign-in failed` | `CONSOLE_GOOGLE_CLIENT_ID` is another client's |
| Google's own error page, `redirect_uri_mismatch` | none: the browser never returned | The authorized redirect URI in Google Cloud |
| Signed in, then every change answers `csrf_failed` | `A changing request was refused` | `CONSOLE_PUBLIC_URL` is not the address in the browser's bar, character for character |
| Signed in, then every operation answers `api_refused` | `The Eulen API refused the console's signature`, at `error` | `ADMIN_API_SECRET` differs between `console` and `api`, or the two clocks are over five minutes apart |
| Signed in, then every operation answers `api_unreachable` | `The Eulen API did not answer an operation` | `CONSOLE_API_URL`, and that `api` is up |

### Which file types a deployment offers — and how to know

`GET /v1/capabilities/attachments` publishes only the types the answering process has been seen
decoding (`knowledge/ingestion/decoders.py`): each row needs its libraries importable **and** a
few hundred bytes of the real format to decode, once, on first use. Both `api` and
`worker-long-running` log the result at startup as `ingestion_types_offered` and
`ingestion_types_withdrawn` (a type whose route is served but whose decoder failed — the line to read
when someone reports that a format is missing). After a deploy, check that the capabilities answer
lists every type you expect; a missing `application/pdf`, `.docx` or `.pptx` means that service's
image did not install the `ingest` dependency group (it is missing `EULEN_INGEST_GROUP=1`, see below)
or a native library did not load. What reads `image/heic` and `.xlsx` is in every image, so one of
them missing alone is a library that did not load. A warning with `decoder_canary` names which check
failed. Nothing fails for the student: the type is simply not offered. An `api` without the group
does not start at all in production — same variable, different symptom, named there.

### Grobid (optional)

The academic-reference lane (§32.13) is the project's own published container, run as a private
service; nothing in this repository builds it. The CRF-only image is the one this lane needs — it
is about 500 MB, where the `-full` image is about 8 GB and expects a GPU for models this lane does
not use:

```
docker run --rm --init --ulimit core=0 -p 8070:8070 grobid/grobid:0.9.1-crf
```

Set `GROBID_URL` to its private address on the processes that run ingestion (`worker-long-running`
and `ingest`). The upstream guidance is about 3 GB of RAM for citation extraction and 6–8 GB under
parallel load; one replica serves launch volume, because a call only happens for an uploaded PDF
that is at most 300 pages and carries a reference-section heading. **Unset or unreachable is
safe:** the document finishes ready and its reference export is empty; the failure is logged as a
warning and never fails an ingestion. Pin the tag — an unpinned `latest` would change what a
reference export contains without a deploy. Sources: `grobid.readthedocs.io/en/latest/Grobid-docker/`
(read 2026-10-11).

### Dependency groups per image

Nixpacks installs the base runtime set (`uv sync --no-dev --frozen`). A service asks for the
`ingest` group with one Railway variable, which `nixpacks.toml`'s `[phases.install]` reads and
turns into `uv sync --frozen --no-dev --group ingest`:

| Service | `EULEN_INGEST_GROUP` | What it gets |
|---|---|---|
| `api`, `worker-long-running`, `ingest` | `1` | base + `ingest` (Docling, `pdfplumber`, the OCR SDK) |
| Every other `NIXPACKS` service, `console` included | unset | base only |

`api` asks because §32.44 makes availability an **import probe** in the process that answers
it, and `api` is what answers `GET /v1/capabilities/attachments`. An `api` image without the
group does not start in production: its OCR extension reports itself unavailable and
`assess_extensions` raises `RequiredExtensionError` before the first request. The two ingestion
roles ask because they parse uploads; no other service does, and the other images do not carry
Docling, torch or the OCR SDK. A PDF fetched from the web is not an upload: its text layer is read
with `pypdfium2` and `pypdf`, which every image has (§32.82). `tests/eulen/test_nixpacks.py` holds
the install phase, the opt-in guard and the group's contents; CI's **Image install and startup** job
installs the group with that command, imports the OCR SDK and Docling, and starts a production `api`
against it.

**Docling's models are fetched at build, not at the first upload** (§32.89). The structural
parser loads a layout model and a table model on its first document. Measured: with the models
on disk the first parse in a process is 5.8 s and every later one 1.4 s; with an empty cache it
is 59.9 s and a 506 MB download from huggingface.co, at the moment a student's file arrives, on
every fresh container — and a Hugging Face outage fails every PDF, DOCX and PPTX until it ends.
The build step is in the repository (`nixpacks.toml`, `[phases.build]`), and a service opts in
with **one Railway variable**: `DOCLING_ARTIFACTS_PATH=/app/docling-models`, set on
`worker-long-running` and `ingest` (the services that parse; `api` only probes for the library,
and the rest never touch a document). Railway exposes a service variable to both its build and
its running process, so the directory the models are put in is the one Docling reads them from.
On a service without the variable the build command is a shell `if` that runs nothing. The step
downloads the layout and table models and nothing else (669 MB; the layout model ships an ONNX
variant too) and refuses to run with the variable unset, so it cannot fill the Hugging Face
cache while the running process looks elsewhere.

**Set the variable on both or neither, and expect a failed build to mean a failed deploy.** A
service that has the variable and no models does not fall back to downloading them — Docling
reads the directory it was told to — so the build step fails the build rather than ship that.
A service without the variable behaves as before: the models download on first use.

*Confirmed in the repository:* the command, the opt-in guard, and that the module is the one the
command names (`tests/eulen/test_nixpacks.py`); that the step requests exactly the two models
(`test_structural.py`); and, by hand on 2026-10-17 and not by a test, because it downloads 669 MB,
that the directory it fills lets a PDF parse with `HF_HUB_OFFLINE=1` and an empty Hugging Face
cache, and that an empty directory fails with `FileNotFoundError` rather than falling back.
*Confirmed only by the first
Railway build:* that `python` resolves in the build phase (Nixpacks documents its Python
provider as putting its virtualenv on `PATH`), that huggingface.co is reachable from the builder,
and the image size. *Seen on that build (2026-12-28):* `worker-long-running` logged `The structural
parser's models are loaded` and `The structural parser is warm`, the first with `models_prefetched`
`true` and `models_from` `/app/docling-models`. The models came from the build, which settles the
first two points. *Still to check:* the image size, and that a PDF ingests with `HF_HUB_OFFLINE=1`.

`worker-long-running` also loads the models when it boots, on a background thread
(`jobs.warm_up`) and into a child process that keeps them: the first upload does not wait for
them, and a failed load is a warning in the log (`The structural parser could not be warmed`)
rather than a worker that stops serving Deep Research and exports. The other workers do not
(~1.3 GB resident for work they never receive).
The `ingest` batch loads them too, but later: at the first document it has found it must read —
after an absent or empty manifest, and after every document skipped as unchanged (by the
manifest's digest or the computed one) — so an empty or fully incremental run needs neither the
network nor the memory. It tries at most three times in a run (`batch.MAX_WARM_UP_ATTEMPTS`) and
never stops the run: a failure is a warning, `ingest_warm_up_failures` in the run's report, and
the document builds the parser itself as before. A book whose pages are all scanned does not
touch the parser, so a run of those loads it for nothing once; that is the price of surfacing a
missing model before the first sanitise-and-probe rather than inside it.

**Uploads are read and drawn in child processes of `worker-long-running`** (`ingestion/apart.py`,
§32.147). Three stay, and read one file at a time: Docling with its models for PDFs, Docling for
Word files and slides, and one for workbooks (400 MB and 100 MB, from their first file on). Beside
them each PDF is sanitised, tried and drawn in processes that end with it, four at most at a time,
each a core and 200 to 450 MB on the files measured, so allow the service about 2.5 GB above the
models. `An upload could not be read` with `its reader stopped` in `ingestion_failure` is a file
that ended its reader, asked for more memory than it may have (4 GB, or 8 of the process with the
models), sent back more than an eighth of that, or held one page past half a minute. The person is
told it could not be read, no other job was touched, and there is nothing to do. A page past its
time also leaves `Timeout (0:00:30)!` and the lines of code it was in on standard error. Docling
reports its own want of memory as `conversion status failure`, as it does any other fault, and its
process stays. Where `ingestion_engine` is `docling` and the file a PDF whose reader stopped, the
process with the models ended, and the next PDF waits about nine seconds for a new one. If either
happens to one file after another, the service is short of memory.

**System packages, not only Python ones.** PDF export (§16.4) renders on
`worker-long-running` through WeasyPrint, which shapes text with Pango and HarfBuzz and needs
a font carrying Arabic. The image's Python is Nix's and does not see a library `apt` installs, so
`nixpacks.toml` takes the libraries from Nix (`nixLibs`: `glib`, `pango`, `harfbuzz`,
`fontconfig`), which Nixpacks puts on `LD_LIBRARY_PATH`, and only the fonts and `/etc/fonts` from
`apt` (`fonts-noto-core`, `fontconfig-config`). Never put Ubuntu's `/usr/lib/x86_64-linux-gnu` on
that path: Nix's Python would load Ubuntu's C library. Without the libraries the worker logs
`Export render failed` with `cannot load library 'libgobject-2.0-0'` and every PDF export ends
`failed` with the render-failed reason, and so does a DOCX or PPTX that holds a drawn chart, or a
DOCX that holds a formula, because WeasyPrint draws those pictures too. Every other export keeps
working. Production was found so on 2026-12-30: the libraries came from `apt`, and the suite, on a
runner's own Python, passed. CI's **Deployed image** job builds the image with Nixpacks and
renders English and Arabic in it (`tools/image_pdf_check.py`). *Still to check:* one PDF exported
on the first Railway deploy that carries this.

### Test assets: the two things `uv sync` does not bring

Two assets the suite needs are neither Python packages nor part of the image sync, and both are
now preconditions with one contract: a machine that lacks one **skips, saying what to fetch**,
and a build that lacks one **fails**, because a skip in the gate would quietly drop the proof
rather than report a broken environment. They are `require_docling_models`
(`tests/eulen/knowledge/ingestion/conftest.py`) and `require_arabic_font`
(`tests/eulen/workspace/conftest.py`); each asks the local machine — no test fixture downloads
anything, so a developer on a plane is told what is missing instead of waiting for a timeout.

**Docling's model weights** are the layout and table-structure checkpoints §32.12's parser reads
a PDF with. Nothing configures an artifacts path, so Docling resolves each one out of the Hugging
Face cache (`HF_HUB_CACHE`, which `HF_HOME` moves) and fetches it the first time a PDF is
converted — which is why an environment without them, or one behind an egress proxy that refuses
`huggingface.co`, fails *inside* a parse, naming `snapshot_download` rather than an artifact.
Fetch them once, on a machine that can reach the Hub:

```
uv run --frozen --group ingest hf download docling-project/docling-layout-heron
uv run --frozen --group ingest hf download docling-project/docling-models --revision v2.3.0
```

`hf` is `huggingface_hub`'s own client and writes into that cache, which is what a pipeline with
no `artifacts_path` reads. **Docling's own `docling-tools models download` is not the command for
this**: it downloads to a `local_dir` under `~/.cache/docling/models`, which only a pipeline
whose `artifacts_path` points there ever opens — so it would provision half a gigabyte that the
runtime this repository configures never looks at. The revision is pinned on the table-structure
repository because Docling pins it (`v2.3.0`); the layout repository is read at `main`, and the
precondition names whichever half is missing.

**CI fetches them in a step of its own, before `pytest`.** The step runs after
`uv sync --frozen --all-groups`, in both jobs that run the suite, and downloads into the runner's
default Hugging Face cache. Nothing keeps that cache between runs, so every run downloads the
weights again. Each repository is tried up to four times, with waits of six minutes in all, longer
than the 300-second window the Hub's rate limit counts in; after the last try the step fails and
names the repository.

**The Arabic font is a system package.** `fonts-noto-core` supplies `Noto Naskh Arabic` and
`Noto Sans`, the two faces `eulen/workspace/export/pdf_export.py`'s stylesheet names (and the
chart drawing and Mermaid configuration name with it, and which the diagram browser's image
installs for every picture). Pango still lays Arabic text out without such
a face, so the letters survive in the text layer and every other PDF assertion passes — the file
simply embeds a Latin face and the student is shown missing-glyph boxes, which is what the two
tests that read the embedded font names exist to catch. Install it locally the same way CI and
`nixpacks.toml` do: `apt-get install fonts-noto-core` on Debian and Ubuntu, or the distribution's
package of the same Noto faces elsewhere. CI installs it in the PDF-export step above, where a
missing package fails the build before the suite; a developer who skips it gets a named skip on
those two tests rather than an assertion about font names.

---

## 2. Health, readiness, and what each state means

| Probe | Meaning | Codes |
|---|---|---|
| `GET /health` | The process can serve a request at all | `200` always, while alive |
| `GET /health/ready` | Every **required** dependency is reachable; advisory ones are reported in the body without changing the code | `200` ready, `503` degraded |

Readiness distinguishes **"not configured"** from **"configured but failing"** (§25.5) —
the same four-state honesty §10.11 applies to retrieval, applied to infrastructure. In
production a *missing* dependency is impossible by then: `config/production.py` narrows
the required variables, so the process exits during settings construction rather than
starting beside a gap.

**A degraded instance should be taken out of rotation, not restarted.** The status code is
the signal a load balancer reads; a restart against an unreachable Postgres produces a
crash loop instead of a drained instance.

**The inference provider is advisory.** Its state is in the body — `failing` means the
catalogue probe did not answer — but it never produces a `503`. The provider is a third
party whose outage is absorbed by §20.1's queue (§20.5), and draining every replica that
can still read threads, settle charges and serve stored answers would turn one external
failure into an Eulen one. So do not read a `200` here as "the provider is healthy"; read
the `dependencies` object.

---

## 3. The recurring schedules

All of them are rows in one `due_work` table (§24.4, §32.8) — there is no cron anywhere.
The dispatcher seeds them at startup, which is a bootstrap *and* a self-heal: a row lost
to a job that exhausted its retries comes back on the next restart.

| Job | Interval | Seeded due | What it does |
|---|---|---|---|
| `refresh_disposable_domains` | 24h (configurable) | Immediately | §5.1's abuse signal list |
| `sweep_stripe_events` | Configured | Immediately | §19.2's webhook sweeper |
| `sweep_institutional_seats` | 15m | Immediately | §32.101: raises the seven-day `billing` notice before a seat ends, ends every seat whose `paid_through` has passed — §19.6's monthly fallback on the student's own card where they consented, were told by that notice, and the switch is on, otherwise §19.5's pause (`seat_lapsed`) — and sets a fallback that a late renewal made redundant to end at its period end. Logs `notified paused charged refused retrying fallbacks_ended` |
| `sweep_departed_plans` | 15m | Immediately | BLK-4: asks Stripe to end, at its period end, the card plan of every deleted account that is still on one Stripe has not confirmed will end. The account-deletion hook asks at the time; this catches a Stripe outage at that moment, a checkout completed after the deletion, a plan set to renew again, and accounts deleted before it existed. Every request is `cancel_at_period_end`, so it is one cancellation however often it is asked. Logs `Deleted accounts' plans set to end` with `ended_count`; a deployment with no Stripe key logs an `error` per plan it cannot end, and so does a plan Stripe refuses to end while it still runs (`Stripe refused to end a subscription that still runs`): end that one in Stripe by hand |
| `refresh_retractions` | Configured | Immediately | §32.40's retraction exclusion: reads the last seven days of Crossref's retraction feed, then re-checks the flags checked longest ago. It reads the whole feed, about ten minutes, on a new deployment and every seven days, and then the retracted works OpenAlex holds no abstract of, about 335 requests at one a second (§32.164); a second row, reference `refresh_retractions:whole`, says when that is next due, and deleting it makes the next run read everything again. Last, it asks Crossref for the titles of retracted works that have none yet (§32.167), until 45 minutes into the run |
| `deliver_outbound_events` | 30s | Immediately | §23.3's Track A outbox drain |
| `snapshot_health` | 15m | Immediately | §25.3's metrics + §23.2's health event |
| `roll_usage_windows` | 1h | Immediately | §4.5's usage rollups + §23.2's window summary |
| `generate_weekly_recaps` | Weekly | Next Monday 00:00 UTC | §17.3's recap sweep |
| `send_study_reminders` | 5m | At the next five-minute mark | §32.142: reminds each student at the time they chose, on a day they have not studied yet; a sweep missed for more than 15 minutes sends nothing late |
| `sweep_stalled_turns` | 1m | Immediately | §7.9's repair: closes, free, a turn whose worker went silent or never came, and starts what waited behind it |
| `sweep_exports` | 5m | In 5m | §16.4's recovery: redispatches an export left `pending` (never dispatched — no queue, a broker outage) past 2 minutes or `processing` (its worker died) past 20, fails one that has killed its worker 5 times with a reason, and marks a `ready` export past its `expires_at` as `expired` and removes its file. Logs `exports_redispatched` / `exports_failed` / `exports_expired`. Rows are kept; only the file goes |
| `sweep_reference_connections` | 6h | In 6h | §16.1/§4.6: removes (and, for Zotero, revokes at the vendor) the reference-manager connections of accounts that have been deleted — the account-deletion hook does this at the time; this catches accounts deleted before it existed and deletions whose hook failed |
| `sweep_stalled_ingestions` | 10m | In 10m | §7.7's repair: closes, as `failed` with reason `interrupted`, an attachment or Library upload left `pending`/`processing` past the action lease (2 h) by a worker that died mid-run, so a spinner never outlives the lease; the student retries by uploading the same file again |
| `sweep_superseded_chunks` | 24h (configurable) | In 24h | §10.3.6's retention: deletes superseded chunks past the horizon that **nothing names**: no answer or Writer document cites them, and no saved passage was taken from them |
| `read_stated_dois` | 24h | In 1h | §32.167: reads the DOIs printed in PDFs that were stored without them, from the stored file, with no engine, charge or outside request. Logs `files_read` and `files_waiting`, the second for files the bucket did not give or the run had no time for; they are the next run's. After the release that brings it, a run finds nothing |
| `sweep_holds` | 5m | Immediately | §18.5–§18.6. The name is from the holds it once returned; nothing is held now (§32.155). Releases an action a dead process stranded past `METERING_CONCURRENCY_LEASE_SECONDS` (2 h), charging nothing — its work re-attributed to Eulen — and lands every balance change still owed, such as a charge recorded while Redis was down. Logs `actions_released=N movements_applied=N` |
| `sweep_agent_runs` | 1m | Immediately | §12.3, §24.4: dispatches again, under a new deterministic job name, a Deep Research run or Council session that is not finished, has no live lease, is older than `AGENT_RUN_REDISPATCH_SECONDS` (120 s) and has no job of its latest dispatch still queued, running or waiting to retry. Covers a run nobody dispatched (a scheduled research task's, or a broker that was down at that moment) and one the queue gave up on. A scheduled task's occurrence with neither a `due_work` row nor a job in the queue gets a new row (§14.2), one that had begun only once no worker can still be on it (`METERING_CONCURRENCY_LEASE_SECONDS`, 2 h). It never ends a run: the executor the new job starts does that. Logs `redispatched=N`, occurrences included |
| `reconcile_cost_ledger` | 24h | Next 02:00 UTC | §25.2: the previous UTC day's `ledger_lines` against Tinybird's daily totals. A difference logs at `error` naming each field; an unreadable stream logs at `warning` as **unreconciled**, never as agreed |
| `watch_identity_provider` | 15m | Immediately | §5.2: fetches the identity provider's JWKS and raises (so ARQ records it and Sentry reports it) when the document is unreachable or unparseable, has no key the verifier accepts, has a key with no `kid` or a duplicated one, holds more than three keys, or carries any private member. Does nothing and says so when `IDENTITY_JWKS_URL` is unset. It does **not** run the provider's rotation — see the identity section |
| `sweep_expired_grants` | 15m | Immediately | §19.7: ends every plan staff gave free whose end date has passed, each account in its own transaction. The account returns to the seat it holds where its institution still pays for one (`seat_resumed`); otherwise it has Idle's access (`grant_expired`), paused on its seat where that seat's term has passed, so a renewal resumes it, and on Idle where it has none. Nothing it holds is touched and nobody is told. An account whose grant cannot be ended is skipped and logged (`Ending an expired grant failed`, with its `user_id`), every other account is still ended, and the job then fails; the next run tries that account again. It needs only the database, so it runs whether or not Stripe is configured |

**Every one schedules its own successor before it does any work.** The dispatcher deletes
a row once it has been enqueued, so a job that scheduled at the end would lose its schedule
entirely on a failure that exhausted ARQ's retries.

### Why the chunk sweep is seeded a day out

`sweep_superseded_chunks` is seeded a day out rather than at boot, and that is deliberate
rather than an oversight. Nothing is wrong while it has not run: a superseded chunk is
already unreachable from retrieval and its citation already resolves, so an unswept corpus
is merely larger than it needs to be. A fresh deployment has nothing superseded at all, so
a sweep at boot would be a table scan that could not find anything.

**What it will not delete, whatever the horizon is set to.** A superseded chunk that an
answer or a Writer document still cites, or that a saved passage was taken from. That is
the guarantee superseding exists to make, and the sweep is a consequence of it rather than
an exception to it. If disk is the concern, the lever is `CORPUS_RETENTION_DAYS`; there is
no lever that drops a chunk something names.

```sql
-- how much retired text is being retained, and how much of it something still names
SELECT count(*)                      AS retired,
       count(*) FILTER (WHERE named) AS named
FROM (SELECT EXISTS (SELECT 1 FROM message_citations c WHERE c.chunk_id = k.id)
          OR EXISTS (SELECT 1 FROM document_citations d WHERE d.source_chunk_id = k.id)
          OR EXISTS (SELECT 1 FROM library_items i WHERE i.source_chunk_id = k.id) AS named
        FROM corpus_chunks k
       WHERE k.superseded_at IS NOT NULL) retained;
```

A `retired` count that climbs while `named` stays near zero means the sweep is not
running — check `due_work` below. A `named` count that climbs steadily means some source
is churning under students' work, which is worth knowing: for an answer's, the log line
`Superseded chunks a released answer still cites` names the document each time.

### Checking a schedule

```sql
SELECT kind, reference, next_run_at, attempts, last_error, claimed_by
FROM due_work ORDER BY next_run_at;
```

A row with a rising `attempts` and a `last_error` is a job that cannot be *dispatched* —
Redis unreachable, usually. A row that is absent entirely is one whose job exhausted its
retries; restart the `scheduler` and it is re-seeded.

---

## 4. Monitored metrics, and what to do about each

`snapshot_health` computes §25.3's set every fifteen minutes, logs the whole snapshot at
`info`, and logs a breach at `error` — which Sentry's logging integration turns into an
event. There is no second alerting system, and production has no `SENTRY_DSN` yet (2026-12-28), so
until it is set a breach is only a line in the log.

| Metric | Threshold | What it means | First action |
|---|---|---|---|
| Citation verification failure rate | > 5% | Retrieval or prompt regression (§10.12) | Run `tools.retrieval_eval --tier 1`; compare against the gold set's own floors |
| Same, **per language** | > 5% on `ar` | An Arabic regression English numbers hide (§22.1) | Same, restricted to `--language ar` |
| Absorbed cost by `cause` | Rising | Eulen's own error rate rising (§18.9): `citation_regeneration`, `structured_retry` or `failed_action` | The cause names the subsystem; a rising `failed_action` is usually §5's provider incident — or, on `purpose = agent_task`, monitoring checks that cannot read their page (§14.3, §32.78): a restyled or blocking site, or one student's tasks pointed at a page that never reads, which the absorbed budget stops. A rise just after a deploy is research and Council work it interrupted, done again at Eulen's cost (§12.3) |
| Cost-ledger reconciliation | Any `error` | Tinybird lost appends, or a line was written outside the ledger (§25.2) | `tools.reconcile_invoice` for the month, then compare the day's `ledger_lines` with the stream by `purpose` |
| Spend fuse (`eulen.accounts.fuse`) | Half: `warning`; four-fifths and the ceiling: `error` | An account spending towards its daily ceiling (§18.11). A trip closes it until 00:00 UTC — the capabilities it serves degrade as if absent | Read the day's `ledger_lines` for the account by `purpose` and `cause`. Growth: raise `SPEND_CEILINGS_USD` for it. A loop or defect: fix it and let the day turn |
| Retrieval `error`-state share | > 10% | A source failing quietly (§10.11) | Check the capability-state distribution in the snapshot; `error` is never `empty` |
| Academic provider answer time | A provider's `academic_call_ms` drifting up | A vendor slowing before it fails (C4). The `Academic fan-out complete` line carries, per provider, `academic_call_ms` (the vendor's own answer time), `academic_wait_ms` (the time Eulen's pacer made it wait) and `academic_failures` (the exception class of each provider that failed — `ProviderRateLimitedError` is a vendor asking to be left alone, `ProviderRejectedError` a credential or identity fault). Every map is keyed `provider-language` (`openalex-en`, `openalex-ar`, `crossref-en`) — one key per call, since an Arabic question asks OpenAlex twice. `academic_paced_out` lists the calls Eulen's pacer refused. A provider absent from a map never reached that phase | Compare with the campaign's `latency` block (`eval/launch/free-stack-v2/heldout.json`). A rising `academic_wait_ms` with a flat `academic_call_ms` is Eulen's pacing, not the vendor |
| Enrichment | `academic_enrichment` maps each enrichment provider consulted this turn to `delivered` or `left_out`; `academic_dispositions` shows `abandoned` for one cancelled at the end of the grace | `left_out` is routine: the providers are best-effort and arrive in time on only 28–44 % of turns at the default grace. An **abandoned** disposition is Eulen's impatience, not a vendor failure, and never counts towards a provider's failure threshold. A sustained `failed` (not `abandoned`) for one provider is a vendor or credential problem; empty `RETRIEVAL_ENRICHMENT_PROVIDERS` or set `DISABLED_RETRIEVAL_PROVIDERS` to stop asking it | Nothing on its own |
| Retrieval attempts | `academic_attempts` names a source that needed more than one | A provider that retried inside its share (Semantic Scholar's `attempts = 3`); a sustained rise is the vendor shedding load, not Eulen's rate | Nothing on its own; fires only while Semantic Scholar is named as enrichment |
| Candidate language relabels | A sustained rise in `language_corrections` (e.g. `{"ar->en": n}`) | A provider's language labels getting worse (C4). `Candidate languages resolved from their own text` is logged once per ranking that corrected any, with the count of works whose label was corrected, by `declared->resolved`, out of `papers`, the works the answer carries (since 2026-12-31; before, `candidates`, every work found, so older counts are several times larger). Nothing is dropped for language; a relabel only changes the text-search configuration a work is chunked under | Nothing on its own. Compare `language_corrections` over `papers`, not the bare count, with the campaign's `language_check_failed` rate, and against its own past more than as an absolute: a ranking with nothing to correct logs no line, so that share leaves those papers out and overstates the overall rate; OpenAlex's `ar->en` is the known, expected one |
| Routing decision | `router_latency_ms`, `router_needs_retrieval`, `router_language_from_model` | The router's own behaviour (C4). `Routing classified` carries its latency, whether it asked for retrieval, the terms and phrases it produced, the language it reported and whether the model or the script measure supplied it | A `router_needs_retrieval` false rate far above the 18.5 % the held-out round measured, or a p50 far above ≈ 7 s, is the router changing — `FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §13.8 |
| Cached-vs-uncached ratio | Falling | A prefix-cache regression — a silent cost increase (§9.4) | Look for a prepended message; §32.32 requires auxiliary calls to append |
| Queue depth / in-flight | Rising | Capacity pressure (§20) | Re-run `tools.load_test`; the semaphore is `INFERENCE_MAX_CONCURRENCY` (400, founder 2026-11-07), beneath DeepSeek's documented 2,500 per account |
| OCR service (`The OCR service cannot be used`) | Any `error` | Scans fail and pictures are shown without their text | §"The OCR service cannot be used" |
| OCR routing rate / parse confidence | Moving together | The ingestion cost model drifting (§10.3.3) | Confidence falling with a flat routing rate is a parser regression, not a triage one |

**Two of these are reported differently from how §25.3 words them, and both differences are
honesty rather than convenience.** Ingestion *precision and recall* need labelled ground
truth, which a production corpus does not have — `quality.score_triage` publishes the real
ratio at gate time and what is live is the routing rate. Per-language *retrieval scores*
are `recall@k` and `nDCG@k` against the gold set, which only the Tier 1 harness computes;
the live counterpart is the citation-verification rate split by language.

**Memory follows the profile (§11.7), and three `info` log lines say how often** — none is a
threshold, none carries a fact's text, and none needs action on its own:
`Facts from another context withheld from a turn` (with `withheld_count` and `stored_count`)
is how often the filter bites; `Student context changed` (with `university_changed`,
`major_changed`) is a profile edit that really moved the student; and `Memory extraction
skipped; the student's context changed since the turn` / `Memory extraction dropped; the
student's context changed mid-call` are a post-turn job declining to file a fact under the
wrong context. A student who reports "it still talks about my old
programme" is a memory row whose `university_id`/`major_id` is null — read it in the
panel (`depends_on: general`); the student can tie it there, or delete it.

**The memory ceiling (§11.5, §32.77) has one more `info` line and one API error.** `Memory is
full of facts the student owns; nothing was learned` (`stored_count`, `limit`) is the
extraction judge declining because every stored fact is the student's own or one they
corrected — a student at 200 who wrote or edited them all. `409 memory_full` on
`POST /v1/memories` is the same student being refused; its `details` carry `limit` and
`stored`. Neither is an incident: the ceiling is the same on every plan, nothing is lost, and
the remedy is the student deleting an entry. A student who reports "it stopped remembering
new things" is this — count their entries in the panel. The ceiling is `PER_USER_CEILING` in
`eulen/memory/service.py`, a code constant rather than a setting: raising it is a decision
about ranking cost per turn, not a tuning knob.

---

## 5. Incident procedures

### The Track A outbox is backing up

Symptom: `outbound_events` with `status = 'pending'` and a rising `attempts`.

```sql
SELECT status, count(*), max(attempts), max(last_error)
FROM outbound_events GROUP BY status;
```

- `last_error = 'http_429'` or `'http_503'` — Track A is rate-limiting or has no secret
  configured yet (§23.2). Both are retried with bounded exponential backoff to a six-hour
  ceiling. **Do nothing**; the drain schedules an immediate successor whenever a batch
  fills, so a backlog clears at batch-per-second once the receiver recovers.
- `status = 'failed'` — Track A answered `400`. **This is terminal by contract** and means
  a sender-side bug: retrying the same body fails identically. Read the envelope, fix the
  producer, and requeue by inserting a *new* row — never by resetting the old one's status,
  because `event_id` is Track A's idempotency key and a redelivered id is a no-op there.
- Nothing at all is being attempted — check `TRACK_A_WEBHOOK_URL` and
  `TRACK_A_SHARED_SECRET`. Absent means the sender declines quietly and burns no attempts,
  which is the correct resting state before the secret is exchanged (§29.3).

**Track A's own nightly reconciliation is the backstop** (§23.4). It reads
`GET /internal/v1/events` and picks up anything the drain missed, so an outbox outage is a
delay rather than a loss.

### A write that recorded an outbound event fails on a Postgres timeout

Symptom: a registration, a plan change, a seat redemption or a scheduled rollup fails with
`canceling statement due to statement timeout`, or its connection is closed under it with
`terminating connection due to transaction timeout` or `terminating connection due to
idle-in-transaction timeout` in the Postgres log.

This is a guard working, not an outbox fault. `Outbox.record` bounds the rest of its
transaction to `RECORDING_TRANSACTION_BOUND` (300 seconds) with Postgres's own timeouts, set
`LOCAL` to that transaction (`transaction_timeout` from Postgres 17), and the **whole
transaction rolls back** — the state change and its event together, so nothing is
half-applied. It is what lets Track A's reconciliation trust a one-hour re-read (§23.4,
§32.64).

- The outbox is not slow; something *after* the `Outbox.record` call held the transaction
  open — a lock wait, or an outside call made while the session was open. Find the code path
  from the event's type, and record the event last, after the slow work.
- A retry is safe. The user repeats the action; a job is retried by the worker, and a
  natural-key event that was recorded before is a no-op (`ON CONFLICT DO NOTHING`).
- **Do not raise the bound to make the error go away.** It has to stay well below Track A's
  re-read (`aimware.reporting.reconciliation._EULEN_WINDOW_OVERLAP`, one hour). No test in
  either repository checks the two against each other, so a change to either one is checked
  against the other by hand. The bound is `eulen.accounts.events.outbox.RECORDING_TRANSACTION_BOUND`.

### The inference provider is failing

§20.5 handles this without intervention: a provider failure is an honest retryable error,
the reservation is released so **nothing is charged**, and the circuit breaker shifts
admission into a queued posture rather than failing every request individually. Load is
absorbed by queueing (§20.1), never by a hard failure.

What to check: `/health/ready` distinguishes an unconfigured provider from a failing one.
The provider is advisory, so a failing probe shows in the body and leaves the status code
`200` — the deployment stays in rotation, and the queue is what absorbs the outage.
If the breaker is open, students see §20.3's `queued` event — which carries no ETA and no
position, deliberately, so there is nothing for a client to render incorrectly.

### Redis is unreachable

- **Credit buckets** degrade to a Postgres re-read rather than granting unlimited usage
  (§4.4). Balances are mirrored on every settle, so the worst case is a slightly stale
  balance, never an unmetered turn.
- **New turns are refused** with §20.5's honest, retryable `provider_unavailable` and their
  reservation released: a turn runs on the interactive worker (§7.9), and a broker nothing
  can reach cannot hand it one. A turn already running keeps running — its Stop and
  heartbeat checks retry — and its answer is written to `messages` on completion, so a
  reader loses live streaming and not the answer. A turn whose worker went silent is closed
  free by `sweep_stalled_turns` once the broker is back.
- **Rate limiting** fails open: a request is served uncounted, with a warning in the log. That
  is the correct direction for an infrastructure control (§6.4) and is not a credit-metering
  bypass — metering is Postgres-backed. Three surfaces answer `503` until Redis is back:
  redeeming an activation key, whose limit is what stops guessing (§19.6), `GET /v1/plans`, and
  the signed internal reads (§23.4).
- **The dispatcher** cannot enqueue; rows are released with backoff and `last_error` set,
  so work retries rather than disappearing.
- **No process needs a restart.** The API starts without Redis and uses it once it answers. A
  worker waits it out, logging `Redis is not answering; the worker will poll again` every five
  seconds. An answer being written goes on to its end. Any other running job is stopped after about
  45 seconds without Redis, because another worker could start it too, and runs again when Redis is
  back. So does one that ended meanwhile, because its end could not be recorded; every job is safe
  to run again (§24.3).

### A scanned upload or book failed part-way

The pages already read are not lost and are not billed again. Every page the OCR service reads is
written to `ocr_page_results` as it completes, keyed by the digest of the exact image sent, and the
retry — a re-upload of the same bytes, or the next batch run — sends only the pages with no row.
What you will see in the logs is `ingestion_ocr_billed` (pages charged this run) beside
`ingestion_ocr_pages` (pages OCR read in all); on a clean resume the first is the smaller. Nothing
needs clearing by hand: rows go with their document (`lifecycle.purge`), a failed scope that never
became a document is swept after 14 days with the corpus retention sweep, and a row written under
a different engine, model, API version or `RESULT_MAPPING_VERSION` is ignored and pruned.

**A page render is the same story, one layer out.** A page image is stored before the row that would
name it exists (`corpus_page_images` references a document the write has not created yet), so an
upload or a book that fails after it had stored pages leaves objects that no row names. The daily
sweep deletes those once they are 14 days old. It never touches a render a live row names, because
a content address can be shared by two documents scanned from the same pages. A book that fails
while a provider call is in flight waits for it, so the spend is still filed
(`batch._PageStream.abandon`).

**Changing what the engine returns invalidates the checkpoint, on purpose.** If you edit
`AzureDocumentIntelligenceEngine._page`, the roles it reads, or the side-limit reduction, bump
`azure_ocr.RESULT_MAPPING_VERSION` in the same change; without the bump a book keeps the reading
the old code made. Moving to a new `ANALYSIS_MODEL` or `API_VERSION` needs nothing: both are in the
fingerprint.

### Ingestion closure — decisions and accepted limits (founders, 2026-10-12)

The ingestion closure (`fix/ingestion-closure`, merged to `main`) is closed as an implementation; these are the decisions and limits that
closed it, so none is rediscovered as a defect.

- **Original uploads are retained after a Library item is deleted** (§4.6). Deletion removes the
  item's text, vectors, citations, references, page renders and OCR checkpoint; the uploaded file
  stays in the bucket. *Superseded 2026-10-16 (founder):* a student's deletion now removes nothing
  at all — it hides the item and keeps the file and everything derived from it, so an identical
  re-upload restores it at no cost — and physical erasure is the operator procedure below
  ("A legitimate deletion request").
- **`pi-heif` and its bundled LGPL-3.0 libraries are accepted** (§28), since 2026-12-29 in every
  backend service's image. Reopen only if an image containing them is ever distributed outside
  Eulen's own infrastructure.
- **The GitHub Actions budget stays at $1** (it was $0 with *prevent further usage*, which turned
  the free storage allowance's exhaustion into failed uploads). Workflow artifacts are also stored in
  R2 (`.github/actions/r2-artifact`).
- **Recovery of a scanned page by Azure operation id is built and tested against stubs and the SDK's
  own source, not against the live service** — the key available on 2026-10-12 returned 401. It is
  a recovery hint with a safe failure: a lookup that finds nothing or errors re-reads the page. The
  durable per-page checkpoint, which is what makes a failed scan resume, does not depend on it. To
  verify it when a valid key is available: analyse one page, record `poller.details["operation_id"]`,
  then call `AzureDocumentIntelligenceEngine.recognise_stream` with a hook whose `resume` returns
  that id, and confirm no second submission is made and the page equals the first reading.
- **A worker that dies after Azure accepts a page and before its operation id is stored re-reads, and
  re-bills, that page.** At most `INGESTION_OCR_CONCURRENCY` (default 4) pages, about four cents at the
  layout model's list price, per such crash. Accepted.

### An institution's licence: provisioning, lapse, renewal, and the card fallback

Every operation is a signed request to `/internal/v1/admin` (`ADMIN_API_SECRET`):
`X-Eulen-Admin-Signature: t=<unix>,v1=<hex hmac-sha256>` over
`"<t>.<METHOD> <path>[?<raw query>]." + raw body` — the method and the exact target are signed
as well as the body, so a signature is good for one request only and cannot be replayed
against another institution (founder, 2026-10-22; `eulen/security/signed_requests.py`). The
account export and the announcement operations sign the same way. Every change names the
operator and the evidence they relied on, and is recorded in the institution's history
(`institution_events`); a GET signs its method, path and query over empty bytes. Institutional money
may arrive by invoice, transfer or cash, so **nothing lapses or renews on its own** — Stripe's
reports on the institution's invoice appear in the history for you to act on (§32.100, §32.101).

```
POST /internal/v1/admin/institutions                       # provision and mint the keys (returned once)
  {"name", "tier", "seats", "paid_through": "<ISO-8601 with offset>", "operator", "evidence",
   "institution_id"?: "<a new UUID>", "discount"?, "admin_user_id"?, "stripe_customer_id"?: "cus_…"}
GET  /internal/v1/admin/institutions/{id}                  # standing, seats, paid-through, full history
POST /internal/v1/admin/institutions/{id}/lapse            # {"operator", "evidence"}
POST /internal/v1/admin/institutions/{id}/renew            # {"paid_through", "operator", "evidence"}
PUT  /internal/v1/admin/institutions/{id}/admin            # {"email", "operator", "evidence"}
PUT  /internal/v1/admin/institutions/{id}/seats            # {"seats": <new total>, "operator", "evidence", "discount"?}
POST /internal/v1/admin/institutions/{id}/keys             # {"operator", "evidence", "event_id"?}
```

- **Choose the `institution_id` yourself when you provision, and keep it.** Left out, the id is
  only in the answer, and an answer can be lost. A repeat under the same id is a `422` and
  provisions nothing: read the institution by it, and replace its keys if they never reached you.
- **`paid_through` is the contract's term end** and applies to every seat. A redeemed seat stops
  at it — not when you lapse — and an unredeemed key stops being redeemable at it.
- **Lapse** when an institution has not paid: new redemptions stop at once; students already on
  a seat keep it until its `paid_through`. Repeating a lapse changes and records nothing.
- **Renew** when payment arrives, by any route: every seat is extended to the new date, a lapsed
  institution returns to `active`, and students whose seat had already ended are put back on it
  (`holders_resumed` in the response). A renewal can only extend the term; an earlier or past date
  is a `422`. Repeating the same renewal changes and records nothing.
- **Seven days before a seat ends**, its holder gets a `billing` notification saying their plan
  will pause, or — where the fallback applies — that their card will be charged the monthly price.
- **A student on a card of their own is never moved by any of this**, and cannot redeem a
  key while that plan is live (founder, 2026-10-23); once they cancel, the key works. A student
  on a fallback Eulen started can: the seat takes over and the fallback ends at its period end.
- **A fallback is ended at its period end, never refunded,** whenever it stops being needed:
  its seat is renewed past the month it is in, the student is covered by a plan or seat of
  their own, or they withdraw their consent.
- The `stripe_customer_id` is unique across institutions and may not be a student's: events for
  it are recorded against the institution and never reach a student's plan.
- **Add seats** when an institution writes in for more: `seats` is the pool's **new total**, not
  the number to add, so repeating the request adds nothing. The answer carries the new seats' keys,
  once; they end on the same date as the rest. `discount` is what the added seats were sold at
  (absent, the schedule's band for the new total), and the history keeps it beside their count. A
  smaller total, or an institution that has lapsed or whose term has ended, is a `422`: renew first.
- **Replace keys** when an institution has lost its list: every seat nobody has redeemed gets a new
  key, returned once, and **its old key stops working at once**, so ask whether some are already
  with students. If only one list was lost, or an answer with keys never reached you, send the
  `event_id` of the provisioning or addition it came from (in the history) and only those seats
  change. Students already on a seat are untouched, and no route takes a seat back from one.
- **Designate the institution's admin** by the address they sign in with, once they have an
  account: `404` when no account uses it, `409` when two do or it already administers another
  institution, and a repeat changes nothing. The role moves in one write, and the history row names
  both the account made the admin and the one it replaced, with their addresses. An admin named at
  provisioning appears the same way on the `provisioned` row. A deleted account keeps its address,
  so check `admin_deleted` / `previous_admin_deleted` (and the institution's own `admin_deleted`)
  before treating an address as someone who can sign in.
- **The institution's admin can download its student list** (`GET /v1/institution/usage/export`,
  a CSV of the usage page's rows). Every download writes an `institution_exports` row — the
  institution, the admin account, how many students the file named, and when — which is where to
  look when an institution asks who took a copy. An admin may download it
  `INSTITUTION_EXPORT_RATE_LIMIT_PER_HOUR` times an hour (default `30`); past that the route
  answers a bare `429` with `Retry-After`.

**The personal-card fallback is off** (`INSTITUTIONAL_CARD_FALLBACK_ENABLED`, default `false`).
While off, the consent route answers `billing_unavailable`, notices use the pause wording and
every seat that ends pauses. **Turning it on is the founder's decision** (§32.101), and only after
a Stripe test-mode run has shown, end to end: consent with a card saved through setup mode; a
seat ending with consent and a card (a monthly subscription, `seat_fallback`); a declined card and
an authentication-required card (`refused`, paused, nothing created); and a late renewal (the
fallback set to end at its period end). It needs no webhook event beyond those already handled —
`checkout.session.completed` (setup mode) and `customer.subscription.*` — and the monthly price
id for each tier (`STRIPE_PRICE_PLUS_MONTH`, `STRIPE_PRICE_PRO_MONTH`,
`STRIPE_PRICE_MAX_MONTH`); a tier with no monthly
price always pauses.

### Announcements: publishing and withdrawing one

An announcement is a short notice every account sees — a tip, or a change worth knowing — until the
student closes it; it shows in the app's announcement card (`eulen-frontend`
`docs/design/components/Announcement.md`). Closing it is stored per account, so it stays closed on
every device and in every session (D28). Publishing is a signed request to the same administrative
surface as above (`ADMIN_API_SECRET`), and every change names the operator and the evidence:

```
POST /internal/v1/admin/announcements                           # publish; 201 with its id
  {"title_en", "title_ar", "body_en"?, "body_ar"?, "operator", "evidence"}
GET  /internal/v1/admin/announcements                           # every one, newest first, withdrawn included
POST /internal/v1/admin/announcements/{id}/withdraw             # {"operator", "evidence"}
```

- **Both languages, always.** The title is required in English and Arabic (at most 120
  characters each); the description is optional, at most 300, and in both or neither. The Arabic
  must be Arabic, different from the English, and neither may use an exclamation mark
  (`EULEN_VOICE.md` §4.4); a `422` says which. Write the copy to `EULEN_VOICE.md`: no internal
  disclosure, no demographic address, Arabic-Indic digits in the Arabic.
- **Publishing is not idempotent**: each request is a new notice. If you cannot tell whether one
  landed, list before sending it again.
- **There is no edit.** A notice's words never change under its id, so a student who closed it is
  never shown different words in its place. To correct one, withdraw it and publish the new
  words: the new notice is shown to everyone, including those who closed the old one.
- **Withdrawing** stops it showing at once, for everyone. It cannot be undone; publish again
  instead. Repeating a withdrawal changes and records nothing (`"changed": false`).
- **Every published, unwithdrawn notice shows to every account**, newest first. Keep the live set
  short: the app shows one at a time.
- A student's dismissals are in their account export (`announcement_dismissals`) and are deleted
  when they delete their account.

### Profile pictures and presence (§16.6)

A student's picture and presence are shown only to the people who share a live study group with
them. What an operator may need to know:

- **Settings** (all optional, defaults shown): `PICTURE_MAX_BYTES=10000000`,
  `PICTURE_UPLOAD_RATE_LIMIT_PER_HOUR=30`, `PRESENCE_AWAY_AFTER_SECONDS=600`,
  `PROVIDER_PICTURE_FETCH_TIMEOUT_SECONDS=10`, and `PROVIDER_PICTURE_HOSTS` — the image hosts an
  identity provider's picture may be fetched from (`["googleusercontent.com", "fbcdn.net",
  "fbsbx.com", "twimg.com"]`, each admitting its subdomains). If a provider moves its pictures to a
  new host, new sign-ins' pictures are refused and logged as `A provider's picture could not be
  used`; add the host here rather than loosening anything else.
- **The provider's picture is fetched by the `post_turn` worker** (`ingest_provider_picture`). With
  that worker down, a new student keeps their initials until it is back; the job is retried while
  the failure may pass (`Retry` after 60 s).
- **Storage:** pictures live under `pic/<picture id>/<96|192|384>` in the bucket, one row per
  picture in `profile_pictures`. An object whose row is gone is unreferenced and safe to delete. A
  deleted account's pictures are deleted with it.
- **Memory:** each API process decodes one picture at a time; a decode holds up to about 240 MB
  (a WebP at the 16-megapixel limit), far less for a photograph. A second upload waits for the
  first, so a burst of uploads is slower, never larger.
- **Presence lives in Redis** under `eulen:presence:` (leases, activity, the last shown state, the
  mode mirror, the `due` set and one `inbox:<user>` stream per viewer); every key expires. A Redis
  flush shows everyone offline until their open sessions renew (within 45 s) and can never show a
  student who chose to appear offline: a renewing session refills the mode from
  `users.presence_mode`, the record of each student's choice. Joining or leaving a study group, and
  a plan change, refresh the affected students' open streams (`presence_refresh`).
- **"I appear offline but I'm here":** check the student's mode (`users.presence_mode`), that their
  client holds `GET /v1/presence/stream` open, and that the API processes' sweep is running (a
  `Presence sweep failed` warning means Redis is unreachable).

### Publishing a new version of the Terms or the Privacy Policy

The two texts share one version, the date they print. `accounts.consent.VERSION` and the site's
`DAY_IN_FORCE` (`site/src/legal-days.ts`) hold it. On the day new texts come into force, release the
site with them first and this backend, with the new date, straight after. Every account is then asked to accept
(`consent.reason` is `outdated`) and can change nothing until it has. Its scheduled tasks, queued
messages, weekly recaps and study reminders wait for the same answer (§5.7), so expect fewer of them
until people have come back. Consents to earlier versions stay in `consents`.

### 8 February 2027: web search on by default

From the texts of 2027-02-08, Eulen searches the web unless the person turns it off (§32.160). Moving
`VERSION` is the whole change here: the default follows the version each account accepted, so nobody
has it by the date, by a deploy or by the notice.

**Before the notice goes**, in this order, each live before the next:

1. The column: the first release of 0116 (§8), on every service.
2. The code: its second release, on every service. Only from here is turning web search off recorded
   as a choice as it is made. Of the accounts that turned it off earlier, 0116 marked those that had
   searched the web; the others read as never having chosen (§32.160). What was then checked
   is under "Once the second release ran", below.
3. The app's release with "Keep it off" (`eulen-frontend` #168): in Settings, and in the consent step
   with the line that says what accepting does. It shows both where `GET /v1/me` gives
   `web_search_on_from`. The notice names the button in Settings. Check it with an account whose web
   search was never set: `web_search_on_from` is `2027-02-08`, and null after the button is used.
4. The site's new texts, readable at the four addresses the notice gives, beside the texts in force.
5. The notice (`python -m eulen.retention.notices`, below). The last moment an email can go is 9
   January 2027, 00:00 in Amman (8 January, 21:00 UTC); after it the command refuses.

**`WEB_SEARCH_FALLBACK_API_KEY` must not be set in production**, before the day or after it, unless
the founders first decide on it with terms that rule training out: that provider's terms let it train
on what it is sent, and the Privacy Policy says otherwise (§32.11). Check that `api` and the workers
do not have it.

**Once the second release ran**, on every service:

- *Accounts erased between the two releases.* The first release's code empties an erased account's
  row without knowing the new column, so the mark could stay. Checked in production after the release
  of 2026-12-31: 0 rows, so this was not needed:

  ```sql
  UPDATE users SET web_search_chosen = false
  WHERE web_search_chosen AND email = id::text || '@erased.invalid';
  ```

  From this release on, an erasure clears the column itself.
- *What is lost, and accepted.* A person who turned web search on and off again on the first release's
  code, without 0116 having marked them, reads as never having chosen. The most there can be is
  whoever did both between the two deploys, whose merges were 1 h 09 min apart (§32.160).

**People who join after 8 January 2027 get no email** (decided by a founder, 2026-12-31). Until the
cutoff, runs of the command a few days apart email whoever has joined since. Whoever joins after it
sees the line in Settings, with the day and "Keep it off", before the day, and on it the consent step,
which says what accepting does and has the same button. They accept the new Terms before web search
turns on for them.

**On the day, not before 00:00 in Amman:**

1. Release the site with 2027-02-08 as its version in force. Check that `/terms`, `/privacy`,
   `/ar/terms` and `/ar/privacy` show that date and say that the web is searched unless the person
   turns that off.
2. Straight after, move `VERSION` in `eulen/accounts/consent.py` to `date(2027, 2, 8)`, and nothing
   else, and deploy every service. `WEB_SEARCH_DEFAULT_VERSION` is that date already and does not move.
   From 00:00 in Amman until this runs, `web_search_on_from` is null and Settings shows no line: the
   day has come and the texts have not. If the release is late, it stays so and nothing false is said.
3. **Check it** with an account of your own whose web search was never set. `GET /v1/me` answers
   `consent.version` `2027-02-08`, `consent.reason` `outdated`, `web_search_enabled` `false` and
   `web_search_on_from` `2027-02-08`. Accept in the app: `web_search_enabled` is then `true`,
   `web_search_on_from` null, and the switch in Settings shows it on. With a second such account, use
   "Keep it off" in the consent step and then accept: `web_search_enabled` is still `false`, as it is
   for an account that turned it off beforehand.
4. **Watch who has it by default**, and how much is searched and spent (`retrieval_events`, source
   `web_search`):

   ```sql
   SELECT count(*) FROM users u
   WHERE NOT u.web_search_chosen AND NOT u.web_search_enabled AND u.deleted_at IS NULL
     AND EXISTS (SELECT 1 FROM consents c WHERE c.user_id = u.id AND c.version >= '2027-02-08');
   ```

**To undo it**, on the day or after it. No row changes in any of these, and nobody's own choice does.

- *Stop asking.* Release the site with 2026-12-26 in force again, then move `VERSION` back to
  `date(2026, 12, 26)` in a new commit and deploy every service. Nobody else gets the default. Whoever
  accepted meanwhile keeps it: they agreed to those texts. **Leave `WEB_SEARCH_DEFAULT_VERSION` where
  it is.** Its day has begun, so `web_search_on_from` is null for everyone and no day is announced; a
  later date put there would be shown to people as the day web search turns on.
- *Take the default from those who accepted, too.* In the same commit, end `is_on`
  (`eulen/accounts/web_search.py`) with `return False` in place of the comparison, and change its tests
  with it. Web search is then on only for whoever turned it on. Never do this while `VERSION` is
  2027-02-08: the consent step would go on saying that accepting turns web search on.
- *Try again on another day.* Only once the new texts, their date and the notice are decided: set
  `WEB_SEARCH_DEFAULT_VERSION` to that date then, and follow this section again.
- *Stop every web search at once*, whoever chose it included: set `DISABLED_RETRIEVAL_PROVIDERS` to
  `["deepseek","brave","tavily"]` (added to whatever it holds) on `api` and every worker, and redeploy
  them. It does not touch the chat model, which is configured apart. **`GET /v1/me` does not
  change**: `web_search_enabled` still says what each person chose or accepted, and
  `web_search_on_from` the day, because both are about permission and not about whether search works. So
  Settings can show web search on while nothing is searched, and answers then come without it. Set it
  back to what it held to resume. If it is to last, step back as above as well.

### The billing portal's settings

Set in the Stripe Dashboard, under Settings, Billing, Customer portal. They hold for every account.
While Dodo Payments is the processor in use ("Changing the payment processor", below) the portal is
Dodo's own and always opens whole, so none of these settings applies.

- **Cancel subscriptions: on, at the end of the period.** An account that has not accepted the texts
  in force is sent straight to its plan's cancellation, with the rest of the portal hidden. With this
  off, Stripe refuses that page and `POST /v1/billing/portal` answers `billing_unavailable`.
- **Invoice history and updating payment methods: on.** Somebody whose payment failed settles it there,
  an account that has not accepted the texts included.
- **Change quantities: off.** A plan is one per person.
- **Switch plans: on while the app has no other way to change a plan (§19.2).** The cost: an account
  in that state whose plan is already set to end, or is owed for, gets the whole portal, for its
  invoices, and could raise the plan there once it is renewed or paid. Only turning this off, for
  everyone, prevents it.

### Removing a reported picture, and suspending an account's pictures

A reported profile picture is taken down on the same signed administrative surface
(`ADMIN_API_SECRET`). Every change names the operator and the evidence, and is recorded in
`picture_moderations`:

```
GET  /internal/v1/admin/accounts/{user_id}/picture              # what it holds, its suspension, every act
POST /internal/v1/admin/accounts/{user_id}/picture/remove       # {"operator", "evidence"}
POST /internal/v1/admin/accounts/{user_id}/picture/suspend      # {"operator", "evidence"}
POST /internal/v1/admin/accounts/{user_id}/picture/restore      # {"operator", "evidence"}
```

1. **Remove** takes away both the upload and the identity provider's picture and deletes their
   objects under `pic/`. The account shows initials straight away: everyone who may see it is told
   on their open stream, and the removed picture's address answers `not_found` from then on, to
   copies a browser kept as well (it revalidates every time). The same provider picture is not
   fetched again at the next sign-in.
2. **Suspend** as well if the student should not simply upload another. Uploads are then refused
   with "Changing your picture is turned off for this account" in their language, and no picture
   is taken from their provider. A suspension removes nothing by itself, so remove first. The
   student can still remove their own picture.
3. **Restore** lifts the suspension and nothing else.

Each act is idempotent: repeated, it answers `"changed": false` and records nothing, so if you
cannot tell whether a request landed, send it again. An unknown or deleted account is `404`. The
record and the suspension are in the student's account export, and are deleted with the account.

### Suspending or closing an account for a breach

The Terms (15.2) allow it for a serious or repeated breach, for money owed, or where the law asks for
it. They also promise the person a reason, and a reasonable time to put it right first, unless it
cannot be put right or waiting would harm someone, harm Eulen or break the law.

1. **Write to the person first**, from `support@eulen.ai`, unless one of those exceptions holds: what
   is wrong, what would put it right, and by when. Keep that message: it is the evidence.
2. **Shut the account out**, signed as the picture routes above are:

   ```
   POST /internal/v1/admin/accounts/<user id>/standing/suspend
   {"operator": "you@aimware", "evidence": "ticket T-1207",
    "reason": {"en": "…", "ar": "…"}}
   ```

   `/close` takes the same body. Use it when the account should not come back. **The person reads
   `reason` word for word**, in their own language, and never sees `evidence`. Name no other person in
   it. A closed account's plan stops renewing within a quarter of an hour, and reopening does not
   start it again. A suspended account's plan goes on, and the person can
   still pay for it or cancel it in the billing portal.
3. **Check `emailed`** in the answer. If it is `false`, the account is shut out but the person has not
   been told. Send the same request again: it only retries the email. **To correct the reason**,
   send it with the new one: it is accepted while no email can have gone. Otherwise it is `409`, and
   says whether the person was given the first reason or nobody knows. If nobody knows, send the first
   one again until `emailed` is `true`. To change a reason the person has, reopen the account and shut
   it out again.
4. **When they write back**, a person looks again (15.5), if possible not the one who decided. To undo
   it, `POST …/standing/reopen` with `operator` and `evidence`. The person is told by email.

`GET …/standing` shows how the account stands and every act on it. An unknown or deleted account is
`404`; suspending a closed one is `409`. **An account of someone under 18 is closed** (Privacy Policy),
and erased on request like any other. Shutting an account out erases nothing, and does not stop the
same person signing up with another address.

### Giving an account a plan free, and stopping a card plan's renewal

The founders' rules of 2026-12-28 (architecture §19.7). Staff do both from the staff console (§1,
"The staff console"), which calls the routes below with the signed-in staff member as `operator`,
whatever the request said. They are on the same signed administrative surface
(`ADMIN_API_SECRET`) as the picture and standing routes above, and can be called by hand the same
way:

```
GET  /internal/v1/admin/accounts?email=<address>                # accounts with exactly this address
GET  /internal/v1/admin/accounts/{user_id}                      # the account, its plan, usage and history
POST /internal/v1/admin/accounts/{user_id}/plan/grant           # {"tier", "expires_at", "operator", "evidence"}
POST /internal/v1/admin/accounts/{user_id}/plan/grant/revoke    # {"operator", "evidence"}
POST /internal/v1/admin/accounts/{user_id}/plan/renewal/stop    # {"operator", "evidence"}
GET  /internal/v1/admin/institutions                            # every institution, newest first
```

1. **Find the account.** The lookup matches the whole address, whatever its case, and lists every
   account that has it, deleted ones included (`deleted_at`). Read the account before acting:
   `plan.payer` says who pays for the plan now (`card`, `institution`, `grant` or `none`).
2. **Grant** `plus`, `pro` or `max`. `expires_at` is always stated: an instant with an offset, or
   `null` for a grant that lasts until someone revokes it. `evidence` is the reason on record. The
   account has exactly the paid plan's features and limits at once, and nothing is charged. Nobody
   is emailed, so tell the person yourself.
3. **A grant is refused while anybody pays for the account's plan**, and the answer's `detail` says
   which (`code`) and what to do (`message`):

   | `code` | Status | What it means |
   |---|---|---|
   | `card_plan_in_force` | 409 | The person pays by card: paid, being retried, or already set to end. Stop the renewal (step 5) and grant once the plan has ended, or have them cancel it |
   | `seat_in_force` | 409 | The account is on a seat its institution still pays for. Grant once the seat's term has ended |
   | `stripe_subscription_live` | 409 | Stripe still runs a subscription for the account's customer that Eulen does not show as its plan; the message names it. Look at it in Stripe: cancel it if it should not exist, and grant again |
   | `stripe_unavailable` | 503 | Stripe could not be asked, or this deployment has no Stripe key and the account has a Stripe customer. Nothing was granted. Send it again |
   | `account_not_found` | 404 | No such account, or the person deleted it. A deleted account can be read and never changed |

   An account that never had a Stripe customer is granted without Stripe being asked.
4. **Change or end a grant.** A new grant replaces the open one, which is recorded as replaced by
   you. **Revoke** ends it at once: the account returns to the seat it holds, where its institution
   still pays for one, and otherwise has Idle's access. An account whose seat's term has passed
   reads `paused` at the seat's plan, not `idle`: it is waiting for its institution's renewal,
   which resumes it, as it would have without the grant. Nothing the account holds is deleted. A
   grant with an end date ends the same way, by itself, within a quarter of an hour of it. A grant also ends when the person buys
   a plan or redeems an institution's key, which replaces it, and when they delete the account.
5. **Stop a card plan's renewal.** Stripe ends the plan when its paid period does: the person keeps
   what they paid for and nothing is refunded. `changed: true` means Stripe answered and the request
   is recorded under `renewal_stops`. `plan.ends_at_period_end` turns true a moment later, when
   Stripe's own event arrives. `503 stripe_unavailable` means Stripe did not confirm: nothing was
   recorded and the plan still renews, so send it again. `409 no_card_plan` means there is no card
   plan to stop. **A plan an institution pays for is not ended from an account**: its term is
   changed on the institution (above). To refund, use Stripe.

Every act can be sent again: one that finds nothing to do answers `"changed": false` and records
nothing. The grants and the renewal stops are in the account's export and go when it is erased.

**If an account reads `paused` on a seat its institution has since renewed.** A grant that ends
over a seat whose term has passed, in the same instant the institution's renewal is being recorded,
can leave the holder paused on a seat that is paid for again: each read the other's work a moment
too early. Nothing is charged and nothing is lost. Grant the account any plan and revoke the grant
at once: ending a grant puts the account back on a seat that is paid for (step 4). The institution
does not need to be renewed again, to a later date or at all.

### Changing the payment processor

Stripe and Dodo Payments are both supported and a deployment uses one, named by `BILLING_PROVIDER`
(`stripe`, the default, or `dodo`; architecture §19.1, §32.165). Only the processor in use is built:
the other's webhook path answers `404` and its variables are used for nothing, so both sets stay
configured and the switch is one value. **Every service reads the setting and refuses to start
without the secrets of the processor it names** (§6), so the variables go on every service that
holds the Stripe pair today, and all of them are redeployed together.

**Setting up Dodo Payments, once.** Sell Eulen from a Dodo Payments business that sells nothing
else: a person's Dodo customer is found by email address on a product's payment link, and a
customer of another product would not be on file here to be told apart (§32.165).

1. **Products.** One per plan and interval, and one for overage credits. Each plan product is a
   subscription priced in US dollars at exactly the plan's configured price (§32.107), billed every
   1 month or every 1 year, with a **subscription period far longer than the billing interval**
   (Dodo's documentation recommends 20 years: a period equal to the interval ends the subscription
   after one payment). No discount on the product, no trial, purchasing-power parity off, and one
   price for every country and currency. The overage product is a one-time price in US dollars. A product set
   up otherwise is not sold: `GET /v1/plans` leaves it out and an error names what is wrong with it.
   **A product a variable names is never archived.** Dodo's documentation does not say whether an
   archived product is still returned when read (§32.165): if it is, its plan stays listed and
   every attempt to buy it answers `billing_unavailable`. To withdraw a plan, unset its variable.
2. **Variables.** `DODO_PRODUCT_PLUS_MONTH`, `DODO_PRODUCT_PLUS_YEAR`, `DODO_PRODUCT_PRO_MONTH`,
   `DODO_PRODUCT_PRO_YEAR`, `DODO_PRODUCT_MAX_MONTH`, `DODO_PRODUCT_MAX_YEAR` and
   `DODO_PRODUCT_OVERAGE_CREDITS` take the product ids. `DODO_PAYMENTS_API_KEY` is the API key,
   and `DODO_PAYMENTS_ENVIRONMENT` is `live_mode` (the default) or `test_mode`, matching the key.
   **In `test_mode` Dodo's test cards buy real plans and credits here**, so it is set on a
   deployment with real accounts only for step 5, and set back before the first live sale.
   `DODO_PAYMENTS_METADATA_SECRETS` is a secret of Eulen's own making (`openssl rand -base64 48`;
   at least 32 characters, with no space around the `|` where there are two, and no service
   starts on a shorter or an empty entry or on such a space, whichever processor is in use):
   it signs the account on every checkout, and a payment without that signature moves nobody's
   plan (§32.165). The return pages are the same three `BILLING_*_URL` variables as Stripe's.
3. **The webhook.** In Dodo's dashboard add the endpoint `https://<the API's domain>/webhooks/dodo`
   with every `subscription.*` event, `payment.succeeded`, `refund.succeeded` and every `dispute.*`
   event, and put its signing secret in `DODO_PAYMENTS_WEBHOOK_KEY`. Any other event sent is stored
   and acknowledged.
4. **Subscription settings.** With Dodo's grace period on, a subscription whose renewal fails is
   `past_due` and keeps its plan while Dodo retries; without it, or once the retries end, it is
   `on_hold` and the plan pauses (§19.5). Either is supported.
5. **A test-mode run before the first live sale** (§32.165 lists what Dodo's documentation does not
   state): a plan bought and its event applied; a plan cancelled from the portal and the event that
   reports it; a failed renewal and its recovery; an overage purchase granted once Dodo posts its
   fee; a refund; a dispute, for the form its amount takes; that the plan's subscription
   carries the checkout's metadata and an id beginning `sub_`; and what reading an archived test
   product answers (`404` or `410` is expected; record it in §32.165 if it is anything else).
6. **An overage purchase whose fee Dodo has not posted in two days** (interchange-plus pricing
   posts it only at settlement) is logged at error as having exhausted its recovery budget, with
   its `stripe_event_id`, and nothing was granted. Once the payment shows its fee in Dodo's
   dashboard, clear the mark and the next sweep (`sweep_stripe_events`) applies the event:
   `UPDATE stripe_events SET exhausted_at = NULL, recovery_attempts = 0, next_attempt_at = NULL WHERE stripe_event_id = '<the id logged>' AND processed_at IS NULL;`
   A payment whose fee never appears (Dodo's SDK names a fee in another currency than the
   settlement's) is refunded in Dodo's dashboard: nothing grants credits for a fee that is unknown.
7. **A subscription paid late, after its account moved to other cover** (another plan, a seat or
   a granted plan), is ignored and is not looked at again (§32.165), though Dodo goes on charging
   it. The sign is a log line with the account's `user_id` saying a subscription event was
   ignored: a warning that it "names a subscription this account is not on", or a line at
   info that the account is on an institutional seat or a granted plan. Cancel that
   subscription in Dodo's dashboard and refund what it charged. If the person wants it and not
   the other cover, they buy again once the other has ended.

**Before changing the processor on a deployment that has paying customers.** The ids on file are
those of the processor that wrote them, and the other does not know them. After the change the
previous processor's webhooks are not received and nothing Eulen does reaches it: a staff stop, a
deleted account's end of plan and a refund's clawback all go to the processor in use. A plan the
previous processor still charges stays on file as it was, whatever happens to it there.

1. **Count the plans the processor in use still charges, or may charge again:**
   `SELECT status, count(*) FROM subscriptions WHERE stripe_subscription_id IS NOT NULL AND status IN ('active', 'past_due', 'paused') GROUP BY status;`
   A paused row is a plan that ended or one whose renewal failed; under Dodo Payments the second
   (`on_hold`) is charged again if its card is updated, so those are cancelled there too.
2. **If there are any, end each at the processor** (set to cancel at its period end, in its
   dashboard or by "Stop a card plan's renewal" above) **and change the processor only after the
   last period has ended** and its event has been applied. Each person then buys again under the
   new processor when they choose to. Changing earlier leaves those accounts on their plan with
   nothing to end it, while the previous processor goes on charging them until it is told to stop
   there.
3. **Refunds and disputes of purchases the previous processor took** arrive at its dashboard only.
   Overage credits they should take back are adjusted by hand.

**The change.** Set `BILLING_PROVIDER` on every service and redeploy them together. Then check:
`GET /v1/plans` lists every plan with its price; the previous processor's webhook path answers
`404` and the new one's answers `400` to an unsigned request; and a purchase in the app completes
and moves the plan. Disable the previous processor's webhook endpoint in its dashboard, or it
reports the `404`s as a failing endpoint. An account whose customer id is the previous processor's
is opened a checkout as a new customer; its portal answers `billing_unavailable` until it buys.

**While Dodo Payments is in use** the seat's personal-card fallback is not offered whatever
`INSTITUTIONAL_CARD_FALLBACK_ENABLED` says, the portal opens whole rather than at a cancellation,
and an institution's invoice events are not recorded (§32.165).

**Changing back** is the same procedure with the two processors exchanged. No migration runs in
either direction.

### Telling every account about a change

The Terms promise an email at least 30 days before a new price (7.1), a material change to Eulen or to
a plan (14.2), Eulen stopping (15.3) or new Terms (17.1).

1. **Write the notice** as a JSON file and have it reviewed. `python -m eulen.retention.notices --help`
   and the module's first lines show its shape. The words say *what* changes. The command adds when it
   applies and what a person can do about it. Choose `effective_on` a few days beyond the 30, so a run
   that stops can still be finished.
2. **Dry run**, in the `api` service's environment. It counts the accounts by language and prints the
   email in both. Nothing is written or sent:

   ```
   python -m eulen.retention.notices --operator you@aimware --evidence "decision 12" --notice terms.json
   ```

3. **Check the mail provider's daily and monthly allowance** covers the count.
4. **Send**: the same command with `--send`. It sends one email at a time.
5. **Read the answer.** `complete: true` and exit `0` mean that the mail provider accepted an email
   for every account there was when the run ended. `left` counts those still to be told. Otherwise:
   - `stopped`: the provider was down, out of allowance or refusing. Fix that and run the same command
     again. It continues, and emails nobody twice. **Do it within a day**, so that an attempt whose
     answer was lost can still be repeated safely.
   - `refused`: the provider would not take these accounts' addresses, and nothing went. Another run
     tries them again, after everybody else.
   - `uncertain`: an earlier attempt's answer was lost, so nobody knows whether it went. Look in the
     provider's log, and write to them by hand if it did not. Either way, record them (step 7).
6. **Check the provider's log for bounces and suppressions**, a few hours later. Accepted is not
   delivered: an address that bounced, or that the provider suppresses, counts as told here. Reach
   those people another way.
7. **Record whoever you wrote to by hand**, and whoever the provider's log shows was sent it, or they
   stay in `left`. Give the proof as the evidence;
   without `--record` it only says who would be recorded:

   ```
   python -m eulen.retention.notices --operator you@aimware --evidence "sent by hand on 3 March, ticket T-1301" --notice terms.json --told <account> --told <account> --record
   ```

   `not_recorded` (and exit `1`) names accounts already told, never tried, or no longer told.
8. **Run it again for whoever has joined since**, a few days apart and for the last time just before
   the 30-day cutoff. After it the command refuses.

**People who join in the last 30 days are not told by the command.** For the texts of 2027-02-08 a
founder decided on 2026-12-31 that they get no email; what they see instead is above, "8 February
2027". That decision is for those texts: before the notice of any other change, a founder decides what
they are owed (being shown the change as they sign up, or keeping the old price or Terms until they
have had 30 days).

**A mistake cannot be recalled.** Send a correction as a new notice with a new `key`.

**A new price also has to be applied, and nothing here does that.** The backend never changes what an
existing subscriber pays: they stay on the price they signed up at. And it recognizes one price id for
each plan and interval (`STRIPE_PRICE_*`), so replacing an id while people are still on the old one
makes their subscription events fail as a price this deployment does not know. Moving subscribers at
their next renewal has to be built before the first price change.

### A legitimate deletion request (takedown, unlawful content, a verified request)

User content is retained indefinitely (§4.17) and a student's own delete only hides an item (§4.6,
§16.1). When content genuinely has to stop existing — a copyright takedown, unlawful material, a
request the founders have agreed to honour — an operator erases it. There is no API route for this,
deliberately: the decision is a person's.

1. **Identify what to erase.** By Library item id, or — for a takedown, which is about content —
   by the uploaded file's SHA-256 (`library_items.sha256`), which reaches every account's copy.
2. **Run it** with the production environment (database and object-storage credentials):

   ```
   python -m eulen.workspace.erase --operator you@aimware --reason "Ticket T-1042" --item <uuid> [--item <uuid> ...]
   python -m eulen.workspace.erase --operator you@aimware --reason "Takedown T-1042" --digest <sha256>
   ```

   Both `--operator` and `--reason` are required; every erased item is logged with them
   (`Library item erased`), and the run ends with one `Erasure finished` summary.
3. **Read the summary.** The exit code is `0` only when every named item was found and every
   released object was deleted.
   - `items_not_found` — an id that matched nothing (already erased, or mistyped). Nothing was done.
   - `objects_kept` — the file is also attached to a chat message. The Library copies are gone; the
     message and its attachment are retained under §7.4, and removing them is a separate decision.
   - `objects_waiting` — how many page images were written in the last 14 days. Someone else may be
     reading in the same file, so the daily sweep deletes them once that has passed. Nothing to do.
   - `objects_failed` — the rows are gone but the store refused the delete. Delete those keys from
     the bucket by hand, then re-run; a re-run reports the erased items as not found and is safe.

Each item is its own transaction, and the objects it released are deleted once that commits and
before the next item, so an interrupted run leaves no row naming a deleted object and no object of an
item it had finished. A student's bookmark of an erased document goes with it.

### A good paper is left out because it carries a wrong identifier

A retraction excludes every paper that is linked to it by an identifier (§32.40), and a row keeps
every identifier its paper was ever given. Where a provider once gave a good paper an identifier that
a retracted paper also has, the good paper stays out until that identifier is removed from its row.
One identifier that more than 20 rows share, such as a placeholder `mag:0`, also leaves out every
paper that carries it; the warning "Some identifiers name too many works to follow" names it.

1. **See the rows that hold it.** Written as `scheme:value`, a PMCID without its `PMC`:

   ```sql
   SELECT id, doi, retracted, external_ids FROM source_records
   WHERE external_ids ? 'mag:0' OR external_ids @> '{"mag": "0"}';
   ```

   For a PMCID, look for both spellings of the value, because an older row can hold only the one
   with its `PMC`:

   ```sql
   WHERE external_ids ? 'pmcid:7' OR external_ids @> '{"pmcid": "7"}'
      OR external_ids @> '{"pmcid": "PMC7"}';
   ```

   Look the identifier up at its registry and decide which row it is wrong in. Removing it from the
   retracted paper's own row lets that paper be found by it again, so do not do that.
2. **Remove it from that one row**, by the row's `id`. For a PMCID, list both spellings:
   `IN ('pmcid:7', 'pmcid:PMC7')`.

   ```sql
   UPDATE source_records
   SET external_ids = external_ids - 'mag:0' - ARRAY(
       SELECT key FROM jsonb_each_text(external_ids) WHERE key || ':' || value IN ('mag:0')
   )
   WHERE id = '<uuid>';
   ```

   It answers `UPDATE 1`, and the next turn reads the row without it. A provider that still gives
   the paper that identifier puts it back, and then the provider has to correct its record.

### Erasing a deleted account, when its owner asks

The Privacy Policy gives a person who has deleted their account the right to have what it left erased,
within **15 working days** of the request reaching `privacy@eulen.ai`. A justified delay can extend
that once, by the same period, and the person is told why.

1. **Check who is asking.** The request comes from the account's own address, or proves the same some
   other way. If the account is not deleted yet, ask them to delete it: that ends their plan and gives
   the members of their study groups their copies. The tool refuses otherwise.
2. **Find the account's id** (`users.id`, by its email and `deleted_at`).
3. **Count first**, with the production environment. Give the request's number as the reason, never
   the person's name: the reason is kept.

   ```
   python -m eulen.analytics.account_erasure --operator you@aimware --reason "Request E-7" --account <uuid>
   ```

   **Save what it prints until step 6 is done.** `references` holds the address, the sign-in id, the
   payment customer id and the answering id: what the other companies know the account by. They cannot
   be read back after the erasure. It prints personal data, so do not paste it into a ticket.
4. **Delete the sign-in service's user record first**, and wait an hour, the life of a session token.
   A token that still works would open a new, empty account. **Then delete its audit log**, which
   version 2.197.0 keeps in its own table for good and does not clear with the record: each row holds
   the email, the name and the IP address, and deleting the record adds one more. In the sign-in
   service's database, as its own role, with the sign-in id and the address from step 3:

   ```sql
   DELETE FROM auth.audit_log_entries
   WHERE payload->>'actor_id' = '<sign-in id>'
      OR payload->'traits'->>'user_id' = '<sign-in id>'
      OR lower(payload->>'actor_username') = lower('<email>')
      OR lower(payload->'traits'->>'user_email') = lower('<email>');
   ```

   The service writes the same details to its container log, which goes when the platform's log
   retention ends (`ask_elsewhere`).
5. **Erase**: the same command with `--erase`. Exit code `0` means everything went.
   - `rows_remaining`: work that was running wrote more, or a payment event arrived. Run it again.
   - `objects_failed`, `keys_failed`: the store, or Redis, refused those deletes. Run it again; it
     remembers them.
   - `objects_waiting`: page images written in the last 14 days, which someone else may be reading
     in. The erasure remembers them. **Run it again just after `objects_waiting_until`**, at most 14
     days on, which is inside the 15 working days if the first run is made in the first week. Do not
     answer the person as finished before a run says `complete: true`.
   - `objects_kept_for_others`: files another account also uploaded. They stay for that account.
   - `stripe_events` counts payment events with the person's details taken out, not events deleted.
6. **Ask everyone in `ask_elsewhere`** to erase what they hold, with the references from step 3.
7. **Answer the person**: what was erased, and what stays and why (payment records, what other people
   hold of shared conversations). If a company could not confirm, say which one and how to reach it:
   the policy promises that.

Running it again is always safe: after a failure or an interruption, and on an erased account, where
it takes whatever has arrived since. A file that was still being read during the erasure leaves its
page images, which the erasure cannot name, to the daily sweep, after the same 14 days. A payment event
that comes later, such as a refund or a dispute, is stored without the person's details as it is
received. `account_erasures` keeps who ran
each one, why, and how many rows went. **A database restored from a backup brings the account back**:
after a restore, run the erasures completed since that backup again.

### An upload failed, or never finished

An attachment or Library item carries `ingest_status` and, when `failed`, an `error_reason` that
names the cause in the product's own vocabulary and never a vendor's. What each means and what to do:

| `error_reason` | Meaning | Action |
|---|---|---|
| `insufficient_credits` | The student's 31-day cost ceiling has no room for what reading the file can cost (architecture §18.5); never a picture sent in a chat, which is shown without its text | None — the ceiling lifts as earlier spending passes 31 days, and purchased credits pay past it; the student uploads the same file again |
| `upload_not_received` | The presigned `PUT` had not landed half an hour after it was issued | None — the student uploads again |
| `not_dispatched` | The queue was unreachable when the row was created | Check Redis (below); the student uploads again |
| `interrupted` | A worker died mid-run, or the job was killed at its one-hour ceiling; the sweep closed the row | Look at the `worker-long-running` logs for the attachment id; the action was released and nothing was charged; OCR pages already billed are Eulen's |
| `digest_mismatch` | The bytes stored are not the bytes declared (a corrupted or substituted `PUT`) | The student uploads again |
| `type_rejected`, `not_sanitisable`, `parse_failed`, `no_content` | The file itself: not an accepted type or not the declared one; active content that could not be removed, or a container built to hurt its reader (an encrypted or over-limit PDF or archive); unreadable; nothing quotable in it (a picture sent in a chat is shown to the model instead). `parse_failed` on scans and Library pictures is also what an OCR outage looks like | Look for `The OCR service cannot be used` (below) first; otherwise not retryable as the same bytes |
| `route_unavailable` | No engine here serves the file's type (a client that ignored `GET /v1/capabilities/attachments`) | Check the OCR/transcription configuration |

**Retrying is uploading the same bytes again**: the row and the document id are reused, a fresh hold
is taken and a fresh job is dispatched. The student's copy waits under `tmp/<attachment or item id>`
until it has been read, or for a day, so a retry within the day has nothing to send. Each ingestion
logs its stage timings (download, extract, store, write) under the attachment or item id, which is
where a slow upload is diagnosed. A scanned PDF that fails part-way has already paid for the pages
the OCR service read; that spend is recorded against Eulen, not the student, and appears in the cost
ledger as such.

### The OCR service cannot be used

`The OCR service cannot be used`, at `error`, is logged once for each document that met it, with
`ingestion_failure`: the kind of failure and, where the service answered, its status. The fault is the
service's or its configuration's, never the file's. A file the service refuses for itself does not
log it.

While it lasts, scanned PDFs and Library pictures fail as `parse_failed`. A picture in a chat does not:
it is `ready`, the model is shown it, and `A picture is shown without its text, which could not be
read` names its `upload_id`. None of them is charged.

| `ingestion_failure` | Check |
|---|---|
| `ServiceResponseError` | The connection was dropped, or something in front of the service (a gateway, a firewall) answered with a page of its own, three times over: Azure's status page, then the resource's network rules |
| `ServiceRequestError` | That the host in `INGESTION_OCR_ENDPOINT` resolves from the service that logged it. A deleted Azure resource leaves a name that no longer resolves: restore it, or create another and set both variables |
| `(401)`, `(403)`, or a line naming `INGESTION_OCR_API_KEY` | The key: rotated or disabled in Azure, malformed, or another resource's |
| `(404)` | The endpoint: another kind of resource, or a path left on the end of it |
| `(200)` | The service accepted the page and then failed on its side, three times over: Azure's status page |
| Any other status | What Azure documents for it. Only a refusal that gives one of the service's codes for an unreadable file is taken to be about the file, so a `(400)` or `(415)` here is of the request itself, after an API version is retired for example |
| `(429)`, `(5xx)`, "did not finish" | Azure's status page and the resource's tier and quota. A short spell passes by itself |

`INGESTION_OCR_ENDPOINT` and `INGESTION_OCR_API_KEY` are set on `api`, every worker service and
`ingest`: correct them on all of them, and redeploy. Files that failed meanwhile are uploaded again by
their students. A picture that became `ready` without its text (`ingest_status` is `ready`, and
`ingest_engine` is empty, or starts with `reading:` while it is being read again) is read again when
its student sends it again. Until then the model reads it from its pixels, but its words are not
found by search or quoted.

### A student reports a wrong or missing answer

Reconstruct what the turn actually saw:

```
POST /internal/v1/exports/accounts     # signed with ADMIN_API_SECRET, over method, target and body
GET  /internal/v1/exports/accounts/{id}
```

**The archive holds the whole record**: every table the account's own rows reach — its
identities, plan and credit state, its threads, messages **including soft-deleted rows**,
`generations`, citations and retrieval events, its uploads, memories **including superseded
rows**, Library documents and passages, imported references and reference-manager connections,
Writer documents with revisions, citations and assistant edit requests, card sets, cards and
their reviews, exports, scheduled tasks and runs, Deep Research and Council runs, skills and
their publication state, its ledger, notifications, activity, recaps, and its part in its study
groups — plus a manifest of object-storage keys rather than the objects themselves (§25.4).

**Read `eulen/analytics/account_export.py` before running one**, and specifically `extracts` and
`OUT_OF_SCOPE`: together they name every table, and the test suite fails if a table is in
neither. What is *not* in the archive is there with a stated reason — reference data, shared
caches, the platform's own outbound queue and webhook log, derived vectors and page renders, and
**raw device signals**, which §25.4 excludes outright.

It is audited before it runs, its artifact expires after seven days, and credentials are excluded
by §21.1's own predicate — including the reference-manager tokens, which is the one row in a
person's record that *is* a credential. **Every run leaves a row in `account_exports` naming who
ran it and why** — that is a control, not bookkeeping, so state a real reason.

### The Eulen Kit (§5.9, §16.7)

**To turn it on**, set `KIT_ENABLED=true` on `api`, `worker` and `scheduler` once the second release
of 0121 runs on all of them. **To stop it at once**, set it to `false` on `api` and restart it: every
key answers `404`, `/v1/kit` too, and work already started runs to its end. No key is lost.

**When a key is revoked in the app**, what it has running stops, charged for what was done, its
files are deleted, and nothing of it that was still queued begins. If a step fails, the app shows an
error and the key is revoked all the same: revoking it again finishes what is left. Work asked for
before a key expired or was paused does not begin either, and what was already running may finish.

**Limits.** `KIT_RATE_LIMIT_PER_KEY_PER_MINUTE` (60) and `KIT_RATE_LIMIT_PER_ACCOUNT_PER_MINUTE`
(120), apart from the app's own. What a key may spend is its owner's plan.

**A leaked key.** Its owner revokes it in the app, and it stops at the next request. If they cannot,
find it by its last four characters, which is all Eulen keeps of it, and revoke it for them:
`UPDATE kit_keys SET revoked_at = now() WHERE user_id = '…' AND last_four = '…';`
That stops its next request and what is queued. What it has running goes on to its end, and its
files stay until the owner revokes the key in the app.

**A report about a request** carries the reference its response gave. It is in `kit_requests`, with
the key, the experience, the error code and the work it caused, and never what was asked:
`SELECT * FROM kit_requests WHERE reference = '…';`

### Follow-up questions and answer ratings (§7.10, §7.11)

**Follow-up questions are Eulen's own cost** (§18.9 Group A, founder decision 2026-12-14): after
an ordinary chat answer is delivered whole, the post-turn job `generate_follow_ups` makes one call
(purpose `follow_ups`, internal level) and stores up to three questions on the answer. It is
recorded on the platform cost stream with no student, so it never touches a student's credits.
**To stop that spend at once**, set `FOLLOW_UPS_ENABLED=false` (default `true`) and restart the API
and the post-turn worker: no call is made and no question written while it is off; answers that
already have questions keep them. A failure leaves an answer without questions and logs
`Follow-up questions could not be written`; nothing a student does is affected.

**Ratings** (`answer_feedback`, one row per answer per account) are for reviewing answer quality.
Each `PUT /v1/messages/{id}/feedback` logs `Answer rated` with the rating, the reasons and whether
there is a note — never the note itself. Read the notes, when a review needs them, from the table:

```
SELECT f.rating, f.reasons, f.note, f.updated_at, m.thread_id, m.id AS message_id
FROM answer_feedback f JOIN messages m ON m.id = f.message_id
WHERE f.rating = 'not_helpful' ORDER BY f.updated_at DESC LIMIT 100;
```

A note is a student's own words: treat it as untrusted text, and as personal data of the account
that wrote it (it is in that account's archive, §25.4).

---

## 6. Secret rotation

**Every secret is an environment variable and none is in source control** (§21.1, §32.66).
Of the two payment processors' secrets, production requires those of the one `BILLING_PROVIDER`
names (§5, "Changing the payment processor"). Every Python service checks for them as it starts,
so each is set on all of them (`api`, `scheduler`, the four workers, and `ingest` when it is
run), whichever of them the "Read by" column below says uses it.
Rotation is therefore: set the new value, restart the processes that read it, revoke the
old value at the provider. The order matters where a credential is verified rather than
presented — those rows say so.

| Secret | Read by | Rotation | Blast radius during rotation |
|---|---|---|---|
| `DATABASE_URL` | all | Change the role's password, then redeploy | Full outage until every process restarts |
| `REDIS_URL` | all but `ingest` | Rotate the instance credential, redeploy | See "Redis is unreachable" above — degraded, not down |
| `INFERENCE_API_KEY` | `api`, workers | Mint a new provider key, redeploy, revoke the old | Generations fail honestly and release their reservations (§20.5) |
| `STRIPE_SECRET_KEY` | `api`, `worker-post-turn` | Roll in Stripe, redeploy, revoke | Checkout and portal refuse with `billing_unavailable`; **nothing is charged** |
| `STRIPE_WEBHOOK_SECRET` | `api` | **Add** the new endpoint secret in Stripe first, redeploy, then remove the old | A mismatch rejects webhooks; the sweeper (`sweep_stripe_events`) is the backstop |
| `DODO_PAYMENTS_API_KEY` | `api`, `worker-post-turn` | Create a new key in Dodo Payments, redeploy, revoke the old | Checkout and portal refuse with `billing_unavailable`; **nothing is charged** |
| `DODO_PAYMENTS_WEBHOOK_KEY` | `api` | Replace the endpoint's signing secret in Dodo Payments, set it, redeploy | A delivery signed with the other secret is refused with `400`, and Dodo Payments delivers it again |
| `DODO_PAYMENTS_METADATA_SECRETS` | `api` | Put the new secret **first** and keep the old after it, separated by `\|`; redeploy. **The old one stays** for as long as any subscription bought under it renews | Removing a secret a live subscription was signed with stops its events moving the plan: they are stored as `dodo.*` and logged |
| `TRACK_A_SHARED_SECRET` | `api`, `worker-scheduled` | **Coordinate with Track A** — it verifies signatures and authenticates §23.4 reads | Deliveries fail with `http_401`-shaped retries and drain once both sides agree; nothing is lost |
| `ADMIN_API_SECRET` | `api`, `console` | Change on `api` and redeploy `api` and `console` together: `console`'s is a reference to `api`'s (§1, "The staff console") | §19.6's provisioning and §25.4's export are refused until operators have the new value. Between the two redeploys the staff console answers every operation `api_refused` and changes nothing |
| `CONSOLE_SESSION_SECRET` | `console` | Generate a new one (`openssl rand -base64 48`), set it, redeploy | **Signs every staff member out**, and ends any sign-in in progress: they sign in again. Nothing else is affected. Rotate it when a session cookie may have been taken; to end one person's access, remove their address instead |
| `CONSOLE_GOOGLE_CLIENT_SECRET` | `console` | Add a second secret to the OAuth client in Google Cloud, set it on `console`, redeploy, then delete the old one | With a secret Google refuses, nobody can sign in (`reason: code_refused`); staff already signed in keep working until their session ends, at most twelve hours |
| `OBJECT_STORAGE_*` | `api`, workers, `ingest` | Issue a new R2 token, redeploy, revoke | Uploads and presigned reads fail; existing objects are untouched |
| `EMAIL_API_KEY` | `api`, workers | Create the new key in Resend, set it, redeploy `api` and the workers, then delete the old key | Notification email is skipped; **the durable row still exists** (§17.4). **Account emails fail closed**: while `api` holds a key Resend refuses, every sign-up confirmation and password reset fails and the student is asked to retry (§32.115) — so the old key is deleted only after the new one is live |
| `ACCOUNT_EMAIL_HOOK_SECRETS` (`api`) and `GOTRUE_HOOK_SEND_EMAIL_SECRETS` (`auth`) | `api`; the identity service | **One value in two services, rotated so neither ever lacks the other's.** Generate the new secret: `python -c "import base64,secrets;print('v1,whsec_'+base64.b64encode(secrets.token_bytes(32)).decode())"`. 1) Set `api`'s to `<old>\|<new>` and redeploy `api`: it accepts either. 2) Set `auth`'s to `<new>` and redeploy `auth`: it signs with the new one. 3) Set `api`'s to `<new>` and redeploy `api`. Never the other order: an identity service signing with a secret `api` does not hold is a `401` on every account email | Between a wrong step and its correction every sign-up confirmation and password reset fails (GoTrue logs `Hook requires authorization token`); nothing is sent with a wrong signature and nothing is lost but the requests in the gap, which students retry |
| `NOTIFICATION_UNSUBSCRIBE_SECRETS` | `api`, workers | Generate a new key; set `<new>\|<old>` everywhere and redeploy `api` and the workers (links already sent keep working); after a year and a day (the links' lifetime), set `<new>` alone | While a process lacks the key that signed a link, that link answers "doesn't work anymore" and the student uses the settings; nothing else is affected. Leaked, it can only switch emails off, so rotate it then |
| `TURNSTILE_SECRET_KEY` | `api` | Rotate in Cloudflare, redeploy. The widget's hostnames are listed in Cloudflare, per environment (§1, "The Turnstile widget's hostnames") | §6.3's checkpoint refuses; signup is affected, sign-in is not |
| `SENTRY_DSN` | all | Rotate, redeploy | Error reporting is disabled and nothing else changes |
| `ANALYTICS_TOKEN` | `api`, workers | Rotate in Tinybird, redeploy | Every stream is a skipped sink; the Postgres ledger is unaffected (§25.2) |
| `INGESTION_OCR_API_KEY` | ingest images | Rotate, redeploy | Scanned documents and Library pictures fail, a picture in a chat is shown to the model without its text, and `The OCR service cannot be used` is logged; born-digital is unaffected. A page already read when the key stops working is still billed, and is recorded as such |
| `FIRECRAWL_API_KEY`, `WEB_SEARCH_API_KEY`, `WEB_SEARCH_FALLBACK_API_KEY`, `OPENALEX_API_KEY`, `SPRINGER_NATURE_API_KEY`, `PUBMED_API_KEY`, `CORE_API_KEY`, `SEMANTIC_SCHOLAR_API_KEY` | `api`, workers | Rotate, redeploy | A skipped rung of §10.1.1's hierarchy, never a failure |
| `ZOTERO_CLIENT_SECRET`, `MENDELEY_CLIENT_SECRET` | `api`, `worker-long-running` | Rotate at the vendor, redeploy | New connections fail; §16.1's file import is unaffected |
| `OAUTH_TOKEN_ENCRYPTION_KEYS` | `api`, workers, and **whatever runs `alembic upgrade`** | `id:base64key[,…]`, first seals, all open. **Add the new key in front, redeploy, run `python -m eulen.workspace.reference_manager.rotate` until it reports `connections_changed=0`, then drop the old key.** A connection no key in the list opens is counted in `connections_unreadable` and makes the command exit 1: put its key back and run it again. Generate one with `python -c "import secrets,base64;print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"` | **Required to boot when `ZOTERO_*` or `MENDELEY_*` is set** (§32.44: a vendor is never offered with nowhere safe to put its tokens). Without it a connection is refused, never stored in the clear. **Losing every key loses every stored grant**: students reconnect, nothing else is lost. A sync that meets a token no key in the ring opens records `tokens_unreadable` on the connection and leaves it `connected` — put the key back and the next sync works. Migration `0028` encrypts existing tokens and **refuses to run without the key** when there are any |
| `DIAGRAM_BROWSER_TOKEN` (and `DIAGRAM_RENDER_BROWSER_URL`, which references it) | `diagram-browser`, `api`, `worker-long-running` | Set a new token on `diagram-browser`, redeploy it, then redeploy `api` and `worker-long-running` | Exports in the gap carry their Mermaid diagrams as labelled source, and clients show diagrams not drawn before as source; nothing fails |

**Two rules that apply to every row.**

1. **A blank value is never treated as unset** (§32.66). Clearing a variable to "disable"
   something fails settings construction in production rather than silently degrading.
2. **A rotated secret never appears in a log or a Sentry event.** The redactor snapshots
   the live configured values at startup and scrubs them from free text (§25.1) — which
   means a process that has *not* been restarted is still scrubbing the **old** value.
   Restart before assuming the new one is protected.

---

### When the diagram-browser image will not build in CI

The `Diagram browser` step builds `deploy/diagram-browser/Dockerfile` on the runner before
pytest, so an outage of the builder or of Microsoft's registry (`ERROR: failed to build:
DeadlineExceeded: context deadline exceeded`) fails the `Test` job before one test runs; on
2026-10-17 it failed every run on every branch from 01:53 UTC, with the last success at 01:28.
A **scoped manual dispatch** may skip it:

```
gh workflow run ci.yml --ref <branch> -f skip_diagram_browser=true -f tests="<paths>"
```

What this changes, exactly: the image is not built or started, and
`tests/eulen/services/test_diagrams.py` — the one module that renders through it — is ignored.
Lint, types, every other step and every selected test still run. It is refused with an empty
`tests`, refused if the selection names `test_diagrams`, and never read on a push or pull
request, so **the full gate that merges to `main` always builds the image and runs those
renders.** The run prints the exclusion as a warning and in its job summary. A change that
touches diagrams or the browser image is verified by the real build once the outage ends, not
by this flag.

## 7. Launch-readiness runs

§33.1's empirical items, and the tool that settles each. Every one records its own spend
against §32.72's `activity` dimension, so `tools.ledger --report register` reproduces
§18.9's register afterwards.

**Both cost shapes, since the ledger learned to hold a vendor call** (§25.2). An item that buys
tokens files them from the provider's own `usage`; an item that buys pages or requests — the OCR
bake-off, the web-search comparison, the paper-rung discovery arms — files those, priced from the
vendor's own reported charge where it gives one and from the price catalog
(`eulen/accounts/pricing/catalog.toml`) otherwise. A vendor with no configured price is
reported as **unpriced units**, never as zero: `register` carries `fully_priced` and names
the vendors whose spend the dollar total omits.

| Item | Command | What it decides |
|---|---|---|
| 33.1/3 — 256K input point | `uv run --env-file .env python -m tools.load_test --arm control:1:24000:40 --arm primary:1:262144:100 --arm load:8:262144:100 --stream --unique --max-tokens 64 --max-spend-usd 3.8 --evidence-dir eval/launch/load_test_256k` | Whether the 262,144-token input point is served, and at what latency. Verify offline with `uv run python -m tools.load_test --verify-evidence eval/launch/load_test_256k`. **Measured 2026-09-30** — `eval/launch/load_test_256k/`. It does **not** size §20.2's semaphore: two levels cannot show a knee |
| 33.1/4 — prefix cache | `uv run python -m tools.prefix_cache --replays 4 --panelists 3` | **Measured 2026-09-10** — `eval/launch/prefix_cache.json`. Council's trailing-role layout caches **62.4%** of input; a per-panelist system prompt caches **0%**. Cached input is priced at **$0.015/M against $0.06/M** (`eval/launch/deepinfra_cached_pricing.json`), so the trailing-role layout cuts a fan-out's input cost by **46.8%** |
| Holds — calibration | `gh workflow run ci.yml --ref <branch> -f calibrate=true -f tests=<a short selection>` (see *Re-measuring*) | §18.5's hold records: each served model's measured per-turn token shapes, written to `eulen/accounts/pricing/calibration/<provider>/<tier>/<model>.json` from `eval/economics/holds/`. `measure` leaves `measure.json` beside the evidence — the served model, the commit and the configuration it ran with — and `derive` names the served model from that file alone. Tokens, never dollars — a price change moves every hold with no re-run |
| Holds — staleness | `uv run python -m tools.economics_calibration derive --check` (the suite runs it) | Re-derives **every** committed record from the evidence the record names; exit 1 where one differs or is filed under the wrong served model, 2 where one has no evidence to derive from. `--directory <the same>` instead checks one measurement against the record for the model it names — what to run before committing a fresh one |
| Auxiliary share, from traffic | `uv run python -m tools.ledger --report overhead --days 30` | What the work around a turn cost per turn beside the answer, from Tinybird — a share, not a coefficient: it is charged exactly (§18.6). Reports the auxiliary calls (the five purposes §9.4 rule 2 names) and the post-turn work no auxiliary purpose can name (the memory embeddings) as separate figures, and `overhead_share` as their sum |
| The invoice | `uv run python -m tools.reconcile_invoice --month 2026-10 --invoice deepseek-flash=412.07 --tolerance 0.02` | The provider's invoice beside what Eulen priced, per model; exit 0 agreed, 1 diverged, 2 unmeasured |
| The price catalog | `uv run python -m eulen.accounts.pricing --check` | Every entry's content hash against `catalog.lock`. After appending a price: `--lock` |
| Conversation depth | `uv run --env-file .env python -m tools.ledger --report depth --days 30` | Cost per turn by thread depth *and* the depth distribution, from one aggregate. Every turn is charged its exact cost, so depth moves what a student is charged rather than Eulen's margin. Needs production traffic; until then see `eval/economics/DEPTH_EVIDENCE.md` |
| 33.1/8 — language threshold | `uv run python -m tools.language_threshold --out eval/launch/language_threshold.json` | Sweeps §10.7.1's accept threshold over the gold set and a live DOAJ sample |
| 33.1/5 — pixel retrieval, corpus | `uv run --env-file .env --group ingest python -m tools.pixel_corpus --out eval/pixel/books-v1` | Materialises the 74-document bilingual page corpus. Downloads and renders; the PDFs and caches are gitignored, the manifest is committed. **Measured 2026-09-16** |
| 33.1/5 — pixel retrieval, run | `uv run --env-file .env --group ingest python -m tools.pixel_retrieval --corpus eval/pixel/books-v1` | Five arms over that corpus, writing `report.json` beside the manifest. **Discovery `do not adopt` on the pre-registered `fusion` arm; the confirmatory run (2026-09-17) ADOPTED `visual+text`** — see below. Re-runs are near-free: page vectors and OCR pages are cached, so only what is missing is billed |
| 33.1/7 — web-search provider | `uv run --env-file .env python -m tools.websearch_provider` | Tavily against Brave over `eval/websearch/queries-v1.json` (50 Arabic + 50 English), two arms, four Tier-1 metrics. **Needs `EVAL_TAVILY_API_KEY` and `EVAL_BRAVE_API_KEY`**, which are the harness's own two variables rather than the application's, so a head-to-head never runs on production credentials. Bounded by `--call-budget`, default 440 |
| 33.1/6 — paper rung, discovery | `uv run --env-file .env python -m tools.paper_retrieval_comparison discover` | Four arms over the same 100 bilingual queries: the keyless academic stack, OpenAlex on the polite pool, Exa's `publication` category, Firecrawl's research index. **Needs `EVAL_EXA_API_KEY`** — the harness's own variable, because whether Exa becomes a production credential is what this item decides — **and `FIRECRAWL_API_KEY`**, which the application already reads. Writes `eval/papers/raw-v1.jsonl` |
| 33.1/6 — paper rung, blind rating | `uv run --env-file .env python -m tools.paper_retrieval_comparison sample-for-rating` | Draws 40 Arabic pairs for the independent rater. **Run it before `grade`** — the file records whether it was, and a rater who could have seen the grader's scores is not an independent one |
| 33.1/6 — paper rung, grading | `uv run --env-file .env python -m tools.paper_retrieval_comparison grade` | Grades every pooled work 0–3 on the production model, blind to provenance. Resumable: re-running skips pairs already in `grades-v1.jsonl` |
| 33.1/6 — paper rung, accessibility | `uv run --env-file .env python -m tools.paper_retrieval_comparison accessibility` | `S3` — open-access eligibility per system, through Unpaywall. §10.7's stack is OA-only, so a work Eulen may not store is not a work a vendor found |
| 33.1/6 — paper rung, report | `uv run --env-file .env python -m tools.paper_retrieval_comparison report` | Rebuilds `eval/launch/exa_vs_firecrawl.json` from the files above. Network-free, so the arithmetic can be re-checked without re-spending |
| 33.1/6 — Exa at rung 5 (`S6`) | `uv run --env-file .env python -m tools.exa_websearch_arm` | Exa's uncategorised `/search` against Brave on **item 7's own three Tier-1 metrics and its own pipeline**, so the numbers sit on the axis that closed item 7. Needs `EVAL_EXA_API_KEY` and `EVAL_BRAVE_API_KEY` |
| 33.1/6 — Jordanian domains (exploratory) | `uv run --env-file .env python -m tools.exa_jordan_probe` | **Not pre-registered.** Exa's domain filter over `*.edu.jo`, `*.gov.jo` and DOAJ on the 50 Arabic queries. Reachability and Arabic share only — deliberately not graded, so an exploratory number cannot be read as a registered one |
| thinking level — arms | `uv run --env-file .env python -m tools.thinking_effort --split primary` | Runs `eval/thinking/corpus.json` through the **production turn path** at every `reasoning_effort` the route accepts, one arm per value, arms interleaved under a recorded seed. 504 real turns. `--label` writes to its own file, for the serial latency sub-run that must not mix with the main one |
| thinking level — judging | `uv run --env-file .env python -m tools.thinking_judge --split primary` | Three blinded judges from three labs over every answer, scored against the corpus's own key and traps. Resumable with `--resume`; a judgment that will not parse is recorded as a failure rather than guessed |
| thinking level — third judge | `uv run python -m tools.thinking_subagent emit --split primary`, then launch the sub-agents, then `... ingest --split primary` | Judge C is an independent Claude sub-agent rather than a purchased model (founder decision, `PREREGISTRATION.md` §12b), so it costs no provider credit. `emit` writes blinded batches carrying the same system prompt and rubric the other two judges see; the arm-to-id map stays in `manifest.json`, which no sub-agent is given. `ingest` validates every score through the same `parse_judgment` the models go through |
| thinking level — statistics | `uv run python -m tools.thinking_report --split primary` | Applies `eval/thinking/PREREGISTRATION.md` §9–§10 to the raw rows. Network-free, so the arithmetic can be re-checked without re-spending. `--cost-ceiling` supplies §10 step 4's founder-approved ceiling; without it the run reports the candidate and flags the decision as pending |
| §18.9's register | `uv run python -m tools.ledger --report register --days 30` | Product cost against development cost |
| §32.10 — the real inference route | `gh workflow run live-provider.yml --ref <branch>` | Whether the provider still answers the way the client is written for: every reasoning level, a structured answer, usage on a stream, cached input, the context window and a prompt past it. Before a launch, and after a change to `eulen/inference/`'s client, the `openai` library or the served model. About a cent; nothing starts it but a person (§32.148) |
| §10.13 Tier 1 | `uv run python -m tools.retrieval_eval --tier 1` | Merge gate; per language; includes the memory arm, which must also reproduce `eval/launch/memory_parameters.json`'s production scores, and the evidence audit of `answers.jsonl` (`evaluation/evidence.py`): a recorded citation that does not verify is a breach, and so is a language whose answers cited the gold passage they were given less often than `evidence_reference_cited` (0.70), naming each answer that did not |
| B6 — memory parameters, live | `gh workflow run ci.yml --ref <branch> -f memory_eval=<tune\|followup\|tune-extraction\|holdout\|confirm\|d11> -f memory_arms=<arms> -f memory_similar_vectors=<MODEL[:VARIANT]> -f tests=<a short selection>` | **Settled 2026-10-03** — `eval/launch/memory_parameters.json`. Embeds, lexes, times and judges the memory gold set, preserving its evidence as a commit to `memory-evidence/<run>`. Spends provider credit (B6's memory measurements in full: about $0.35) |
| B6 — decision record | `uv run python -m tools.memory_eval report --check` (CI runs it beside Tier 1) | Re-derives every memory decision from the committed evidence; `report` without `--check` writes it. `-f memory_eval=report` re-derives in CI without measuring |
| Embedding-model change | `python -m eulen.memory.reembed`, from the `ingest` image, after the deploy that changes `EMBEDDING_MODEL` | Gives every stored fact and current corpus chunk the configured model's vector, as Eulen's cost (§18.9 Group C). Until it has run, those vectors are never ranked with: facts rank on keyword and recency, chunks on the lexical arm. Safe to re-run. Page vectors are the `ingest` run's: the first one after a change of `VISUAL_EMBEDDING_MODEL` renders and embeds every page of the library |
| §10.2 router decision | `uv run --env-file <env> python -m tools.router_eval --label <arm>` | Whether the router retrieves where it must and not where it must not: 211 gold, 500 C4 and 100 conversational cases (`eval/router/`); about $0.09 an arm. Needs a local Redis ("A Redis for harness runs") |
| §32.45 generation pass | `uv run python -m tools.gold_answers` | Writes `answers.jsonl` — the answers Tier 2 judges |
| §32.45 judge validation | `uv run python -m tools.judge_validation emit` then `agree` | The Arabic judge's agreement rate |
| §10.13 Tier 2 | `uv run python -m tools.retrieval_eval --tier 2` | Release gate; **refuses Arabic until the judge is validated** (today it is not: the last rate, 0.8438, was measured on the 2026-10-22 answers and archived with them), and exits `1` when a metric scored under 0.90 of its eligible samples in either language (`tier2_min_coverage`) or fewer than 0.78 of a language's samples retrieved a passage (`tier2_min_retrieval`); exits `2` for an unreadable `answers.jsonl` or a judge validated on another configuration |
| §10.13 comparison | `uv run python -m tools.retrieval_eval --compare BEFORE.json AFTER.json` | Two saved reports (Tier 2 or the evidence judgments), metric by metric, as the paired difference over the samples both scored with its 95% interval and the runs' correlation. Network-free. Reports written before per-sample scores were kept (2026-12-12) are refused rather than compared on means |
| §10.13 evidence judgments | `uv run python -m tools.evidence_judge judge --language en` | Citation alignment: whether each verified citation's sentence claims what its passage says, three verdicts per citation, clustered by answer, with figure-bearing claims as their own stratum. Claim support: the share of each answer's claims fully supported by a citation in their own sentence, three trials per answer. Exits 1 under `claims_citation_alignment` (0.90) or `claims_claim_support` (0.80), on a missing floor, or under `tier2_min_coverage`. **Refuses Arabic until a human rater has validated both.** Spends provider credit (`activity = retrieval_eval_tier2`): three calls per citation and three per answer |
| §32.45 evidence-judgment validation | `uv run python -m tools.evidence_judge emit`, then a person writes `validation/claims/rater_verdicts.json` from the blind `rater_sheet.json` with `"rater_kind": "human"`, then `... agree` | Writes `claims_agreement.json` only for a human rater, at 0.70 or above for both judgments, with neither side degenerate; Cohen's kappa is reported beside it. `emit` spends provider credit |
| §32.45 answer generation | CI dispatch `answer_generation` (`full`, `resume` or `judge_only`; `embedding_budget_usd` caps the vectors step) | Records the gold corpus's vectors for the configured embedder if none are recorded, regenerates `answers.jsonl` through the shipping turn path on `eval/economics/calibration.env` (`resume` answers only the pairs the committed file lacks), runs Tier 2 and the evidence judgments in English with the judge's thinking off (`tier2.JUDGE_REASONING_EFFORT`), and emits both Arabic validation samples. Pushes to `answers-evidence/<run>` after every paid step, and each paid step has its own time limit, so a failure or timeout keeps what the earlier steps produced. Spends provider credit; the generation itself is metered as product spend |

**What returns to the founders rather than being applied:** any outcome that would change
a user-visible entitlement or price, which is outside the standing selection rule's
authority (§33.1's preamble). A calibration record is not one — it moves what an action
*holds*, never what it is charged.

### §33.1 — where every item stands (updated 2026-10-04)

Each row's evidence is a committed file, and each status is what that file supports — an
item is only "settled" where something was measured.

| # | Status | Result | Evidence |
|---|---|---|---|
| 1 — OCR gate | **Settled**; standing input outstanding | Azure Document Intelligence adopted, on the 120-case re-score (`acceptance-v1/report.json`, fingerprint `145f3790a858`): ar typeset 0.929, handwriting bar 0.808 ≥ 0.75, 0/120 failed. English is its weaker language and is recorded rather than hidden; both are split by `capture` (native-digital vs scan) with a 95% bootstrap interval per cell. The corpus's sourcing is recorded in `ARABIC_OCR_CORPUS_SOURCING.md` — e-Marefa's subscription text is excluded as non-reproducible, Arcif frames the journal selection. The Jordanian scans and ~10 digital Arabic PDFs are not in the set — produced by the scanning operation, non-gating by decision | `eval/ocr/README.md`, `acceptance-v1/report.json`, `ARABIC_OCR_CORPUS_SOURCING.md` |
| 2 — `w_aux` | **Superseded 2026-09-27** — auxiliary calls are charged exactly (§18.6). Before that: **re-measured 2026-09-22; the whole credit model with it** | Superseded the 2026-09-11 calibration, which read `credit_ledger` and could therefore see only **half** the auxiliary work — the memory-lifecycle judge settles after the turn and never reaches that row. 324 multi-turn threads, both languages, all three dials, §25.2's per-call stream collected in process: auxiliary **$0.000597/turn**, `CREDIT_WEIGHT_AUXILIARY` **1.2 → 0.8075**. The same run re-pegged the credit itself: the unit was **4.25× too low** and the Medium/High multipliers roughly double, so every weight, `CREDIT_COST_USD` and every tier capacity moved. **Delivered turns per window are unchanged** — see the section below | `eval/economics/REPORT.md`, `calibration.json`, `calls.jsonl`, `turns.jsonl` |
| 3 — 256K | **Measured at the input point; the semaphore is decided beside it (400, §20.2)** | 262,144-token prompts: **200/200 requests, 0 failures** (100 at concurrency 1, 100 at 8). p50 13.4 s / 12.8 s, TTFT p50 ≈12 s; estimate reconciled at +1.94%. The earlier "Settled" read a 23,086-token run as the ceiling — see the section below. **Not** a semaphore measurement | `eval/launch/load_test_256k/` |
| 4 — prefix cache | **Settled** | 62.4% of Council input cached; cached input $0.015/M; **46.8%** of a fan-out's input cost saved. The catalog's input rate was corrected 0.08 → **0.06**, the published rate (`catalog.toml`) | `eval/launch/prefix_cache.json`, `deepinfra_cached_pricing.json` |
| 5 — pixel retrieval | **Discovery 2026-09-16; confirmatory ADOPTED 2026-09-17** | Discovery: 74 documents, 6,026 pages, 859 human-written queries (ViDoRe V3 CC BY 4.0; TyDi QA Apache-2.0). The pre-registered `fusion` arm gained **+0.0086** nDCG@10 pooled, interval **[−0.0525, 0.0608]** containing zero, Arabic significantly worse (**−0.1282**) — the image-only arm collapses in Arabic (**−0.3658**). Two pre-specified arms the rule did not name beat text significantly in both languages: `visual+text` **+0.1480**, `fusion+text` **+0.1101**; on table/figure evidence the image arm gains **+0.2157**. Recorded as the substantive finding, not as an adoption. Cost $3.52 ($0.09 embeddings, $3.43 OCR). **Confirmatory run** (disjoint 26-document / 230-query corpus, pre-registered §4–§9 locked): both hypotheses pass; the tie-break resolved to **`visual+text`** — pooled Δ nDCG@10 **+0.1521** [0.0966, 0.2186], English **+0.1952** [0.0874, 0.3590], Arabic **+0.1332** [0.0722, 0.2014]. Shipped as `library.VisualPageSource` over `corpus_page_embeddings` (migration 0013); §28 licensing entry for `nvidia/llama-nemotron-embed-vl-1b-v2`. Cost $1.2463 | `eval/launch/pixel_retrieval.json`, `eval/pixel/books-v1/report.json`, `eval/pixel/confirmatory-v1/PREREGISTRATION.md` §10, `confirmatory_decision.json`, `report.json` |
| 6 — paper rung (Exa, Firecrawl) | **Settled 2026-09-18; neither adopted on the academic rung** | Re-scoped the same day by founder decision — Elicit removed as a dependency and as a candidate, Exa named in its place; the item was never Elicit-dependent in substance. 100 bilingual queries, five arms, **4,213 works graded** 0–3 by the production model blind to provenance; **Arabic grader validated at 0.85 binary agreement** against an independent rater who scored before the grader ran (floor 0.70, `tier2.MINIMUM_AGREEMENT`). Both vendors clear the pre-registered complement bar — unique relevant beyond the free stack **Exa +8.46/query [8.04, 8.86] en, +7.06 [6.20, 7.84] ar; Firecrawl +6.48 [5.54, 7.40] en, +5.42 [4.44, 6.32] ar** — and neither is adopted, because the measure does not price what decides it: **Exa $7/1k (=$6.58 per 1,000 academic-eligible turns at the measured 0.94/turn, ~140 turns against Idle's entire $1.00 ceiling), 60% open-access against the stack's 90%, and query text used to train the vendor's models on every plan below Enterprise**. **Firecrawl's rung was separately broken in Eulen's code, and is now fixed**: `read_paper` yields no passage on **81%** of papers, so the rung went `EMPTY` about two turns in three, while the free `search_papers` metadata the rung discarded was materially additive. Redesigned: `search_papers`' abstracts are now first-class evidence for every paper found, `read_paper` enriches the top few with passages rather than gating on them, both share rung 3's retraction-exclusion pipeline (`candidate_ranking.py`), a resolvable locator is built per identifier, and the blanket Arabic short-circuit is gone in favour of per-turn re-verification. `eulen/knowledge/external/papers.py`, `tests/eulen/knowledge/external/test_papers.py`, `tests/eulen/knowledge/external/test_firecrawl.py`. **The incumbent is the real finding — free-stack precision@10 is 0.158 en / 0.071 ar.** Two free causes named, neither a vendor problem. Spend: **$0.70 Exa discovery + $1.27 Exa on the S6 and exploratory runs, $0.0789 grading, $0 Firecrawl (0 of 1,000 credits across 500 research calls)**. **CLOSED — no remaining precondition** | `eval/launch/exa_vs_firecrawl.json`, `eval/launch/exa_websearch_arm.json`, `eval/launch/exa_jordan_probe.json`, `eval/papers/PREREGISTRATION.md`, `eval/papers/exa-probes.json` |
| 7 — web-search provider | **Brave before Tavily, both behind DeepSeek's Search API (§32.11)** | 400 paired discovery calls, 50 Arabic + 50 English, two arms. Arabic `rung_yield` **saturated** (0.92–1.00) so the primary metric did not decide (+0.080 [+0.020, +0.160], under the pre-registered 0.15 bar); Tier 2 unavailable (no inference credential); **Arabic p95 decided it — Brave 728 ms vs Tavily 4,531 ms, 6.2×**. `reachable_at_3` +0.580 [+0.340, +0.820] corroborates. Brave is also cheaper ($0.0050/call flat vs $0.008 PAYG). Cost of the run: $0 (inside both free allowances). **Legal/commercial check cleared 2026-09-17 — both providers COMPATIBLE, no remaining precondition:** Brave attribution is *optional* (ToS 1 Sep 2026 §3(d)) and §10.10's cache is permitted because it holds fetched page text, not Search Results. **Internal-only:** Tavily ToS §3.2(x) bars disclosing its performance figures to third parties — do not publish the numbers in this row | `eval/launch/websearch_provider.json`, `eval/websearch/raw-v1.jsonl` (URLs hashed) |
| 8 — language threshold | **Settled; 0.25 stands** | Zero errors at 0.25 on 216 gold records; clean interval 0.01–0.67. 59 of 150 live DOAJ "Arabic" records (39.3%) are not Arabic, all rejected | `eval/launch/language_threshold.json` |
| 9 — OpenAlex | **Settled; stay metered** | 0.88 academic consultations per turn (187/212, counted); the $1/day allowance covers ~34,500 turns a month, so the snapshot cannot win on cost at launch volume | `eval/launch/openalex_metered_vs_snapshot.json` |
| 10 — memory parameters (B6) | **Closed 2026-10-03** | Values in architecture §11.5, decision §32.79: per-user ceiling 200, `STANDING_LIMIT` 6, `MEMORY_TOP_K` 20, ranking weights 0.45/0.45/0.10, embedding `Qwen/Qwen3-Embedding-0.6B` | `eval/launch/memory_parameters.json` |
| 11 — tool-token accounting | **Open — conditional on tool support, and deliberately unmeasured** | No tool-bearing request is reconciled: `tokens.reconcile` runs only from the chat turn (`eulen/chat/turn.py`), whose requests carry no tools (`tests/eulen/chat/test_tool_offering.py` pins that from both the wire and the source tree), while §12's deep-research rounds do send one. `count_tools` therefore sizes every tool-bearing hold without ever having been compared with a provider's `usage`. Closes by bringing a tool-bearing call under reconciliation — a chat surface that offers tools, or §12's loop — and adopting the term the count confirms; §8.7's 10% tolerance and 30% alert stand until then | none yet — nothing is measurable until a tool-bearing call is reconciled |

### Capture quality — the acquisition standard (§33.1 item 1)

**Why it exists.** §33.1 item 1 names scan capture quality the irreversible variable of the whole
book-library programme: a wrong OCR engine costs re-OCR compute because the page images are
retained (§4.3), while a poorly captured corpus is a re-scan or a permanently degraded index. So
the standard is set **before the first university is scanned**, and it is a measurement rather
than a preference.

**The standard** is `eulen/knowledge/ingestion/capture.py`. `capture.assess(bytes)` returns a
`Verdict` — `accept`, `retry` or `reject` — and the reasons behind it, from five locally computed
signals: resolution (long and short edge in pixels), contrast, sharpness, underexposure, and — for
lossy formats only — bytes-per-pixel as a compression proxy. `capture.measure(bytes)` returns the
metrics alone. Nothing here needs the network or a model; it runs on bytes already in the process. **It is the requirement on the scanning operation at acquisition, and advice on a student's uploaded image** (§10.3.4): every uploaded image is assessed, and one below a floor is read anyway with its chunks flagged `low_extraction_confidence`, never refused. The floors were measured on dense full-page scans and would refuse legible screenshots and small notes; the evidence and the sources are in §10.3.4 and `tests/eulen/knowledge/ingestion/test_capture_advisory.py`.

**Every threshold is measured, not chosen.** `tools/ocr_capture_quality.py` degrades the densest
Arabic pages along each axis — resolution, JPEG compression, skew, contrast, blur and
underexposure — scores the adopted engine's text fidelity at every level, and writes the curves to
`eval/ocr/capture-quality-v1/report.json`. Each constant in `capture.py` is the strictest level
that still clears `capture.FIDELITY_FLOOR` (0.75, the same floor §10.3.4 sets for handwriting).
Re-derive them when the corpus changes:

```
uv run --group ingest python -m tools.ocr_capture_quality \
    --set eval/ocr/acceptance-v1 --out eval/ocr/capture-quality-v1/report.json
```

The measured values, and the curve each was read off (densest Arabic pages, n=3, 0 failures):

| threshold | value | curve |
|---|---|---|
| `MINIMUM_LONG_EDGE_PIXELS` | 350 | 0.981 @700px → **0.921 @350** → 0.643 @250 |
| `MINIMUM_SHORT_EDGE_PIXELS` | 250 | derived: 350 × A4 aspect (0.707) |
| `MINIMUM_CONTRAST` | 0.0071 | 0.984 → 0.982 @factor 0.2 → **0.935 @0.05**, no collapse |
| `MINIMUM_SHARPNESS` | 391 | 0.984 @r0 → 0.975 @r1 → **0.882 @r2** → 0.373 @r3 |
| `MINIMUM_BYTES_PER_PIXEL` | 0.034 | 0.983 @q95 → 0.967 @q20 → **0.878 @q5** → 0.678 @q1 (lossy only) |

**Three axes produced no threshold, and that is the finding rather than a gap.** Skew held at
10°, underexposure held at 20% brightness, and contrast held at factor 0.05 — the engine reads
through all three. So the standard *reports* those metrics and refuses nothing for them; a floor
drawn where a curve never fell would be an arbitrary number, which is what §33.1 item 1's own
insistence on standardising capture quality is meant to avoid. The whole experiment costs about
**$0.57** on the production S0 tier (57 pages at $10/1,000).

**Acquisition requirements for the scanning operation.** These are the ask of the operator, and
each maps to a check the standard applies:

1. **Resolution** — scan or photograph so the page's long edge clears the floor in `capture.py`
   (well above the pipeline's own 200-DPI render, so the render never becomes the limiting
   factor). Do not upscale a smaller capture to pass: an upscale adds pixels and no information,
   and the sharpness check sees through it.
2. **Framing and orientation** — the page fills the frame, upright. EXIF orientation is applied
   automatically, but a capture that arrives rotated *and* cropped loses content at the edge.
3. **Lighting and contrast** — even, diffuse light; no shadow across the page, no flash hotspot.
   Measured, the engine reads through all three (contrast to factor 0.05, underexposure to 20%
   brightness with fidelity intact), so the standard reports the metrics and refuses on none of
   them — the ask stands for legibility and for the human reading the page, not as a gate.
4. **Focus** — worth an explicit instruction because it is invisible to every size check: a large
   out-of-focus capture passes every dimension and reads as nothing, so the sharpness floor is
   the one that catches it.
5. **Compression** — lossless (PNG/TIFF) or high-quality JPEG. A lossy capture is checked against
   a bytes-per-pixel floor; a lossless one is not, because flat paper compresses to almost
   nothing without losing a character.

**Boundaries of preprocessing.** The ingestion path corrects orientation from EXIF, puts a
transparent picture on white, shrinks one past 40 megapixels to that size and strips metadata; it
does **not** deskew, descreen, binarise or otherwise resample a page that clears the resolution
floor. Each is destructive and its effect on recognition was never measured, and §10.3.2's branch
means a born-digital page never reaches the OCR path to be damaged by one. A capture that needs
those transforms is a capture to re-acquire — which is what `retry` says.

**Where it is applied, and where it deliberately is not.** The standard governs the **scanning
operation's acquisition**, which is where §33.1 item 1 puts the irreversible decision. It is
**not** wired as a hard gate on a student's upload: refusing a student's photo at the door is a
user-visible product change, and §8.2 keeps that with the founders rather than in this change. The
assessment is available to any caller that wants it.

### The prefix cache — region B reordered, 2026-09-22

**What changed:** retrieved passages are now emitted *after* the conversation history,
immediately before the question. They used to sit in front of it, which invalidated the
whole history on every grounded turn.

**Measured A/B against the live route**, same 10-turn grounded conversation both ways
(`tools/prefix_cache_layout.py`, `eval/economics/cache_layout.json`):

| | before | after |
|---|---|---|
| cached share | 5.9% | **44.9%** |
| uncached input per turn | grows +949/turn | **flat at 4,040** |
| input cost | — | **30.6% less** |
| conversation cost scales as | O(n²) in turns | **O(n)** |

**What to watch.** `cached_input_tokens` on the cost stream is the live signal. Cache share
should now *rise* with `thread_depth`, not fall — `tools.ledger --report depth` prints
`cached_share` per band for exactly this. A band series that falls with depth means
something has been emitted in front of the history again, and the test that pins it is
`test_retrieved_passages_are_emitted_after_the_history_they_would_invalidate`.

**What this did not change:** the peg, which was measured under the old layout. The peg is
itself gone since 2026-09-27 — every turn is charged its exact cost, so a cheaper layout is
now a lower charge rather than a wider margin.

### The credit model — a fixed-dollar credit and an exact charge, 2026-09-27

**1 credit = $0.001 of cost, and every action is charged exactly what it cost** at the
catalogued price of the model and vendors that served it (§18.3). There are no weights, no
peg, no `w_aux` and no safety margin: `CREDIT_WEIGHT_*`, `CREDIT_COST_USD` and every
`INFERENCE_*_PRICE_PER_MILLION` / `VENDOR_PRICE_*` variable are gone, and a price lives only
in `eulen/accounts/pricing/catalog.toml`. **Remove those variables from every environment**; the
application no longer reads them.

| | Idle | Plus | Pro | Max |
|---|---|---|---|---|
| General 5h / 5d | one free session | 124 / 405 | 281 / 914 | 422 / 1,374 |
| Web search 5h / 5d | one free session | 14 / 48 | 28 / 97 | 54 / 181 |
| Absorbed budget / 5d | n/a | 48 | 48 | 68.7 |
| Worst 31 days | $0.75 once per account | **$4.46 of $7.42** (60.07%) | **$9.18 of $14.92** (61.53%) | **$14.65 of $29.92** (48.98%) |

Idle is one free session per account, one chat turn with its files, then the paywall, under a $0.75 cap on everything it costs (architecture §32.110). The paid figures are against each plan's lowest monthly revenue, its annual price over twelve, inside each plan's ceiling: 62% for Plus and Pro, 49% for Max (`EULEN_PLANS_AND_PRICING.md`, architecture §32.107). `uv run --frozen python -m tools.cost_ceiling` reprints them. **Stripe's prices must be exactly $9/$89, $19/$179 and $39/$359**, in US dollars, recurring once a month or once a year as their slot says, and active: a plan whose Stripe price is anything else is withheld from the pricing view, refused at checkout (`billing_unavailable`) and never charged as a seat fallback, and the error log line `A Stripe price is not the plan it is configured as; it is not sold` names the price id and what differs. The overage price must be an active one-off price in US dollars, or overage purchases are refused (`The Stripe overage price cannot be sold`).

**Three things to know operationally.**

1. **A price change is a catalog entry, never a deploy-time edit.** Append a new entry with
   a later `effective_from`, run `python -m eulen.accounts.pricing --lock`, and deploy
   *before* it takes effect. Readiness reports a model whose price is about to lapse, and a
   process whose configured model has no price refuses to start.
2. **Balances go negative, and that is the design** (architecture §32.155). An action starts while
   both windows of its pool have something left and is charged what it cost once it has finished, so
   a long one takes a window below zero, and nothing more starts until the refill has covered the
   deficit. At most three actions run at once per student, and ten files being read
   (`METERING_MAX_CONCURRENT_UPLOADS`), so that many charges at most land on a window that had
   something left. A negative balance is not a bug.
3. **Overage needs four more Stripe webhook events** — `checkout.session.async_payment_succeeded`,
   `charge.refunded`, `charge.dispute.created` and `charge.dispute.closed` — enabled on the
   endpoint beside the existing ones (§6's Stripe secret is unchanged). Without them a
   delayed payment is never granted and a refund or chargeback takes nothing back.

**The Tinybird datasource needs eleven columns** for the whole stream to land: the seven
below, the three §25.3 conversation dimensions, and `post_turn` — `provider`, `model`,
`price_version`, `attribution`, `cause`, `estimated`, `audio_seconds`, `thread_depth`,
`language`, `passage_count`, `post_turn` (`eulen/accounts/events/tinybird.py`). Add them before
deploying; an append the datasource rejects is lost from the analytical copy, and the nightly
reconciliation will say so. `post_turn` is what marks a row as work done after its turn's answer
and charged to that turn — the memory judge, the title and the memory embeddings — because the embedding shares
its purpose with an upload's chunks, which belong to the turn that uploaded them. Declare it
as a boolean or numeric column (`Bool` or `UInt8`) receiving the row's JSON `true`/`false`, the
shape `estimated` already has: `tools/ledger.py --report overhead` reads it as
`coalesce(post_turn, 0) = 1`, and a `String` column would make that read fail on a type
mismatch — the report then says it could not measure, rather than reporting that no post-turn
work happened.

### Company-borne cost — what to set at each vendor, and when to raise a ceiling

Architecture §18.11 is the register: every paid dependency, how it bills, who bears it and
what bounds it inside Eulen. What bounds it **outside** Eulen is set here, once per
environment, because those are the limits that still hold when Eulen's own process does not.

| Vendor | Set | Why |
|---|---|---|
| **DeepSeek** | Keep the account's balance near 30× `SPEND_CEILINGS_USD["deepseek"]` a month, never far above it | The last stop if the fuse cannot count (Redis down): DeepSeek answers `402` (insufficient balance) when it runs out (`eval/launch/deepseek_pricing.json`) |
| **Model gateway (OpenRouter)** | The account's own spending bound near 30× `SPEND_CEILINGS_USD["openrouter"]` a month | The same last stop for the embedding, transcription, page-embedding and rerank calls |
| **Firecrawl** | **Standard** (founder-confirmed 2026-10-06: 100,000 credits a month, 25 concurrent browsers, $5 per 2,000 extra credits), then `tools.firecrawl_plan` (below); auto-recharge **on** with a monthly cap near the plan fee | The Free plan cannot buy credits and answers `402` past 1,000 a month; auto-recharge off does the same at the plan's end; uncapped, it is unbounded. **Eulen holds itself to Free's limits whatever the plan** (`pacing.py`), so the vendor's own limits are never what stops it |
| **Browserbase** | Nothing, unless `BROWSER_CDP_URL` is set: no deployment path in this repository sets it, and the code names no vendor (a generic CDP URL through Playwright), so Browserbase is a dormant option and not an active dependency. If it is ever set: project session timeout **60 seconds**, keep-alive off | The vendor has **no caps and no cut-offs**, and a session a crashed process leaves open otherwise bills for up to six hours |
| **Brave** | The dashboard's monthly usage limit near 30× its daily ceiling | Pay-as-you-go, like the next row |
| **Tavily** | Pay-as-you-go with a monthly limit near 30× its daily ceiling; production key | Development keys are held to 100 requests a minute |
| **Azure Document Intelligence** | An Azure budget alert on the resource | Book-library runs are large and planned — alert, do not cap |
| **Redis (Railway)** | The Railway Redis service, private network only, `appendonly`, `noeviction`, `maxmemory` set — the runbook is *Redis: Railway's own instance* below. If Upstash is ever used again: pay-as-you-go **with a monthly budget** | Upstash bills every command and **a streamed answer is about two commands per token**; on Railway the cost is the instance's resources |
| **Resend** | Pro (founder, 2026-10-06: 50,000 emails a month, no daily limit, $0.90 per 1,000 extra) | Resend's default 10 requests a second per team is not a plan limit; the mailer waits out a `rate_limit_exceeded` `429` twice and drops the email only after that, because the in-app notification already stands |
| **Railway** | Pro; replica counts in *Vendor plans* below | Pro allows 42 replicas of up to 24 vCPU and 24 GB each; the numbers that bind are Postgres connections and Redis commands, not Railway |
| **Supabase Auth** | None to set: self-hosted since 2026-10-07 (identity section below), so there is no Supabase project, plan or spend cap; its cost is the Railway service, database and volume it runs on | Eulen reads the service for nothing but its JWKS document; sign-up, sign-in, e-mail verification and OAuth are the clients' calls to it, outside this repository. What *is* the founders' to set: the service's `SENTRY_DSN` and the provider credentials in `vendors/supabase_auth/README.md` §2 |
| **Sentry** | Spike protection and a spend cap | An error loop otherwise bills per event; Eulen's own volume is a few error-level log lines (§25.3 breaches, a tripped fuse, a failed job), and an exhausted quota drops events without affecting a request |
| **Stripe** | Radar's default rules; the four overage webhook events above | A dispute costs $15 on receipt, never returned, and $15 more if countered, returned only if won; a lost one ends that account's overage purchases |

**The spend fuse's ceilings** (`SPEND_CEILINGS_USD`, a JSON object of dollars per UTC day)
are sized so one runaway day costs at most about a month of the plan the account runs on;
the table and the reasoning are in `config/base.py`. **Raise one when the business grows
into it, not when it trips**: a warning on an ordinary day means the ceiling is near what
the product now legitimately spends. For `deepseek` the ceiling should stay above the
paying cohort's worst day. The per-student figures this used to quote ($0.48 per Pro
student, $0.16 per Plus student) were computed at the previous provider's price; DeepSeek's
peak rates are five times its input and about seven times its output rate, so they must be
re-derived before the ceiling is sized against them.

**The storage allowance** (`STORAGE_ALLOWANCE_BYTES`, 5 GB) is confirmed product policy
(founder, 2026-09-28): one allowance per account across chat attachments and Library uploads,
counted once per distinct file, the same on every plan and never an upgrade prompt. A file
removed from the Library is kept (§4.6) and paid for, and stops counting (founder, 2026-12-25), so
a student can make room and what the bucket holds can pass the sum of the allowances. How fast is
bounded by `LIBRARY_UPLOAD_RATE_LIMIT_PER_HOUR`. Bringing a removed file back needs room for it.

**Firecrawl's price follows the account's plan — check it whenever the plan is chosen or
changes, and monthly beside the invoices:**

```
uv run --env-file .env python -m tools.firecrawl_plan
```

It reads the account's monthly allotment from Firecrawl's usage endpoint and compares the
plan's extra-credit price ($5.00 per 1,000 on Hobby, $2.50 Standard, $2.00 Growth, $1.00
Scale) with the catalog's. Exit `0` matched; `1` **underpriced** — students are charged less
than a credit costs: append an entry at the plan's price today; `2` overpriced — append one
at the plan's price, effective from the day the account moved onto it; `3` unmeasured (no key,
or an Enterprise allotment: catalogue the contract price); `4` the Free plan, which cannot buy
credits and must not serve production. The account is on Standard (founder, 2026-10-06), so
the catalog carries an entry at Standard's $2.50 per 1,000 from 2026-10-08 — **deploy it before
then**; until it takes effect the catalog is at Hobby's $5.00, which no self-serve plan exceeds.
Run the tool once after the deploy: it should exit `0`.

### Vendor plans and the limits they set — verified 2026-10-06

What each production vendor's own pages say its plan allows, what Eulen assumes, and where they
meet. Plans are the founders' (2026-10-06); every limit is from the vendor's primary page or a
live response read that day; the sources are listed at the end of this section.

| Vendor | Plan | The limits that matter | Eulen's setting | Verdict |
|---|---|---|---|---|
| DeepSeek (chat) | Pay-as-you-go, prepaid balance (founder, 2026-11-07) | **2,500 concurrent requests** per account for `deepseek-flash`, counted from send until the response completes, `429` above it; keep-alive lines while a request waits, and the connection closed if inference has not started within 10 minutes; context 1,048,576 and `max_output_tokens` 393,216; levels `low` / `high` / `max` declared by `/models`, `none` switching thinking off (`eval/launch/deepseek_api_contract.json`) | `INFERENCE_MAX_CONCURRENCY` 400 (`config/base.py` says why it stays below the limit); output bounds `none` 16k / `low` 16k / `high` 96k / `max` 128k; spend fuse $150 a day | Measured live by the hold calibration (`eval/economics/holds_deepseek/`); the concurrency limit is DeepSeek's documented figure |
| Model gateway — OpenRouter (embeddings, transcription, page embeddings, rerank) | Pay-as-you-go | No concurrency limit documented; a model may be served by more than one upstream (Whisper by two, `eval/launch/openrouter_pricing.json`) | Spend fuse $25 a day; audio 200 MiB | **Open** — not measured live. **The 200 MiB audio cap was proven on the previous provider's route** (`eval/launch/whisper_limits.json`, 2026-10-06) **and is unproven on the gateway's**; probe it before relying on it |
| Azure Document Intelligence | S0 | 15 analyze/s, 500 MB, 2,000 pages, **50 to 10,000 px per side** | One page per call; pages reduced to 10,000 px a side before they are sent | **Closed** |
| Brave | Search | 50 requests/s, $5 per 1,000, `q` up to 600 characters and 75 words, `count` up to 20 | 5/s; queries ≤ 400 characters; ≤ 8 results | **Closed** |
| Firecrawl | Standard (held to Free) | Standard: 500 requests/min, 25 browsers, 100,000 credits. Free: 10/min, 2 browsers, 1,000 credits | The Free figures, in code | **Closed** |
| CORE | Not established | Anonymous 100 tokens a day / 10 a minute; personal 1,000 / 25; academic outside a supporting institution 5,000 / 10 | 10 a minute, 500 calls a day | **Closed at the lowest tier**; raise when a tier is named |
| Resend | Pro | 10 requests/s per team; 50,000 a month; no daily limit; overage capped at 5× | A send at a time per job, two re-asks on `rate_limit_exceeded` | **Closed** |
| Redis | Railway's own service (replaces Upstash pay-as-you-go: 10,000 commands/s, $0.20 per 100,000) | None imposed; a node does 70,000 to 180,000 operations a second (redis.io); resources bill at RAM $10/GB-month, CPU $20/vCPU-month, volume $0.15/GB-month | AOF every second, `noeviction`; private network | **Closed** — see the decision record below |
| Railway | Pro | 42 replicas a service, 24 vCPU and 24 GB each; a request lasts up to 15 minutes if bytes keep flowing, 5 minutes idle; 10,000 connections and 11,000 requests/s a domain | Replicas below; SSE keep-alive every 15 s and `Last-Event-ID` reattachment | **Closed** |
| Railway Postgres | The template's own | `max_connections` 100 by default, 3 reserved for superusers (PostgreSQL docs); the template carries no pgvector (Railway docs), so the pgvector template is required | Pool of 5, overflow of 5 and 3 kept apart a process | **Closed with the sizing below** |
| Supabase Auth (self-hosted) | None: Eulen runs it, so there is no vendor plan. A Railway service, its own Postgres and a volume | GoTrue's own sign-up, sign-in, refresh and email limits are raised to 100,000 (`GOTRUE_RATE_LIMIT_*`) because a campus shares one address, and the backend's per-principal limit (§6.4) is the one that binds; `GOTRUE_RATE_LIMIT_VERIFY` is 60 (a burst of 30), because it is what stops a client guessing a one-time code, and every per-client limit counts from `X-Real-IP` (`GOTRUE_RATE_LIMIT_HEADER`) — unset, as it was until 2026-12-04, GoTrue limited nothing per client. Measured on a 2 vCPU container with a 1 vCPU Postgres: about 20 sign-ins/s and about 13 refreshes/s, **Postgres-CPU-bound** (`eval/identity_bakeoff/`) | `IDENTITY_JWKS_CACHE_SECONDS` 600; the rotation's overlap is derived from it | **Closed** in CI on the image this repository builds; **not yet deployed to Railway** — see the identity section below |
| Sentry | Not needed | Developer 5,000 errors a month; Team and Business 50,000; quota exhaustion drops events | Traces off; scrubbing unconditional | **Closed** |

**Streamed answers and Redis — the one finding that changed a plan.** Every provider delta,
answer *and* reasoning, is appended to a Redis Stream and its expiry refreshed: **two commands per
event** (`chat/streaming.py`), and the provider streamed "token by token" (the previous provider's streaming docs, when this was decided). The
production-path evidence (`eval/thinking`) has a default-dial turn average 5,302 output tokens, so a
turn is about **10,600 commands: $0.021 at $0.20 per 100,000, against about $0.0011 of inference**.
At the two hundred streams the previous provider admitted, at a median 32 tokens a second each, the
stream alone is about 12,900 commands a second against Upstash's cap of 10,000 — Redis would
saturate near 155 simultaneous answers, before the provider did. Two things move it without
leaving a per-command provider: a fixed plan (a flat fee, but the same 10,000 commands/s cap) and,
in code, coalescing deltas into one stream entry per 50 to 100 ms with the `XADD` and `PEXPIRE`
pipelined. The founders chose the third way, which removes the per-command price and the cap
together: Redis on Railway (below). An idle interactive worker would have cost too: ARQ polls once per `INTERACTIVE_WORKER_POLL_DELAY_SECONDS`
(code default 0.05 s, so 20 `ZRANGEBYSCORE`s a second, about **$104 a month a replica** on
pay-as-you-go); at 0.25 s it is about $21, for at most a quarter of a second more before a turn
begins.

### Redis: Railway's own instance, not Upstash — the decision and its runbook (2026-10-06)

**Decision.** Run Redis as a Railway service beside Postgres (the official `redis` image, version
pinned, on the private network) and retire Upstash. The founders asked for the objectively stronger
architecture, preferring this one; the evidence below is why it is also the stronger.
`REDIS_URL` is the only coupling, so Upstash stays a drop-in fallback.

| | Upstash pay-as-you-go | Railway Redis (this decision) |
|---|---|---|
| **Cost of a streamed turn** | About 10,600 commands ≈ **$0.021** at $0.20 per 100,000 (two commands per token, §7.5), against $0.0011 of inference: 1,000 turns a day is about **$640 a month**, 10,000 about $6,400 | **No per-command price.** Billed on resources used: RAM $10 per GB-month, CPU $20 per vCPU-month, a volume $0.15 per GB-month (docs.railway.com/pricing/plans); a 2 GB instance with a 5 GB volume at launch scale is about **$25 a month** |
| **Idle polling** | $104 a month for each interactive worker at the code's 0.05 s poll | The same polls cost a few percent of a core |
| **Throughput** | **10,000 commands a second, a hard cap** on every plan below $800 a month; reached at about 155 simultaneous streams | None imposed. One Redis node does 70,000 to 180,000 operations a second unpipelined (redis.io benchmarks) and the uncoalesced stream peak is 12,900 |
| **Latency** | A TLS round trip to a provider region | Railway's private network, in-region and unmetered: "lower latency", "no egress costs" (docs.railway.com) |
| **Fidelity to CI** | Not what the suite runs: CI is `redis:8-alpine`, and the gate's Lua uses `TIME` inside scripts | **The same engine CI runs**, so what the suite proves is what production does |
| **Persistence** | Replicated on every paid plan; encryption at rest, multi-zone and an uptime SLA only with Prod Pack at **$200 a month** a database | AOF on the service's volume: with `appendfsync everysec` "you can only lose one second worth of writes" (redis.io persistence); volume backups are native (docs.railway.com/volumes/backups) |
| **Reliability** | No SLA below Prod Pack | A single container that Railway restarts and re-attaches to its volume; Sentinel high availability (a primary, replicas and HAProxy) is a one-click conversion later, on a pinned `redis:7` or `redis:8` image (docs.railway.com/databases/redis-ha) |
| **Scaling** | Plans to 500 GB, but 16,000 commands a second at the very top | Vertical to 24 GB and 24 vCPU a replica on Pro; sharding is not offered, so the ceiling is a node's ~100,000 operations a second, about eight times today's peak |
| **Operation** | Managed | **Unmanaged**: image upgrades, `maxmemory`, backups and monitoring are ours (docs.railway.com/databases/redis calls the template "unmanaged") |

**Why the weaker managed reliability is acceptable here.** Redis is not the system of record
(§4.4): a credit balance is mirrored in Postgres and re-read when Redis is unreachable, rate
limiting and vendor pacing fail open, a lost generation stream costs a student the live view
(the answer is written to `messages` when the turn finishes), the due-work table is Postgres, and
`sweep_stalled_turns` closes a turn Redis forgot (§5, "Redis is unreachable"). What a lost
instance costs is minutes of degraded service, which a restart on the same volume recovers; what
Upstash's per-command bill costs is paid on every turn.

**The one thing the code had to change.** `RedisConnection` refused any `redis://` URL in
production, because the TLS rule assumed a public provider. Railway's private network is
Wireguard-encrypted, so a `*.railway.internal` host now passes, and every other `redis://` host —
Railway's public TCP proxy, a loopback, a name that merely contains `railway.internal` — is still
refused (`eulen/data/redis.py`, `tests/eulen/data/test_redis.py`). **Never put the public proxy URL
(`REDIS_PUBLIC_URL`) in `REDIS_URL`.**

**Runbook, once per environment.**

1. In the Railway project, add the Redis template, set its image to a **versioned** official tag
   (`redis:8`), and attach a volume (5 GB is generous: the working set is streams that expire an
   hour after completion). Leave **public access off**.
2. Set the start command to
   `redis-server --requirepass $REDISPASSWORD --appendonly yes --appendfsync everysec
   --maxmemory 1500mb --maxmemory-policy noeviction`, with `maxmemory` about three quarters of the
   memory the service is allowed. `noeviction` is deliberate: the queues and credit buckets must
   never be evicted to make room, and a full instance refusing a write is an honest failure that
   `/health/ready` reports. A custom start command blocks the one-click HA conversion until it is
   reset to the template's default, so decide HA first if it is wanted at launch.
3. On every service that reads it, set `REDIS_URL=${{Redis.REDIS_URL}}` as a reference variable, so
   a rotated password follows; the template's own `REDIS_URL` is the private-network address
   (docs.railway.com/databases/redis-ha), and it must be that one and never `REDIS_PUBLIC_URL`. A
   legacy Railway environment resolves private names to IPv6 only; the clients connect outbound,
   which works over either, so nothing else changes.
4. Provision it **before** the first deploy that sets `REDIS_URL`; a service whose Redis is
   unreachable boots and reports `failing` rather than refusing to start (§2).
5. Watch `used_memory` against `maxmemory` for the first week (a streamed turn is about 100 bytes
   an event; sixty-minute retention makes it the dominant key), and take a volume backup before
   any image upgrade.

**What would reopen this.** Peak streams beyond roughly 1,000 a second of events per node (coalesce
deltas into one stream entry per 50 to 100 ms first, which divides the load by 3 to 6 and is a
code change this decision does not need), a need for a multi-zone SLA, or an operator who would
rather not run a database. Each is answered by Sentinel HA or by pointing `REDIS_URL` back at a
managed provider.

### A Redis for harness runs

**Rule.** Every harness in `tools/` takes its Redis through `tools.scratch.harness_redis`, which
refuses a `REDIS_URL` that is not on this machine (`SharedRedisError`) before any command is
sent. CI already uses a service container at `127.0.0.1`, so nothing changes there. Locally, run
the server described under "Running it locally" and point `REDIS_URL` in the env file you pass to
`uv run --env-file` at it. This is the same rule `ScratchDatabase` keeps for Postgres: a harness
run never touches shared working data.

**Why: a harness exhausted the shared instance's quota.** On 2026-10-21 a gold generation
(`tools.gold_answers`) ran against the shared development Upstash database. That database has a
500,000-command monthly cap and is shared with Track A. The generation used up the cap
part-way through, and every write by every user of the instance was refused (`max requests
limit exceeded`) until its next period. Development moved to a new Upstash database on
2026-10-22.

**Where a turn's commands go.** A local server counted about 63,500 commands for 112 gold
pairs, roughly 570 a turn. Sampled on 2026-10-22, the bulk is:
- the generation stream, an `XADD` and a `PEXPIRE` for every streamed event;
- admission control, on every model call;
- the credit buckets, read, written and expired on every charge.

That is the product working as designed. Railway's own instance (above) bills resources, not
commands. The rule therefore only keeps load off instances that bill by the command, or that
other people share.

**Running it locally.**
1. Download the `redis-windows/redis-windows` 8.10.2 msys2 zip into an empty directory. Its
   published SHA-256 is `7c8cebd50347eaa1d9e784da842ed47a4f33394637835531d6614777b950ee85`.
2. Run `redis-server.exe --bind 127.0.0.1 --port <port> --save "" --appendonly no
   --protected-mode yes`.
3. Use a database index of your own (`redis://127.0.0.1:<port>/14`) when another session's
   server shares the machine.

### Identity: self-hosted Supabase Auth (2026-10-07)

**What it is.** Eulen's identity provider is `supabase/auth` (GoTrue) v2.197.0, run as one Railway
service from `vendors/supabase_auth/image/Dockerfile` with a Postgres of its own and a volume at
`/var/lib/auth`. It was chosen by measurement, not preference: against Eulen's own verifier it met
**25 of 25** contract checks, against Logto OSS's 23 and Keycloak's 21, identically in three clean
runs (`eval/identity_bakeoff/report.md`). The runbook for operating it — provisioning, startup, rotation,
recovery, upgrade, diagnosis — is `vendors/supabase_auth/README.md`; this section is what the rest of
the operation needs to know. The database is Railway Postgres and is not this service's: the identity
service has its own database (the refresh grant costs about twenty transactions, and a sign-in storm
should not queue against Eulen's own queries), and **this backend never reads it and never calls its
admin API**.

**Status, stated exactly.** Proven in CI on the image this repository builds: the 25 contract checks
against the built artifact, started by the shipped entrypoint (`identity-deployed.yml`, run
37710952602); the rotation against a live GoTrue, 14 of 14 claims, 1,678 refreshes and zero failures
across a full rotation (`rotation-proof.yml`, run 37710952571). **On Railway since 2026-12-28:** the
service runs in `production` as `auth` and serves one ES256 signing key at `https://auth.eulen.ai`.
Nothing else below is recorded as observed on Railway itself.

**Who calls it, and for what.**

| Flow | Who calls it | Depends on it? |
|---|---|---|
| Sign up, sign in, password reset, Google, Apple, Facebook, Microsoft and X OAuth, e-mail confirmation, refreshing an access token | **The client apps**, directly. This backend has no route for any of them (`accounts/router.py`: "no signup route, no sign-in route, no password-reset route and no OAuth callback") | Yes — nobody can obtain a token without it |
| Every request outside `PUBLIC_PATHS` (`eulen/accounts/dependencies.py`) | **The backend**, once per ten minutes, or every 30 seconds while a refresh fails or a token names a key it does not hold: it fetches the JWKS (`<issuer>/.well-known/jwks.json`), caches it, and verifies each bearer token locally (signature, `exp`, `aud`, `iss`) | Only through the cached key set: an outage blocks sign-in and refresh but **does not stop a student whose token is still valid**, and a failed JWKS refresh keeps using the cached keys |
| First request of a new student | The backend creates the account from the verified token's `sub` and `email` (`accounts/dependencies.py`), after the abuse ladder (§6.3) | Reads two claims, nothing more |
| Every account email — sign-up confirmation, password reset, sign-in link, email change, reauthentication code | **The identity service calls the backend**: `POST /webhooks/account-email`, signed with the shared Standard Webhooks secret (§32.115). The backend renders the message in the student's language and sends it through Resend | **Yes, in reverse** — a backend that cannot answer within five seconds, or cannot send, fails the student's sign-up or reset request (they retry); no token is minted without its email |
| `/health`, `/webhooks/stripe`, `/webhooks/dodo`, `/webhooks/account-email`, `/internal/*`, the Zotero and Mendeley callbacks, `/v1/notifications/unsubscribe` | Nobody with a bearer token | **No** — signature-authenticated, no token (`PUBLIC_PATHS`) |
| `GET /v1/plans` | The marketing site's pricing page, and anyone | **No** — public by design, reads no token and no account, counted per address (`PUBLIC_PATHS`) |
| Chat, library, billing, memory, agent, everything student-facing | Nobody directly | Transitively: each needs the principal above |

**The four backend settings** must agree with the service's, byte for byte, and `worker-scheduled`
needs them as well as `api` (the watch reads `IDENTITY_JWKS_URL`):

| Backend | Service | Must be |
|---|---|---|
| `IDENTITY_ISSUER` | `GOTRUE_JWT_ISSUER` | equal, no trailing slash. Self-hosted GoTrue serves at the root, so this is the service's own origin — **not** hosted Supabase's `…/auth/v1` |
| `IDENTITY_AUDIENCE` | `GOTRUE_JWT_AUD` | equal (`authenticated`) |
| `IDENTITY_JWKS_URL` | — | `<issuer>/.well-known/jwks.json` |
| `IDENTITY_JWKS_CACHE_SECONDS` | — | 600; the rotation's key overlap (4260 s) is derived from it |

**What the entrypoint guarantees before it serves** (each is a test in `tests/vendors/supabase_auth/`
and a gate in the deployed run, not a dashboard setting to remember): asymmetric signing keys only
(Eulen refuses HS256); an `email_verified` claim from the Custom Access Token hook (without it §4.15
leaves every account unable to spend a credit); the hook enabled; every sign-in provider stated on or off, and one that is on fully configured, or the
container refuses to start (the clients offer Google and Facebook, so those two are on; Apple,
Microsoft and X are off and need no credentials); every account e-mail handed to the backend's send-email hook — the hook on,
its URI and a Standard Webhooks secret present, any `GOTRUE_SMTP_*` transport refused (§32.115); Turnstile's secret required when the captcha is on; a password change from a session created more than 24 hours ago refused until the student enters the code `GET /reauthenticate` emails (`GOTRUE_SECURITY_UPDATE_PASSWORD_REQUIRE_REAUTHENTICATION=true`, founder decision 2026-12-07 — set it on the identity service before this change reaches its branch, or the rebuilt service refuses to start); per-client limits counted from `X-Real-IP` (`GOTRUE_RATE_LIMIT_HEADER`, which Railway's edge overwrites with the connecting address — measured 2026-12-04 — and without which GoTrue limits nothing per client), and a one-time code whose length, life and verify limit keep one client's chance of guessing it at or under one in a thousand (`config/auth.env.example`; ten digits, an hour, 60 guesses per five minutes after a burst of 30); the owner's database credentials gone from
the environment before the service starts; `GOTRUE_JWT_KEYS` and Apple's client secret and team key removed from
the environment so that files on the volume are their only source.

**Rotation is automatic and needs no restart.** GoTrue is started with `--config-dir <volume>/config`;
the rotation engine writes the key set and Apple's client secret there, and GoTrue's reloader swaps its
configuration in place. Signing keys move publish → promote → drop with an overlap of 4260 s; with
Apple sign-in on (it is off today), its client secret is re-minted seven days before its thirty-day life ends and checked before it is written;
a rotation that the running service is not observed serving is rolled back automatically, unless it
withdrew a key (`apply --retire`): that key is never put back, and restarting the service is what
makes it stop trusting one it has not let go of. The container
runs the engine hourly itself, because the state it reads is on a volume only that container can see.
**The backend's scheduler therefore cannot run the rotation**, and giving it a way to would add a
control surface to the service that signs every token; what the scheduler does instead is
`watch_identity_provider` (§3), the independent check on the one thing it can see.

**Alarms.** The container writes an error line and, when `SENTRY_DSN` is set, a Sentry message for a
failed rotation or a credential inside its alarm margin. **Set `SENTRY_DSN` on this service:** a failed
rotation is seen first from inside, and Apple's client secret, where Apple is on, is published nowhere, so its expiry is visible only from inside, and without a DSN the
alarm is a line in the platform's log that nobody is paged by. `status` exits 2 on an alarm, so a
monitoring script can use it too.

**Admin API.** `GOTRUE_JWT_SECRET` is the credential for admin-API tokens only, and the rotation keeps an
HS256 entry for it in the key set (never published). The admin API is how a student's identity record is
deleted on an erasure request; the backend does not call it.

**Account email (§32.115, founder decision D20).** The identity service sends no mail. GoTrue hands
every account message to the backend's hook, which renders it — designed HTML and plain text, in the
student's language — and sends it through Resend. The contract and the upstream evidence are
`vendors/supabase_auth/README.md` §8; what an operator needs is here.

*Configuration.* On `api`: `ACCOUNT_EMAIL_HOOK_SECRETS` (generated as in §6), `CLIENT_ORIGIN` (the
web app's origin — `https://app.eulen.ai` in production, `https://app-staging.eulen.ai` in staging,
never the marketing site's — equal to the identity service's `GOTRUE_SITE_URL`; every mail link is
`<CLIENT_ORIGIN>/verify`), `EMAIL_API_KEY` and `EMAIL_FROM_ADDRESS` (`Eulen <no-reply@<domain>>`,
an address on the Resend-verified domain). A production `api` **refuses to start** without all four
(`RequiredExtensionError: account_email`). On the identity service:
`GOTRUE_HOOK_SEND_EMAIL_ENABLED=true`, `GOTRUE_HOOK_SEND_EMAIL_URI=https://<api origin>/webhooks/account-email`
and `GOTRUE_HOOK_SEND_EMAIL_SECRETS` (the same value as `api`'s); keep `GOTRUE_SMTP_MAX_FREQUENCY=1s`
and **delete** `GOTRUE_SMTP_HOST`, `_PORT`, `_USER`, `_PASS`, `_ADMIN_EMAIL`, `_SENDER_NAME` and
`GOTRUE_MAILER_URLPATHS_*` — its entrypoint refuses to start while any of the SMTP ones remains.
The hook must be `https`: GoTrue accepts plain `http` only for a loopback host.

*Order of the first deployment — committed by founder decision D24 (2026-11-28).*

1. **Deploy `api`** with its four settings: `ACCOUNT_EMAIL_HOOK_SECRETS`, `CLIENT_ORIGIN`,
   `EMAIL_API_KEY`, `EMAIL_FROM_ADDRESS`.
2. **Verify it is ready**: `/health` answers and the startup log carries no
   `RequiredExtensionError: account_email`.
3. **Update the identity service's configuration**: `GOTRUE_HOOK_SEND_EMAIL_ENABLED`,
   `GOTRUE_HOOK_SEND_EMAIL_URI`, `GOTRUE_HOOK_SEND_EMAIL_SECRETS`.
4. **Remove the obsolete email settings**: every `GOTRUE_SMTP_*` except `GOTRUE_SMTP_MAX_FREQUENCY`
   (and `GOTRUE_MAILER_URLPATHS_*`).

An identity service whose hook points at an `api` that is not yet serving it fails every sign-up
until it is, which is why `api` comes first. Both services
build from this repository (§1, *The settings of each Railway service*; the identity service
watches `vendors/supabase_auth/**`), so **set both services' variables before the change reaches the
branch they deploy from**: a rebuilt identity service without the hook variables refuses to start
(exit 64, the variable named), which keeps the previous deployment serving but is an alarm nobody
needs.

*Acceptance gate — mandatory, founder decision D24 (2026-11-28).* Real email delivery is not
enabled until all three pass. **None has passed yet** (2026-12-28): only the domain-record half of
(c) is done. `eulen.ai` is verified at Resend, with click and open tracking both `false`. Rendering,
real delivery, the byte comparison of links, the wrong secret and the log search have not been run:

- **(a) Rendering** verified in Gmail, Outlook and Apple Mail (check 2 below).
- **(b) Real delivery through Resend** verified (check 2 below: messages actually arrive from
  `EMAIL_FROM_ADDRESS`).
- **(c) Link tracking disabled**, with proof that links are not rewritten and one-time tokens are
  not exposed (check 1 below, plus the received messages' links compared byte for byte with
  `<CLIENT_ORIGIN>/verify?token_hash=…&type=…`, and check 4).

*Acceptance checks, once, before the first student signs up, and again after any change to the
sending domain or the mail provider:*

1. **Click and open tracking are off for the sending domain.** Resend has no per-message switch
   (`resend.com/docs/api-reference/emails/send-email` documents none); tracking is a domain setting
   (`resend.com/docs/api-reference/domains/update-domain`: `click_tracking`, `open_tracking`), and a
   tracked link would carry the one-time value through Resend's tracking host. Check it from the
   domain's own record — `GET https://api.resend.com/domains/<domain id>` answers `"click_tracking":
   false` and `"open_tracking": false` (`resend.com/docs/api-reference/domains/get-domain`) — and,
   if either is `true`, set both to `false` with `PATCH` on the same path before going on.
2. **A real sign-up, in each language.** Sign up once with the client in Arabic and once in English,
   to mailboxes on at least Gmail, Outlook.com and Apple Mail: each message arrives from
   `EMAIL_FROM_ADDRESS`, in its language and direction, the icon shown, the button and the full link
   both pointing at `<CLIENT_ORIGIN>/verify?token_hash=…&type=signup` (not at a tracking host), and
   following it confirms the address. Then request a password reset for one of them and follow it.
   The design spec leaves exactly this to real clients (`AuthEmail.md`, "unknowns").
3. **A wrong secret fails closed.** Change one character of `api`'s secret, redeploy, attempt a
   sign-up: it fails, nothing arrives, and the backend logs `Account email hook refused a request`
   with `hook_refusal: no_matching_signature`. Restore the secret.
4. **The log carries nothing it should not.** Search the `api` log for the run above: no
   `token_hash=`, no `/verify?`, no student address in an `Account email …` line.

*When account emails fail.* The student's request fails and they retry; nothing half-issued is left.
The backend's `Account email …` log lines name the cause without any value from the request:
`mail_outcome` (`rate_limited`, `unavailable`, `refused`, `timed_out`), `mail_status` and
`mail_error_name` (Resend's code), `email_action_type`. `refused` is an error, and reaches Sentry:
it is a configuration fault — a key Resend no longer accepts, a sender off the verified domain.
`Account email refused: Eulen does not send this type` means the identity service was asked for an
invite or a notification type Eulen does not send (README §8) — a configuration change on that
service, not a student's doing.

**Notification email (§17.4, §32.116, founder decision D22).** Every notification email — streak
milestones, task results, Council sessions, weekly recaps, usage windows and the seven-day seat
notice — is rendered in the same design as the account emails (`eulen/accounts/email_layout.py`):
designed HTML and plain text, in the student's saved language, with one **Open Eulen** button
leading to `<CLIENT_ORIGIN>/`. They are sent by `api` and the workers through the same Resend key
and sender, so the click- and open-tracking check above (check 1) covers them too.

*Configuration.* Set `CLIENT_ORIGIN` on the workers as well as on `api`, to the same value. A
process without it still sends every notification email, with the same words and no button; nothing
refuses to start, because the email is the second channel for a row the student already has in
the app. Each send carries `Idempotency-Key: eulen-notification/<notification id>`, so Resend sends
one notification once however often its delivery is re-asked within 24 hours.

*Rendering in real clients* has not been checked yet: render one notification email of each
language in Gmail, Outlook and Apple Mail alongside the account emails' check 2, before real
delivery is enabled.

*One-click unsubscribe (§32.117).* Every notification email carries `List-Unsubscribe:
<https://<API_ORIGIN>/v1/notifications/unsubscribe?token=…>` and `List-Unsubscribe-Post:
List-Unsubscribe=One-Click`; account emails carry neither. Set on `api` **and** every worker:
`NOTIFICATION_UNSUBSCRIBE_SECRETS` (generate with
`python -c "import base64,secrets;print(base64.b64encode(secrets.token_bytes(32)).decode())"`)
and `API_ORIGIN` (the API's public `https` origin, no path). A production process with
`EMAIL_API_KEY` **refuses to start** without both. Check once, with a real message: in Gmail the
"Unsubscribe" control appears beside the sender, using it turns that category's email switch off
for the account (`GET /v1/notifications/preferences`), and opening the footer link alone changes
nothing. A log line `Notification email category turned off from an unsubscribe link` names the
category for each one-click.

**Railway replicas, derived.** The constraints are the database's connections and Redis's commands,
not Railway's limits.

- **Connections.** A process holds at most 13 (`engine.py`: 5 pooled plus 5 overflow, and 3 kept
  apart for the transactions a credit admission opens inside its caller's); sessions are
  short blocks, none spanning a provider stream (checked in `chat/turn.py`). PostgreSQL's default is
  100 with 3 reserved — too few for the topology below — so **`max_connections` must be at least
  200** (`ALTER SYSTEM SET max_connections = 200;` then restart the Postgres service; each
  idle connection costs a few MB of the instance's memory): **197 usable, 185 once there is room for
  a migration and an operator**. Production has 500, stored in `postgresql.auto.conf` (2026-12-28),
  so the limit of 185 used below is conservative there.
- **Throughput.** Eulen admits 400 concurrent model calls (`INFERENCE_MAX_CONCURRENCY`, founder
  2026-11-07, beneath DeepSeek's 2,500 per account). **What binds a worker is its event loop, not
  its job count**: the capacity simulation measured an interactive worker at 85–95% of a core while
  carrying about 100 concurrent streams, and when two workers were asked to carry more, admitted
  calls sat on their own event loops holding a lease with nothing at the provider
  (`eval/launch/capacity_sim/REPORT.md` §4.2, §11.2). So a worker runs at most 100 turns
  (`INTERACTIVE_WORKER_MAX_JOBS`), four workers host every slot, and **a fifth is the headroom**: a
  crash or a restart of any one leaves all 400 slots hostable. Raising the per-worker limit
  instead was rejected — it is the measured failure, not a saving (§32.105). Launch scale is
  "hundreds of concurrent users" (§20.4), far below Railway's 10,000 connections a domain.
- **Recommended at launch — 11 processes, 143 connections at worst:**

| Service | Replicas | Why |
|---|---|---|
| `api` | 2 | Availability across a deploy; stateless; each holds one `XREAD` for every stream it follows |
| `worker-interactive` | 5 | 400 slots at 100 turns a worker is four; the fifth keeps all 400 hostable through one replica's crash or restart (above). Each adds 13 connections and a poll that costs a few percent of a core on Railway's Redis |
| `worker-post-turn` | 1 | Seconds-long jobs and Stripe webhooks, up to `INFERENCE_MAX_CONCURRENCY` at once — admission is the bound; the sweeper is the backstop |
| `worker-long-running` | 1 | Two pools, one process: ingestion, imports and exports at 10 jobs (memory) — **every attachment and Library-upload ingestion (one-hour ceiling each) is among them**, and a scanned upload holds a slot for minutes, so watch the queue depth, not the CPU; Deep Research and Council at `INFERENCE_MAX_CONCURRENCY ÷ COUNCIL_PANELIST_COUNT` (100). A second replica doubles the first pool — raise `DIAGRAM_BROWSER_MAX_CLIENTS` with it |
| `worker-scheduled` | 1 | One or two, per §1 |
| `scheduler` | 1 | A second is safe (§32.8) but adds 13 connections and a poll |
| `ingest` | 0 | Run-and-release; running it adds 13 connections, **156** with the table above, inside the 185 the raised `max_connections` leaves |

**In production today (2026-12-28) `worker-interactive` runs 2 replicas for now**, not the five above.

Scale `api` or `worker-interactive` first, and only when CPU holds above about 70 % or a queue
stays deep; re-sum the connections each time (13 a replica) and stay under 185. **Not yet measured
at 400 slots:** the simulation's evidence is at 200 slots on two workers, and the CI runner's four
physical cores cannot host five workers without contending, so a `stepped` run on a host with a
core for each process is owed before the topology is called confirmed (§32.105).

*Sources, read 2026-10-06 unless dated:* DeepSeek's pricing, rate-limit and model-list pages
(2026-11-07, `eval/launch/deepseek_pricing.json`), OpenRouter's models API (2026-11-07,
`eval/launch/openrouter_pricing.json`);
Microsoft Learn *Service quotas and limits* and *Document layout analysis* (Document Intelligence v4.0);
`brave.com/search/api`; `docs.firecrawl.dev/rate-limits` and `/billing`; `api.core.ac.uk/docs/v3`;
`resend.com/docs/api-reference/rate-limit` and `/errors`, `resend.com/docs/knowledge-base/account-quotas-and-limits`;
`upstash.com/docs/redis/overall/billing`; `docs.railway.com/pricing/plans`, `/networking/public-networking/specs-and-limits`,
`/deployments/scaling` and `/databases/postgresql`; `postgresql.org/docs/current/runtime-config-connection.html`;
`sentry.io/pricing`.

**Monthly, reconcile every invoice** — the models and each vendor:

```
uv run python -m tools.reconcile_invoice --month 2026-10 \
    --invoice deepseek-flash=412.07 --invoice qwen/qwen3-embedding-4b=3.18 \
    --vendor azure_document_intelligence=120.40 --vendor firecrawl=61.20 \
    --vendor brave=18.45 --vendor hosted_browser=4.12
```

**DeepSeek's figure is typed in by a person, every month.** Its API has no usage, spend or invoice
endpoint, only `GET /user/balance`, and a balance moves with top-ups and grants and names no month or
model; its console refuses automated access. So the invoice cannot be reconciled without someone
reading it, and nothing partial was built (architecture §32.110). Take the month's total for
`deepseek-flash` from DeepSeek's invoice and pass it as above. The report lists the
estimated lines beside it: every attempt a `5xx`, a timeout or a lost connection ended is on the
ledger at its bound, as Eulen's, so a gap the estimates explain is not spend that escaped metering.

A vendor invoiced above what the ledger recorded is spend that escaped metering — two known
sources are a Firecrawl scrape a client-side timeout abandoned but the vendor completed, and
a browser session a crashed process left open. Below it, usually a free allowance.

### The credit model — re-derived from measured traffic, 2026-09-22 *(superseded)*

> **Superseded 2026-09-27 by the section above.** Kept as the record of the peg-era credit
> and of the measurement that showed why a peg could not hold.

**What changed, in one line: nothing a student receives, and every number describing it.**

| | Was | Now |
|---|---|---|
| the peg (1 credit = 1 Low-reasoning message) | ASSUMED 800 in / 700 out, $0.000174 | **measured** 2,609 / 433 cached / 3,199, **$0.000739** |
| Medium / High weights | ASSUMED 2.5 / 6 | **measured 1.30 / 1.91** |
| `CREDIT_WEIGHT_AUXILIARY` | 1.2 | **0.8075** |
| safety margin | 35%, chosen | **19.07%, computed** from observed variance and tail risk |
| `CREDIT_COST_USD` | $0.000257 | **$0.00088** |
| Idle 5h / 5d | 292 / 950 credits | **166 / 541** |
| turns per Idle 5h window | 78.9 | **78.9** |

**Three things to know operationally.**

1. **Every dial now consumes its window at the same rate.** A weight is its dial's measured
   cost over the peg, so no mix of dials is cheaper or dearer to serve. Before, a High turn
   was charged 7.2 credits and cost 2.7 Low-equivalents while a Low turn was charged 2.2 and
   cost 1.8 — which dial a student preferred decided whether their window was profitable.
   If the estimated-vs-settled metric starts drifting for one dial and not the others, a
   weight has been edited without re-deriving it.
2. **A window is now budgeted above what it costs.** 1.19× headroom, against a 0.61×
   shortfall before. An exhausted Idle 5-hour window costs **$0.123**; the old model
   believed $0.075.
3. **The monthly COGS ceilings are derived as of 2026-09-22, and the 1.95× is resolved.**
   Plus's $2.50 and Pro's $6.00 are corroborated by an independent inference-share
   benchmark ($2.30 / $6.90) and are conservative against the AI-native gross-margin band.
   Idle's $1.00 is supported only above ~8% freemium conversion; the base-case range is
   $0.30–$0.50. **The 1.95× describes a student who exhausts every window** — on the
   population average each tier costs $0.52 / $0.59 / $0.63 a month, inside every ceiling.
   See `EULEN_UNIT_ECONOMICS.md` §5.1 and §5.1.1. **Falsifier: if real conversion lands
   below 5%, Idle's ceiling should fall to $0.50.**

**Re-measuring** — in CI, where the provider credential is, and never by hand: dispatch the
workflow with `calibrate` on, on a branch of its own (a second dispatch on the same ref cancels
the first). It spends provider credit, so it needs the founder's approval of the run, and
`calibrate_ceilings` is required: the job refuses to start without its own spend stop. Dispatch it
into an off-peak window, so that its real cost is half what the catalogue counts:

```
gh workflow run ci.yml --ref <branch> -f calibrate=true -f tests="tests/eulen/accounts/pricing" \
  -f 'calibrate_ceilings={"deepseek": 3.0, "openrouter": 0.02}' -f calibrate_scenarios="<ids>"
git fetch origin 'refs/heads/calibration-evidence/*:refs/remotes/origin/calibration-evidence/*'
```

The `calibrate` job runs `measure` into `eval/economics/holds_deepseek/`, `derive` into
`eulen/accounts/pricing/calibration/`, and `derive --check` over every record, and reads the
account's balance before and after so the run can be reconciled against what was charged. It needs
the repository secrets `INFERENCE_API_KEY` and `MODEL_GATEWAY_API_KEY`; the web-search key is
deliberately not passed, so a run spends nothing there. **Every other setting it runs with
is `eval/economics/calibration.env`**, the committed statement of what a record is measured under,
passed to `uv run --env-file`. The same file is what the suite builds its settings from and what
the record carries, so the configuration a measurement used is not the machine's.

**The evidence leaves the runner as a commit, not an artifact.** The job commits
`eval/economics/holds_deepseek/` and the record to `calibration-evidence/<run id>`, whether the measurement,
the derivation or the check failed — a failed run is evidence of why. A long measurement cannot be
lost to the organisation's Actions storage quota, which is what an artifact upload is subject to.
The commit that records a re-measurement carries those bytes; `git show <that branch>:<path>`
against the working tree proves they arrived unaltered. Delete the evidence branch once the record
it produced is committed here. Every evidence branch written up to 2026-11-12 is kept under the tag
`archive/2026-11-12-consolidation`, whose `ARCHIVE.md` lists each run, its tip, and whether its
files reached `main`; `git fetch origin tag archive/2026-11-12-consolidation` retrieves them.

**Nothing is held since 2026-12-29 (architecture §32.155).** The record is still what predictions
come from: the room an action asks for under the cost ceiling, the absorbed budget, and what a turn
usually costs. The hold and retention figures below are what each record derived to while holds were
taken; no balance moves at them now, and the record was not re-measured for the change.

**The measurement in force** is runs `49610273359` and `49628157832`, measured 2026-12-15 on
DeepSeek-V4.1-Flash-1214. The first measured 107 of the 144 units before the spend fuse paused it;
the second resumed from its evidence under identical inputs (`measure --resume`, CI
`calibrate_resume`) and measured the other 37: 432 turns over all 18 scenarios, 2,775 calls, **no
failed unit**. Provider `deepseek`, model `deepseek-flash`, tier `standard`. It derives to holds of
**13 / 27 / 41 / 66** credits at None / Low / High / Max at DeepSeek's peak price, with post-turn
retentions of **6 / 11 / 16 / 41**, held per level because the work record's refresh runs at the
turn's own level (founder, 2026-12-15). Holding out each scenario in
turn, 13 of 432 turns (3.0%) went over their hold (`eval/reservations/hold_validation.json`).
The record is stale in `eulen/agent/council.py`, `deep_research.py` and `findings.py` by founder
decision (2026-12-16): Council as a mode of Chat (#198) changed them after this measurement, and
the re-measurement is deferred in `eval/economics/holds/deferred_remeasurement.json`.

**What moved since the measurement of 2026-11-10** (runs `42795630635` and `42803595322`, holds
8 / 20 / 18 / 44, retention 3). Most of the retention is the work record's maintenance (architecture
§8.6.1), measured here for the first time: it runs at the turn's own reasoning level, and at Max it
writes a median of 15,350 output tokens per refresh. The turn holds follow the served model's longer
answers at High and Max and the larger prompts of the context layer and research orchestration,
which were unmeasured until this run. The memory judge and the title call now open with region A,
and read 49% and 18% of their input from cache (21% and 0% before).

**The previous measurement** is run `41823358126`, measured 2026-11-04 at `66231864`
(`feat/d9-calibration`, PR #102), with a clean tree, 108 units and 324 turns, 1,989 model calls,
**no failed unit**, for provider `deepinfra` (the previous provider), model
`deepseek-ai/DeepSeek-V4-Flash-0731`, tier `standard`. **It is kept as history and prices nothing.**
It derived to holds of **4 / 6 / 6** credits at Low / Medium / High, with a post-turn
retention of 1. It superseded run `40890174387` (2026-10-29 at `052e6d40`, PR #64), whose holds were
3 / 6 / 7: this branch added `agent/tasks.py`, `workspace/card_generation.py` and
`workspace/drafting.py` to the fingerprinted modules and corrected a docstring in
`inference/prompt.py`, which the staleness gate refuses to hold against an older record. 108 real
turns per dial put the 95th percentile between two of them, so a hold moves by up to a credit from
one run to the next on either count. The committed record is the number in force rather than any
figure quoted here.

**A record belongs to a configuration, not only to a model.** The key is `INFERENCE_PROVIDER` ×
`INFERENCE_MODEL` × `INFERENCE_SERVICE_TIER` — the price catalog's key — and the record carries
`inputs`: that configuration's cost-shaping settings and a digest of every declared model-visible
module. One record per key (`calibration/<provider>/<tier>/<model>.json`); a model with none is
served all the same (§18.5): its calls are predicted to write their output caps and nobody is told what
a turn usually costs, so the process logs a warning at startup naming it (`eulen.accounts.credits`). A new model, provider or
tier needs a new measurement and a new record.

**A deployment that is not the one the record was measured on says so at startup.** `CreditService`
compares its own configuration with the record's and logs an `error` naming each difference —
`context_budget_tokens`, an output cap, a retrieval model, the ladder. That is what stands in for
reaching into a deployed environment: there is no inventory of Railway's variables (no `railway`
CLI in CI, no token), so the deployment reports itself, and the line is expected in the startup log
of every process that meters. It is not a refusal: §18.5 serves a model whose configuration moved
on, predicted from the record it has.

**What enforces re-measurement.** Three things read the record's `inputs`, and a change to any
input makes a record self-consistent and wrong — so `derive --check`, which only compares a record
with its evidence, cannot be the whole gate:

- `tests/tools/test_economics_calibration.py` compares the shipped record's `configuration` against
  `calibration.env` and its `modules` against the current tree, and fails naming the record to
  re-measure. **This is the gate that fires on an ordinary pull request**: change a model-visible
  module, the registry (`[tool.eulen.model_experience]`), the context budget, an output cap, the
  reasoning levels or a retrieval model, and re-measure or the suite stays red — unless a declared
  deferral covers exactly this staleness, below.
- The startup comparison above covers a *deployment* that differs from the record, which no test can
  reach.

**A third exit exists, and only while a decision stands behind it.** The same test also reads
a `deferred_remeasurement.json` beside the evidence, absent while nothing is deferred, through
`tools.economics_calibration.deferred_remeasurement()`, and skips the comparison only while that
file names the same record path and `sha256`, the configuration the record itself holds, and exactly
the drifted module set. Any further change voids it and the gate fails again. **A deferral is not
`reconciled.json`:** it defers by founder decision rather than proving anything, it is not an
executable proof that a module's model-facing surface is unchanged, and a deferral that stops
matching — the gate going red again — is not a licence to run the paid re-measurement: only the
founder's explicit authorization is. The record it names is left as measured and visibly stale rather
than re-derived or edited to look current.

**A module whose bytes moved while what it sends did not.** The `modules` digests are taken over
whole files, so they move for a docstring, a log line or an added dependency — an edit that leaves
every byte a model reads exactly where it was. That is how merging independently validated work can
fail this suite without changing a single turn, so the difference may be *declared* in
`eval/economics/holds/reconciled.json` rather than re-measured. A declaration is a proof, not a
waiver, and three things keep it one: it must name the digest the record holds and the digest the
tree has, both exactly, so it goes inert by itself the moment either moves and cannot outlive the
state it describes; `test_a_reconciled_module_still_sends_what_the_record_was_measured_with`
recomputes the module's model-facing surface (`tools/economics_calibration._model_facing_surface`)
and fails when it has moved; and a module with no surface to recompute cannot be reconciled at all.
Where the change could have moved a turn's *retrieval* rather than its prompt,
`test_every_measured_turn_still_retrieves_in_its_own_language` pins the property the measured turns
rest on. An unaccounted module still fails the suite, and `derive --check` is untouched either way.

**What `derive --check` proves, and what it does not.** It proves every committed record is exactly
what the evidence it names yields, for the served model that evidence's `measure.json` says it ran
on — on any machine, whatever it configures. It says nothing about whether that evidence still
describes today's product; the `inputs` comparison and the startup report are what do.

**Write a local run's output outside the working tree.** The first attempt wrote into the repo,
which lives under OneDrive, and lost 13 of 317 turns and 42 of 1,063 calls between two reads
minutes apart with the file's mtime unchanged. Git-tracked evidence is safe because git
detects exactly this; an untracked file is not. That run was discarded, not repaired. In CI the
runner's `eval/economics/holds/` is written and committed, which is the same protection.

### The production thinking level — measured 2026-09-20, default unchanged

`eval/thinking/` settled what `reasoning_effort` is worth, through the production turn path
rather than a benchmark harness. **504 real academic turns**, 72 per arm at every effort the
route accepts, bilingual and multi-turn, plus **252 held-out turns**. Judged by three
independent sources: the tested model, `Qwen/Qwen3-235B-A22B-Instruct-2507` (selected on
measured suitability, not price), and an independent Claude sub-agent costing no provider
credit. **Total spend under $2.**

| | |
|---|---|
| Outcome | **`DEFAULT_REASONING_TEMPERATURE` stays `MEDIUM` → wire `high`** — **[DECIDED — founder, 2026-09-20]**; since 2026-11-07 the levels are the served model's and the default is the level `high` (`INFERENCE_DEFAULT_REASONING_LEVEL`) |
| Quality | No arm separated. Every preregistered comparison null after Holm correction, on both splits |
| Reliability gate | **FAILED** on English, α = 0.392 against a 0.40 floor, so no winner is declared (§11) |
| Held-out | The rule's provisional `xhigh` pick shrank 60% out of sample — fitted, not real |
| Parameter structure | Seven values, **three behaviours**: `none`, a light band (`minimal`/`low`/`medium`, mutually indistinguishable), and a heavy band from `high` |
| Economics | Every arm cost more than the peg-era weights charged: at the default a turn settled at **7.55 credits against a 3.70 charge**, §18.6 absorbing 3.85. Resolved by the fixed-dollar credit (2026-09-27): every turn is now charged its exact cost |
| Bilingual | Arabic costs **1.04×–1.37×** English at the same setting, with no trend along the dial, and since 2026-09-27 each language is charged its exact cost at one language-blind rate (corrected 2026-09-22; the earlier 1.33×–2.03× was hand-computed and wrong — `eval/thinking/REPORT.md` §6) |
| Defects | Six found. Four fixed: the context estimator counting `reasoning_content` the route discards (+323% error), two agent-task shapes raising after reserving credits, no record of reasoning-token spend (migration 0014), three call sites computing one turn's effort. Two escalated: §3.5's timeouts (now resized) and §3.6's citation/chunk-deletion conflict — **§3.6 since resolved 2026-09-22** as a general lifecycle mechanism (`eval/thinking/REPORT.md` §3.6.1, migration 0015) |
| Config changed | `INFERENCE_REQUEST_TIMEOUT_SECONDS` 120 → **600** (it sat below the median of the calls it bounded); new `INFERENCE_STREAM_DEADLINE_SECONDS` = **900** (a streamed turn had no total bound; one ran 26 minutes). **Since 2026-11-05 neither is current:** the request timeout is **1,200 s**, and a stream is bounded by its rung's own deadline — **1,600 / 2,400 / 3,200 s** at wire `medium` / `high` / `max`, 1,800 s as the fallback — each sized to its rung's doubled output bound (`config/base.py` §20.5) |
| Raw evidence | `eval/thinking/REPORT.md`, `PREREGISTRATION.md`, `statistics-primary.json`, `statistics-holdout.json` |

**Re-derive both timeouts if the default effort ever moves** — they are properties of the
level, not of the route.

### The Arabic Tier-2 judge gate — refused on the current answers, and what reopens it

`tools.retrieval_eval --tier 2` refuses to score Arabic until `eval/gold/v2/judge_agreement.json`
records an agreement rate, and it refuses again below 0.70 (§32.45). **That file is absent for the
current answers, so Arabic Tier 2 is refused.** `answers.jsonl` was regenerated on 2026-12-12 on
the serving configuration (`validation/generation.json`). The 2026-10-22 agreement belonged to the
answers it was measured on, and to `deepseek-ai/DeepSeek-V4-Flash-0731`, a judge no longer served.
So it was archived with those answers and its audit in
`eval/gold/v2/validation/archive-2026-10-22/`. The account below describes that archived
measurement. A new one follows the same protocol on the new answers: `tools.judge_validation emit`
through the `answer_generation` dispatch (`judge_only` once the answers are committed), then blind
evaluators, the pre-registered audit, and `agree`.

`eval/gold/v2/answers.jsonl` was regenerated on 2026-10-22 from `9961d6f`, after the Tier 2
follow-ups (§10.13), and the agreement was measured again on it. A rate is only meaningful for
the answers it was measured over, so the 2026-10-21 agreement file was archived with the answers it
described, and Arabic stayed refused until this one was written.

**The judge changed on 2026-10-24, and the rate was measured again.** Answer relevancy became the
fitted coverage grade (§32.45, `tools/evaluation/relevancy.py`), and the judge stopped
reading an embedding model. The official pass was re-run on the same 40 rated samples, reusing the
raters' blind scores, and every one of the 160 judgments scored. The cosine-era records are archived
in `eval/gold/v2/validation/archive-2026-10-22-cosine/`.

| | |
|---|---|
| Agreement | **0.8438** (135 of 160 judgments), meeting the 0.70 minimum |
| Per metric | `answer_relevancy` **0.725**, `context_precision` 0.95, `context_recall` 0.925, `faithfulness` 0.775; none under 0.70, none flagged `degenerate` |
| Statistic | Three-band judgment agreement (unchanged; see below) |
| Sample | 40 grounded Arabic samples, evenly spaced, **four metrics each** |
| Judge | `deepseek-ai/DeepSeek-V4-Flash-0731`, relevancy grade `10c847f741f7b05c` (`relevancy.INSTRUMENT`); no embedding model |
| Second rater | **A blind AI evaluator (Claude Opus, fresh context), not a person.** §32.45 says "human-scored"; the founder **waived** that requirement on 2026-10-23, so this rater is the accepted validation, and no document may describe it as a person |
| Raw evidence | `eval/gold/v2/validation/` (`agreement.json`, `judge_scores.json`, `evaluator_scores.json`, `evaluator_sheet.json`, `generation.json`) |

**How it was measured.** The judge scored the sheet; the evaluator scored the same judgments
from a sheet that carries no judge score. Agreement is the proportion placed in the same band of
three — low `[0, ⅓)`, medium `[⅓, ⅔)`, high `[⅔, 1]`. Banding because `MINIMUM_AGREEMENT`'s
stated meaning is "seven in ten", which needs a countable event; thirds rather than a tolerance
window because a window width could be widened until the gate opened. Each retrieved context now
carries the line the model read above the passage (its kind of source, its title and page), so
both sides judge what the model saw.

**The measurement was audited before it was believed** (founder decision, 2026-10-21). The four
voiding criteria were copied unchanged into `eval/gold/v2/validation/archive-2026-10-22/audit/preregistration.md`
(SHA-256 `f01a7619…8f37`) and committed before the judge or any evaluator scored. The first judge
pass left one judgment unscored after a provider overload (HTTP 429 `engine_overloaded`), so V1
voided it (`audit/void-judge-pass-1/`). The headline rate was not computed before the founder
decided to re-run the judge pass under `audit/preregistration-rerun.md`, reusing the raters' blind
scores. The second pass scored all 160, and no criterion fired (`audit/result.md`):

| Criterion | Result |
|---|---|
| V1 integrity of the sheet and score files, and each rater's isolation (from its transcript) | Clean |
| V2 a second blind evaluator against the first, voids below 0.70 | **0.95** |
| V3 a fresh instance re-scoring 10 of the 40, voids below 0.70 | **0.95** |
| V4 five or more evaluator departures from the brief sharing one rule, voids | 0 evaluator departures; 6 judge departures (reported, not decisive) |

So 0.8125 stood for the cosine metric. The 2026-10-24 pass reused the same raters' scores, so the
three criteria about the raters (V2–V4) carry over unchanged, and V1 holds for it: every judgment
scored and the sheet was byte-identical. It measured 0.8438, `judge_agreement.json` is written, and
the gate is open. Against the second evaluator the new pass agrees at 0.85, and relevancy at 0.725
there too (the cosine pass: 0.8063), so neither rate depends on which evaluator scored. Since
`2198bff` the evaluation tools' inference client retries a transient failure six times rather than
twice, so a single overloaded call no longer costs a measurement a judgment.

What the audit does **not** establish:

- Every rater and the reviewer are models of one family. Agreement between them shows the
  scoring is reproducible, not that it is correct.
- **`faithfulness` moves the most between passes of the same judge.** Three passes of an
  unchanged faithfulness judge scored 0.846, 0.825 and 0.775 against the rater, and agreed with
  each other at only 0.725–0.821. One pass's faithfulness figure can move by about a tenth from the
  next, so a change of that size is not by itself a regression.
- **`context_precision`'s mean moves too, though its agreement does not.** The same three passes
  agreed with the rater at 0.875, 0.95 and 0.95, but their means over the 40 answers were 0.795,
  0.807 and 0.885. Tier 2's Arabic precision fell from 0.868 (v4) to 0.803 (v5) with nothing that
  feeds it changed, which is a move of that size (§10.13).
- **Answer relevancy's margin on this sample is one answer.** Four passes of the grade over these
  40 answers (the three pre-registered development runs and the official pass) agreed with the
  rater at 0.725, 0.75, 0.75 and 0.725. 27 answers agree in every pass, 9 in none, and 4 flip.
  Resampling each answer's four scores puts a pass under 0.70 at about 1.2% (27 of 40) and at
  exactly 0.70 at about 11%. The widest flip, `ar-029`, is an answer that says the passage stops
  before the study's results and then gives its aim, method and sample. The grade's `none` rule
  ("it declines … says the material does not cover this") and `complete` both fit it, and the
  judge chose each in different passes.

**The earlier rates.** No earlier rate is substituted for the current one.

- **2026-10-21 generation: 0.7438**, `faithfulness` 0.60, against contexts that lacked the label
  line. Archived with its audit and its `judge_agreement.json` in
  `eval/gold/v2/validation/archive-2026-10-21/`.
- **2026-10-20 generation: 0.6813, under the minimum.** Its audit fired no criterion, so it stood
  and the gate refused Arabic. Archived in `eval/gold/v2/validation/archive-2026-10-20/`.
- **2026-09-09 generation: 0.8688.** Archived in `eval/gold/v2/validation/archive-2026-09-09/`.

**Decided.** Nothing about this gate is open. These are the founder's decisions:

- **2026-10-24: the judges' pass-to-pass variation is left as recorded.** The faithfulness and context-precision variation (above) is measured but not studied. No study is run now; it is revisited at the next regeneration of `answers.jsonl`.
- **2026-10-24: the relevancy grade is not tightened now.** It is ambiguous on an answer that declines and then answers in part (`ar-029`, above). Tightening it changes `relevancy.INSTRUMENT`, so it would need its own pre-registered round. It is revisited at the next regeneration.
- **2026-10-23: the human-scored wording of §32.45 was waived.**

**When to re-run it.** Re-run after a regeneration of `answers.jsonl`, a change to the gold set, to
`INFERENCE_MODEL`, to the relevancy grade, or to the judge prompts. Two of those are enforced: the
file records the judge model and the relevancy grade's digest (`relevancy.INSTRUMENT`, which changes
with any edit to the grade's instructions, values or count), and Tier 2 refuses Arabic when either
differs from what Tier 2 runs (`JudgeConfigurationChangedError`). A record from before 2026-10-24
names no grade, so it is refused too. The judge reads no embedding model (founder decision,
2026-10-24, superseding the 2026-10-03 `bge-m3` pin, whose reasons
`eval/gold/v2/validation/relevancy/README.md` keeps). `tools.judge_validation emit` scores
the sample and writes the evaluator's sheet; `agree` compares the evaluator's scores with the judge's
and writes `judge_agreement.json` only when the rate meets the minimum. In CI —
`gh workflow run ci.yml --ref <branch> -f judge_validation=true -f tests=<a short selection>` — it
also measures answer relevancy over every answer (`population`, the basis for
`tier2_answer_relevancy`) and commits the evidence to `judge-evidence/<run>`; that step adds
`judge_agreement.json` only if it exists. It spends provider credit (about $0.10).

### 7b. Arabic `answer_relevancy` — how 0.50 became 0.80

> **Superseded on 2026-10-24.** This section is the cosine metric's history. On the 2026-10-22
> answers that metric agreed at 0.60, because it scored whether an answer was on topic rather than
> whether it answered. `answer_relevancy` is now a graded judgment of how completely an answer
> answers, adopted after three pre-registered rounds, and it agrees at 0.725 in the official pass
> ("The Arabic Tier-2 judge gate" above; `eval/gold/v2/validation/relevancy/fitted-grades-result.md`).

The metric was not reading Arabic badly. It was **feeding itself bad inputs**, and every
one of the four causes was measured before it was changed
(`tools/evaluation/relevancy.py` carries the detail):

| Cause | Effect |
|---|---|
| Generic generated questions — "what is the objective of the mentioned study?" | cosine collapsed to ~0.45; the largest single cause |
| English drift on Arabic answers | ~0.05 of cosine |
| Source framing and stray `[1]` citation markers in the generated question | dilutes the subject with boilerplate |
| `user_input` compared as a bare title against an interrogative | **0.0824** measured, on every sample |

The fix is a `ragas` subclass, not a fork: the scoring, the embeddings and the noncommittal
rule stay theirs, and only the two inputs the metric hands itself changed.

**Confirmed off the samples it was developed on.** 0.750 on the development sample, **0.725
on forty grounded Arabic samples it had never seen**, 0.800 through the production path.
Three iterations against one set of forty is exactly how a principled change stops
generalising, so the held-out figure is the one to trust.

**One change scored higher and was rejected.** Swapping the judge's embedding to
`intfloat/multilingual-e5-large` reached 0.850. Its Spearman was unchanged (0.713 against
`bge-m3`'s 0.724) and its bands collapsed to `{low: 5, high: 35}` with **nothing in the
middle** — it had not learned to judge, it had shifted the scale until more samples landed
in whichever band the rater used most, and it lost the ability to say "partly relevant"
doing it. Agreement is reported beside rank correlation precisely so that trade is visible.

**A gold-set defect found on the way, now fixed as C2 (2026-09-29).** `ar-065` is **Persian,
not Arabic** — it is `بازنمایی عدم قطعیت در رمان دیلمزاد` — and was labelled `ar`. This is the
failure §10.7.1 predicts: DOAJ reports the *journal's* declared language, not the article's,
and a script check cannot see it because Persian shares the script. One pair of 106.

It is fixed as a **version, not an edit**: `eval/gold/v2/` is `v1` with that one pair removed,
so `v1`'s thresholds stay reproducible against the set they were measured on and the Arabic
means are recomputed without a Persian sample in them. Editing `v1` in place would have made
every recorded number meaningless against the file it named, which is exactly what versioned
data exists to prevent.

**What moved, measured rather than assumed.** Tier 1's floors are carried over unchanged: they
sit a wide margin beneath the measured run, and removing one pair cannot reach one. v2's first
complete run (CI, 2026-09-29) is en recall 0.972 / ndcg 0.781 / silo 1.000 / citation 0.972 and
ar recall 0.924 / ndcg 0.721 / silo 0.933 / citation 0.924, no breaches — the tightest floor is
ar silo, 0.933 against 0.88. The Arabic recall and citation figures *rose* from v1's 0.915
because the removed pair's labelled chunk was never retrieved, so it was a zero leaving the
mean; silo fell a hair (0.934 -> 0.933) because that pair had been silo-correct. Tier 2's
`answer_relevancy` was re-derived over the 211 surviving answers
(`eval/gold/v2/validation/archive-2026-09-09/population_211.json`, since archived with the answers it measured): the removed pair scored 0.8947,
above the Arabic mean, so Arabic moves 0.6632 -> 0.6610 while English holds at 0.5624 —
English is still the worse language, so the floor stays 0.46. The held-out confirmation drops
the one Persian sample and recomputes to 0.7179 over 39, still above the 0.70 floor. The Arabic
judge's agreement sample never contained `ar-065`, so its rate is unchanged.

**The split is now 106 English / 105 Arabic.** Removing a defective pair without replacing it
leaves the set one short of exact parity. No replacement was available — DOAJ was returning
`502`, the corpus holds no spare Arabic document, and a replacement's Tier-2 answer would need
the live generation pass — so the set keeps the imbalance and states it, rather than
reintroducing a non-Arabic sample or dropping a valid English pair to even a bookkeeping total.
`GoldSet.validate` now refuses a pair whose `language` is not one the harness scores, which is
the *structural* half of this class of defect; the other half — a valid `en`/`ar` label over
text in another language — is the curator's to catch, and this is the paragraph that says so.

### §33.1 item 2 — `w_aux` measured at 2.73, calibrated to 1.2 *(superseded)*

> **Superseded 2026-09-22, and the coefficient itself on 2026-09-27** — auxiliary calls are
> now charged exactly, and `tools.ledger --report w-aux` became `--report overhead`.
> Kept as the record of how the coefficient was set before it could be measured properly,
> and because one of its limitations is the reason the figure was wrong: every turn here is
> a **fresh, single-turn** gold question, and the measurement was drawn from
> `credit_ledger`, which cannot see the memory-lifecycle judge because that settles after
> the turn. `CREDIT_WEIGHT_AUXILIARY` (0.8075) and `CREDIT_COST_USD` ($0.00088) are
> themselves now removed with the fixed-dollar credit — those figures, the $0.000257 and
> the 1.2 named below are all historical. The selection
> rule itself no longer applies — weights are each dial's measured cost over the peg, so
> there is no band to choose within. `tools/aux_calibration.py`, which implemented that
> rule, has been removed.

`tools.aux_overhead` drove 40 gold-set turns (20 English, 20 Arabic) through the real
`TurnRunner` and the worker's post-turn jobs, and collected §25.2's own cost events over
Tinybird's Events API contract in-process. The arithmetic is `tools.ledger --report w-aux`'s:
auxiliary cost per turn over the cost of one credit.

| | credits per turn |
|---|---|
| `memory_lifecycle` | 1.2017 |
| `title` | 0.8446 |
| `router` | 0.6810 |
| **`w_aux`** | **2.7273** (median 2.70, p90 3.20) |

Exactly three auxiliary calls per turn, as designed; compaction did not fire on single-turn
threads. (Measured before the skills redesign. A chat turn still makes no call for skills: the
router chooses them on the call it already makes, architecture §15.6.) The calls are output-heavy (a title averages ~690 output
tokens) because the internal rung is wire `low`, not `none` — **by founder decision**
(2026-08-25, `eulen/inference/reasoning.py`), so this is the decided design costing what it
costs, not a defect to fix.

**It is not a fresh-thread artifact.** Every gold turn opens a thread and is titled; a
follow-up in an existing thread makes no title call, and without the `title` line the
coefficient is still **1.88** — 4.7x the configured value.

**Settlement was refunding `w_aux`, so no value of it charged anything — fixed first.**
A turn settled when its answer finished, on the calls made so far, and returned the rest of
the reservation — `w_aux` included — before the memory judge and the title ran. Those move
no bucket, because `w_aux` was supposed to have paid for them (founder, 2026-08-26). So
they were paid for by nobody, and a Medium turn was charged its generation plus the router,
~2.71 credits, whatever `w_aux` said. (This section previously said students paid the 0.4
and Aimware absorbed the rest; it was wrong about the mechanics.) Settlement now charges a
user turn `min(weight, measured own work) + w_aux` — §18.3's "debits an auxiliary
weight" — and keeps `settled_credits` as the measurement.

**The calibration** (`tools/aux_calibration.py` — removed 2026-09-22; its output
`eval/launch/aux_calibration.json` is kept as the record) evaluated any value on the four
things it moves, for a Medium turn — the default dial and the one measured. The rule was
fixed before the numbers:

1. **Floor:** the heaviest measured turn (fresh, titled) must cost no more per charged
   credit than `CREDIT_COST_USD` ($0.000257) — the figure every tier's capacity was sized
   against, so below it a student at their limit breaks the tier's COGS ceiling. Floor
   **1.1908**.
2. **Ceiling:** the lightest measured turn (a follow-up) must not pay more for auxiliary
   work than it costs. Ceiling **1.8827**.
3. The lowest value in the band, **rounded up** to one decimal: **1.2**.

| `w_aux` | Medium charge | Medium turns / Idle 5h | vs the initial allowance | aux recovered (fresh / follow-up) | $ per charged credit (fresh) | requests per credit |
|---|---|---|---|---|---|---|
| 0.4 (initial) | 2.43 | 120 | 1.19x | 15% / 21% | 0.000341 ✗ | 1.65 |
| 0.87 (no fewer Medium turns) | 2.90 | 100 | 1.00x | 32% / 46% | 0.000286 ✗ | 1.38 |
| **1.2 (chosen)** | **3.23** | **90** | **0.90x** | **44% / 64%** | **0.000256 ✓** | **1.24** |
| 2.0 (5x the initial) | 4.03 | 72 | 0.72x | 73% / 106% ✗ | 0.000205 | 0.99 |
| 2.73 (full measurement) | 4.76 | 61 | 0.61x | 100% / 145% ✗ | 0.000174 | 0.84 |

**Why 1.2 and not the two anchors.** Keeping Medium capacity exactly where it was (0.87)
still leaves the heaviest turn 11% over the COGS ceiling. Five times the initial value
(2.0) holds the ceiling with margin to spare, but charges every follow-up 6% more than its
auxiliary work costs and cuts Medium turns by 28%. 1.2 is the first value that holds the
ceiling, at ~10% fewer Medium turns than the initial allowance — roughly one Medium turn in
ten — and 16% fewer provider requests per credit than the code charged before.

**Who decided.** It changes effective turns per window, which §33.1's preamble reserves for
the owner, and it was adopted on the owner's instruction of 2026-09-11 to recalibrate
between 0.4 and the measurement. The bucket capacities themselves are unchanged.

**What it costs other dials.** `w_aux` is additive by decision, so it weighs most on Low: a
Low turn reserves 2.2 instead of 1.4, at least 132 per Idle window. High reserves 7.2
instead of 6.4. Their own-work costs were not measured, so neither is in the calibration.

**Nothing is re-measured for it any more.** The router, the memory judge and the title are
charged at their exact cost; `tools.ledger --report overhead --days 30` reports what share
of a turn they are, and separately what its post-turn embeddings are, for interest rather
than for pricing.

### §33.1 item 3 — the 256K input point, measured

**The 2026-09-09 run (`eval/launch/load_test.json`) was read as settling 256K and did not.**
It sent **23,086-token** prompts — 8.8% of the 262,144 ceiling — and three things made its
label wrong: the prompt was byte-identical on every request, so **98.3% of its prompt tokens
were cache hits** (5.45M cached of 5.54M sent); levels 64/128/200 each ran at most **40
requests in flight**, because `_level` builds one task per request and the artifact set
`requests: 40`; and it therefore measured a cache-hot, ~23K, ≤40-concurrent workload, not the
ceiling. Its `OPERATIONS.md` command line (`--concurrency 2 4 8 16`) does not even reproduce
its own levels (`8 16 32 64 128 200`).

**Measured 2026-09-30** (`eval/launch/load_test_256k/`, `--stream --unique`, `max_tokens 64`),
`deepseek-ai/DeepSeek-V4-Flash-0731` on the previous provider, 240 requests, cost **$2.847**:

| arm | true in-flight | input (est. / provider) | n | failures | p50 | p95 | max | TTFT p50 |
|---|---|---|---|---|---|---|---|---|
| control | 1 | 23,997 / — | 40 | 0 | 2.96 s | 4.66 s | 5.24 s | 2.16 s |
| **primary** | 1 | 262,139 / 257,180 | 100 | **0** | **13.42 s** | 26.90 s | 88.07 s | **12.10 s** |
| **load** | 8 | 262,139 / 257,180 | 100 | **0** | **12.82 s** | 25.79 s | 29.23 s | **11.86 s** |

**What this settles.** The 262,144-token input point **is served**: 200/200 requests at 256K
succeeded, none rejected or truncated, at ≈5.6× the 24K prefill (TTFT p50 12.1 s vs 2.16 s) and
far inside the 1,200 s request timeout. Eulen's estimator **over-counts** the provider by a
stable **+1.94%**, inside §8.7's ±10% — so a turn assembled at the 262,144 estimate reaches the
route as ~257K, which is the safe direction. 0/100 per arm bounds the failure rate at ≈3%
(95%, rule of three); 0/200 gives ≈1.5%.

**One caveat, stated because it cuts the other way.** A unique per-request nonce defeats
*prefix* caching, but the provider still matched repeated content blocks: cached share was **0%**
(control), **2.65%** (primary) and **18.69%** (load). The primary arm is therefore a
near-cold measurement and its latency is trustworthy; the load arm is **optimistic** — a fully
cold eight-way load would be slower. A future load arm should vary the filler body itself.

**What it does not set — the §20.2 semaphore, which is not this run's question.**
`INFERENCE_MAX_CONCURRENCY` is **400** (founder, 2026-11-07), beneath DeepSeek's documented
**2,500 concurrent requests per account** for `deepseek-flash` (`eval/launch/deepseek_pricing.json`)
— a decided figure, not one awaiting a measurement, and load beyond it queues (§20.1). This run
was on the previous provider at its own 200-request limit. The whole dataset is verifiable offline with
`uv run python -m tools.load_test --verify-evidence eval/launch/load_test_256k`.

### Retrieval's descent budget stays at the 8-second default

An earlier evidence run used `RETRIEVAL_DESCENT_TIMEOUT_SECONDS=45` on the belief that 8s
could not ground a turn from this environment. **That was wrong and the default is
unchanged.** Measured:

- the concurrent academic fan-out completes in **2–5s** (four providers, `asyncio.gather`);
- English regenerated at 8s grounded **82/106**, against **81/106** at 45s.

The original failures were cold DNS/TLS on a session's first calls, compounded by a
Crossref defect that removed a whole provider from the stack. Both are fixed; the latency
contract a student experiences is intact.

### The rerank stage ships hosted, not in-process (§10.5, C3)

The cross-encoder rerank is **off until an endpoint is configured** — the honest absent state
(§32.44), not a broken stage — and the production deployment is expected to configure one. The reason
is measured: a multilingual cross-encoder on the request host's own CPU costs **~2.4 s per candidate**
(`eval/launch/free_stack_rerank.json`), so the stage is served where GPU inference is warm and cheap
rather than run in the API process. It is a route on the model gateway, beside the embedders.
**Every gateway call that carries a student's content sends `provider.data_collection = deny`** (`GATEWAY_DATA_POLICY`, §32.109), so a provider that stores inputs or trains on them is not routed to. A model that stops qualifying answers 404, and its caller degrades. The OpenRouter account's own privacy settings were set by the founder on 2026-11-11, so nothing depends on one code path. Neither Cohere model offers zero data retention; their terms are reviewed in `eval/reservations/COHERE_TERMS.md`, and whether they suit Eulen is a founder decision (architecture §28, §32.110).

**`cohere/rerank-5-fast` is the reranker and `cohere/embed-5-fast` the page embedder (`VISUAL_EMBEDDING_MODEL`), both required in production, activated on 2026-11-10** after measuring them on the gold sets
and on production-sized requests (architecture §32.109, `eval/reservations/activation/`).

| Variable | Production value | What it does |
|---|---|---|
| `MODEL_GATEWAY_BASE_URL` | `https://openrouter.ai/api/v1` | the gateway; the client posts `{model, query, documents, top_n}` to `{base}/rerank` |
| `MODEL_GATEWAY_API_KEY` | *(secret)* | the gateway's credential, shared with the embedders and transcription |
| `RETRIEVAL_RERANKER_MODEL` | `cohere/rerank-5-fast` (required in production) | the multilingual reranker; $0.02 / 1M tokens on the gateway (`eval/launch/openrouter_pricing.json`) |
| `RETRIEVAL_RERANKER_TIMEOUT_SECONDS` | `5.0` (default) | per-call ceiling, measured on this model: forty documents take 0.33 s (English) to 0.42 s (Arabic) at the median and 0.56 s at worst (`eval/reservations/probe/42761682558`). Each call is also bounded by what its rung has left, so a slower route degrades the ordering, never the rung |
| `RETRIEVAL_RERANK_CANDIDATES` | `40` (default) | candidates scored at most, cut from the ranked order |
| `RETRIEVAL_RERANKER_MAX_RETRIES` | `2` (default) | transient (429/5xx) retries before the produced order is kept |

**Setting the model without a gateway runs the model in-process** through `rerankers`, which needs a
transformer runtime on the host (`transformers`/`torch` are not installed on the `api` image) and, on
CPU, hardware that can finish inside the budget. Leave both unset for the honest absent stage, or set
both for the hosted route — a route with no model is the same absent state.

**A failing rerank is never fatal, and never silent.** Every path keeps the ranking in front of it, and
each call logs `reranker_outcome` with `reranker_candidates`, `reranker_latency_ms` and
`reranker_input_tokens`. The outcome is `reordered`, `single` (one candidate, so nothing was asked),
or `degraded:` and the reason the order was kept: `timeout`, `error`, `contract` (an answer it cannot
read), `no_time` (too little of the rung's deadline left), `ceiling` (the student's own), `unpriced`
or `account_unavailable` (the spend fuse). Watch that distribution to tell "the reranker is off" from
"the reranker is failing every turn". A key problem is a logged warning naming the model and the
variable, never the key. Each call is charged to the turn or run that asked for it, from the
provider's receipt; one that no action asked for is Eulen's (§18.9, §32.83).

**A hosted reranker is a gateway model.** Since 2026-11-07 the hosted route is the model gateway's
`/rerank` (`{model, query, documents, top_n}` → `{results: [{index, relevance_score}], usage}`), on the
gateway's credential; there is no separate reranker endpoint or key. A self-hosted or third-party
endpoint outside the gateway is no longer configuration — restoring that would be a decision, not a
setting.

### The free-stack evaluation — running it, reading it, and what it may be used for (C4)

`tools.free_stack_v2` and its companions measure the academic stack against a **held-out** query set
(`eval/websearch/queries-v2.json`, pinned by `queries-v2.freeze.json`) and write a v2 evidence set
under `eval/papers/free-stack-v2/`. The tuning campaign's files are untouched and are fingerprinted so
that stays true (`python -m tools.free_stack_manifest check`, also a test). The design, the tests, the
sample-size arithmetic and the reading rules are fixed in
`eval/papers/FREE_STACK_HELDOUT_PREREGISTRATION.md`; read that before reading a number.

**The credentials it needs are the production settings' names** — `OPENALEX_API_KEY`,
`SPRINGER_NATURE_API_KEY`, `PUBMED_API_KEY`, `CORE_API_KEY`, `SEMANTIC_SCHOLAR_API_KEY`,
`CROSSREF_CONTACT_EMAIL` and the inference route — passed
with `uv run --env-file`. A run records whether each is configured, never a value. A provider without
its credential is `unavailable` and the gate says so; the campaign does not proceed as if it were
measured.

| Step | Command (each takes `--network <label>`, a name for where it ran — no address is recorded) | Writes |
|---|---|---|
| Reachability | `python -m tools.free_stack_v2 gate` | `gates.jsonl` — one canary question per provider, no retries |
| The router | `python -m tools.free_stack_router --split heldout` | `router-heldout.jsonl` — `Router.classify` inside `MeteredInference.turn`, on a scratch database |
| Providers | `python -m tools.free_stack_v2 discover --split heldout` | `calls-heldout.jsonl` — every call: outcome, timing, HTTP, works with signals |
| Fill gaps | `… discover --split heldout --retry-unmeasured` | appends only the cells that were refused or skipped |
| Grading pool | `python -m tools.free_stack_v2 pool --split heldout [--stage …]` | `works-heldout*.jsonl.gz` — one file per stage (`initial`, `lattice`, `lattice-english`, `lattice-english-rest`, `reranked`), each holding only the works earlier stages did not, so a stage never rewrites a committed file |
| Grades | `python -m tools.free_stack_v2 grade --split heldout` | `grades-heldout.jsonl` (resumable; `-1` is regraded). `--languages ar\|en\|both [--scope all] [--whole-pool]` grades only the pairs the language-agnostic family reads, into `grades-heldout-close-out.jsonl` |
| Ranking | `python -m tools.free_stack_rank --split heldout` | `ranked-heldout.jsonl` — the shipping reranker over the shipping shortlist |
| Lattice ranking | `python -m tools.free_stack_rank --split heldout --lattice --configs A4,… --variants question --languages ar\|en` | `ranked-lattice-heldout.jsonl` — named configurations of the language-agnostic family through the real ranking stage and the hosted reranker (needs Postgres and Redis: `DATABASE_URL`, `REDIS_URL`) |
| Decision | `python -m tools.free_stack_decide --split heldout` | `eval/launch/free-stack-v2/decision.json` — the pre-registered selection, from committed evidence, offline; CI regenerates it and fails on a difference |
| Report | `python -m tools.free_stack_report --split heldout` | `eval/launch/free-stack-v2/heldout.json` |
| Fingerprints | `python -m tools.free_stack_manifest write` | `MANIFEST.json` |
| CORE / Semantic Scholar | `… discover --split heldout --arm added-en --arm added-ar` (a provider corrected since is re-asked with `--redo core`), then `pool --stage added`, `grade --languages both`, `python -m tools.free_stack_rank --lattice …` | `calls-*.jsonl` (arms `added-en`, `added-ar`), `works-*-added*.jsonl.gz`, `grades-*-added.jsonl`, `ranked-lattice-*-added.jsonl` — files of their own, so C4's decision keeps the pool it was published with |
| Enrichment | `python -m tools.free_stack_enrichment plan --language ar\|en`, then `python -m tools.free_stack_rank --split confirm --lattice --enriched --languages … --configs … --variants …`, `python -m tools.free_stack_v2 pool --stage enriched`, `grade --enriched --languages both`, `python -m tools.free_stack_enrichment report --split confirm` | `ranked-lattice-*-enriched.jsonl`, `works-*-enriched.jsonl.gz`, `grades-*-enriched.jsonl` (files of their own) and `eval/launch/free-stack-v3/enrichment-confirm.json`; CI regenerates it. **Run ranking jobs one at a time against the hosted reranker if latencies matter** (parallel jobs inflate them), and one process per file: concurrent appends corrupted a line once |
| Exploration and shortlist | `python -m tools.free_stack_explore score\|shortlist --split heldout` | `eval/launch/free-stack-v3/explore-heldout.json`, `shortlist.json` — frozen before the sealed set is scored |
| Blind spots | `python -m tools.free_stack_blindspots --split heldout\|confirm` | `eval/launch/free-stack-v2/blindspots-*.json` |
| Topology decision | `python -m tools.free_stack_topology --split confirm` | `eval/launch/free-stack-v3/decision-confirm.json` — the sealed set, operational gates first; CI regenerates it |

The order matters: the router runs first because the `after` arm asks retrieval what the router said.
Every step but the report needs the network, and every step but the last three needs a credential.

**Switching enrichment on and off (`FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §15.6).** CORE and Semantic
Scholar are asked only if named: `RETRIEVAL_ENRICHMENT_PROVIDERS='["core","semanticscholar"]'` (a JSON
array; an unknown name stops the boot). **Not before the vendors' terms are settled in writing** — a key
in the environment never switches either on. To stop: empty the setting, or name the provider in
`DISABLED_RETRIEVAL_PROVIDERS`, which overrides it. The wait enrichment may add to a turn is
`RETRIEVAL_ENRICHMENT_GRACE_SECONDS` (default 0.5); the curve it is read from is in
`eval/launch/free-stack-v3/enrichment-confirm.json` (`languages.*.graces`) — lower is faster and gains
less, and zero waits for no one. `RETRIEVAL_RERANK_CANDIDATES_ARABIC` (default 40) is the academic rung's
reranker shortlist for an Arabic question, in passages.

**A refusing provider is waited for within bounds and then left alone.** A `429`/`406` is retried
after its stated `Retry-After` (up to two minutes, else 10 s then 30 s); three refusals in a row open
that provider's circuit for ten minutes, and its remaining cells are recorded `unmeasured` with the
reason. Run `discover --retry-unmeasured` after the rest period to fill only those cells. **There is
no other route to a number for a provider that will not answer** — no proxying, no `User-Agent`
variation — because a figure obtained by defeating a vendor's limiter measures the workaround. arXiv
asks for one request per three seconds on one connection, which is what `pacing.POLICIES` enforces and
what the campaign's pacer reads.

**OpenAlex is billed by the search.** The held-out `discover` asks OpenAlex for roughly two searches
per query per arm; at $1 per 1,000 searches a 200-query campaign is cents, but the key's daily
allowance is real. A run that exhausts it records `rate_limited` or `rejected` for OpenAlex and stops
asking; resume after the UTC day turns.

**In production OpenAlex is the capacity constraint of the retrieval plan** (`FREE_STACK_RETRIEVAL_FINAL_REPORT.md`
§13.8). Every question asks it in English and an Arabic question once more in Arabic. The daily
allowance is `OPENALEX_DAILY_SEARCH_CALLS` (default 900 — the $1/day free allowance less 10%); when it is
spent the pacer refuses OpenAlex, the turn retrieves from Crossref alone and `academic_paced_out` names
the refusal. On one day a week the retraction sweep takes about 500 of them (§32.164), and 160 on
the others. At 10,000 turns a day the default serves ≈ 7% of turns with OpenAlex; serving all of them
costs ≈ $12.83 a day (`decision.json`, `operations.capacity`). Raise the setting to buy participation.

**What the held-out set may and may not be used for.** It confirms decisions frozen before it was
read. It is *spent* for any decision later tuned on it: a change to the plan, the weights or the
reranker configuration chosen by reading its results needs a new held-out set (v3), authored and
frozen first (`python -m tools.free_stack_split freeze`), not a reuse of this one. A `contradicted`
verdict goes to the founders with the numbers; nothing in the plan changes on the tool's authority.

### The two outbound pacing controls, and what moves them

Both are politeness promises Eulen makes on a third party's behalf, and both are Redis-backed
so they hold across replicas. They are set in different places, deliberately: a per-host rate
is Eulen's own norm and is configuration, while a vendor's ceiling is a fact about that vendor
and lives in code (§32.73, §30.3 — no vendor-named variables).

| Control | Where it is set | Default | What it promises |
|---|---|---|---|
| Per-host fetch rate (§21.4) | `FETCH_HOST_REQUESTS_PER_MINUTE` | **60/min (1/s)** | that no single host sees more than a request a second from Eulen, fleet-wide, with a burst of 6 covering one turn's own fetches |
| Search-vendor discovery rate (§32.11, §32.73) | `eulen/knowledge/external/pacing.py` `POLICIES` — no environment variable | **Brave 5/s, Tavily 1/s** | Brave an order of magnitude under its published 50 req/s; Tavily at §21.4's one-a-second norm (60 a minute), under its published 100 a minute for a Development key and 1,000 for a Production key; the only bound on a burst of simultaneous turns |

**Raising either is a politeness decision rather than a tuning one.** 60/min is the standing
norm for an identified crawler that obeys `429`/`Retry-After`, and 5/s is a tenth of Brave's
published 50 req/s. Neither is approached in normal operation, which is the
point: they exist for the burst, and a limit that is never reached is still doing its job.

**A refusal looks different in the two cases, deliberately.** A per-host refusal drops that one
URL (`ThrottledError`) and the rung still answers with whatever else it read. A vendor-ceiling
refusal skips the whole rung as `not_checked`/`rate_limited` and never reaches the credit
reservation, so the student is not billed for a call that was not made.

**Changing either value moves the §33.1 item 7 harness with it.** The harness reads both from
these settings and builds its per-host throttle through the request path's own constructor
(`build_host_throttle`), so there is no second set of numbers to keep in step.

---

### Outbound vendor pacing (§32.73)

Every call Eulen makes to a content API passes one gate, whose policy lives in
`eulen/knowledge/external/pacing.py`: vendor facts in code rather than in the environment
(§30.3), and one row per vendor with its derivation beside it. Retrieval rungs take their slot
as interactive work; §32.40's sweep, §14.3's monitoring and Deep Research's batches take theirs
as *background* and can never spend the reserve a turn needs.

| Vendor | Rate | Burst | Daily | Basis |
|---|---|---|---|---|
| OpenAlex | 1/s | 2 | 900 (`OPENALEX_DAILY_SEARCH_CALLS`) | $1/day ÷ $0.001 a search, less 10% |
| DOAJ | 2/s | 5 | — | their documented "two requests per second ... bursts of up to five"; the earlier 1/s reading was wrong, and the `403`s it was blamed for were DOAJ's edge refusing a `User-Agent` containing `bot`, not the rate (`pacing.py`; re-measured 2026-10-06: `403` with `bot`, `200` without) |
| Crossref | 1/s | 2 | — | §21.4's norm, under every figure Crossref states: its API docs give 10/s polite and 5/s public, and its live response headers (read 2026-10-06) give 3/s and 3 concurrent with a `mailto`, 1/s and 1 concurrent without |
| PubMed | 3/s | 2 | — | their unkeyed 3/s |
| arXiv | 1 per 3 s | 1 | — | their stated rule, plus one request in flight |
| Springer | 100/min | 2 | 400 | their 100/min and 500/day, less 20% |
| CORE | 1 per 6.6 s | 1 | 500 | the lowest registered tier its documentation states, until a tier is named: 10 tokens a minute, 1,000 a day, one token per search (measured); the day is halved so a rolling 24 hours cannot exceed 1,000 |
| Semantic Scholar | 1 per 1.1 s | 1 | — | their "1 RPS on all endpoints" with a 10 % margin; one row for every request to the host. A `429` costs 1.1 s, not a minute: the gateway sheds load whatever the spacing (report §14.2) |
| Brave | 5/s | 5 | — | 50/s published, less an order of magnitude |
| Tavily | 1/s | 2 | — | §21.4's norm (60 a minute), under its published 100 a minute on a Development key and 1,000 on a Production key |
| Firecrawl | 1 per 12 s | 5 | — | the **Free** plan whatever the account is on (founder decision, 2026-10-06): 10 requests a minute (burst 5 plus a minute of refill never exceeds 10), 2 concurrent browsers (`max_in_flight`), 1,000 credits a UTC month (`monthly_credits`, held at a scrape's worst case and refunded to what it billed). Every Firecrawl call passes it: rung 4's `search_papers` and `read_paper`, the fetch ladder's rung-2 scrape and §14.3's monitoring |

**Elicit's row is gone, not just dead.** It carried a 50/min rate, penalty 300s (their stated
100/min-per-IP block, halved) until the 2026-09-18 removal (§10.8); the provider module, the
row and everything that called either are deleted, not merely unreachable.

**Inside a turn a refusal is a skip, never a wait.** Every penalty is longer than the whole
≤8-second descent — 60 seconds by default, longer where a vendor states the length of its own
block — so a wait could not succeed. What a refusal looks like depends on who was
skipped: a refused academic provider is one fewer source in rung 3's fan-out; a refused vendor
with a rung of its own is `not_checked`/`rate_limited` for that rung; and a rung whose *every*
provider was refused is `not_checked`/`rate_limited` rather than `error` or `empty`.

**What to do about each `provider_refusal` code on the fan-out log line:**

| Code | Means | First action |
|---|---|---|
| `rate` | The vendor's own rate is spent | Nothing at launch volumes. Sustained means the ceiling is below real demand — revisit the row against measured `retrieval_events` |
| `single_flight` | Another replica holds arXiv's one slot | Nothing. This is arXiv's rule working |
| `cooldown` | The vendor signalled overload, failed several calls in a row, or refused the credential or the plan | A `429`-driven cooldown clears itself. Repeated cooldowns with a `401`, `402` or `403` behind them are a key, plan or balance problem, not load |
| `daily_budget` | A metered allowance is spent for the UTC day | Nothing at launch volumes. Sustained means a free tier is being relied on past its allowance |
| `concurrency` | Every slot of the vendor's concurrent-request allowance is held (`max_in_flight`: Firecrawl's two) | Nothing on its own; the call is skipped, not queued. Sustained means more simultaneous scrapes than the Free-plan ceiling Eulen keeps, which is a decision to raise the row, not a fault |
| `monthly_budget` | The UTC month's credit allowance cannot hold this call (`monthly_credits`: Firecrawl's 1,000) | Nothing is wrong. Firecrawl rungs are skipped until the 1st; raising the row is a founder decision, because the ceiling was chosen |

**To stop calling a vendor entirely**, set `DISABLED_RETRIEVAL_PROVIDERS` (§32.44) — a JSON
array of vendor names — rather than editing a rate. An unrecognised name refuses to boot, so a
typo cannot look like a working disable.

**If the broker is down the gate fails open and logs it.** Retrieval keeps working and the
vendor ceilings are unprotected until Redis returns, including arXiv's single-connection rule.
That direction is deliberate (§4.4: Redis is never the system of record) and the log line names
it, so an incident is visible rather than silent.

---

## 7a. The §21 security review

§12 requires "security review across §21 in full". This is that review, one row per
subsection, stating where the control lives and what was checked. It is a record of a
pass, not a claim that the surface is unattackable.

| § | Control | Where it lives | Checked |
|---|---|---|---|
| 21.1 | API key and credential protection | `observability/redaction.py`, `knowledge/external/scrub.py` | Credentials resolve per request from a reference, never a literal; every tool exception is scrubbed before it can reach the model or a log; the redactor snapshots live configured secrets and strips them from free text; §25.4's export reuses the *same* predicate |
| 21.2 | Anti-scraping / anti-cloning | `accounts/errors.py`, `security/ratelimit.py` | No error distinguishes rejection causes a prober could walk; "does not exist" and "is not yours" share one code; no response names a model, a vendor, a retrieval tier, a silo or a tool |
| 21.3 | Prompt injection and jailbreak defence | `inference/prompt.py`, `knowledge/external/boundary.py` | Externally fetched content enters as ordinary user-role content and never as instruction; the tool-selection function receives no skill- or reasoning-derived input (§32.33, §32.50) |
| 21.4 | The retrieval-side choke point | `knowledge/external/{guard,antibot,sanitize,boundary}.py` | One pipeline: `fetch → anti-bot gate → sanitize → trafilatura → chunk`; SSRF guard resolves-then-validates-then-pins against DNS rebinding |
| 21.5 | Memory poisoning | `memory/lifecycle.py` | Only the student's own authored turns are extraction candidates; `safety_sensitive` can never override a guardrail |
| 21.6 | Upload safety | `knowledge/ingestion/{hardening,sniff}.py` | Declared MIME type never trusted; PDFs structurally sanitised; code files never executed |
| 21.7 | Transport and application hardening | `security/headers.py`, `observability/sentry.py` | **Phase 12's own addition.** CORS explicitly configured and never permissive, credentials off; strict header set including a CSP that forbids framing and every resource load; HSTS only over TLS; Sentry scrubbing configured before first deploy |

**Three findings from this pass, and what was done about each.**

1. **CORS and the security headers did not exist.** §21.7 is Phase 12's row in the coverage
   map and they are now implemented, with the middleware written against the raw ASGI
   interface so §7.5's SSE is not buffered.
2. **`GET /v1/library/items/pin` raised on every paginated passage.** Copying the source
   chunk's `page` without its `bbox` violates §10.4's mandatory-together constraint. Fixed
   by copying neither, which is what the function's own docstring already reasoned toward:
   the new document has no page image for a rectangle to point at.
3. **The account-export surface needed a credential of its own.** It is authenticated by
   `ADMIN_API_SECRET` rather than by Track A's shared secret, because one secret for both
   would hand Track A the ability to assemble a student's complete record.

---

## 8. Migrations and rollback

**Expand-migrate-contract, run as a release step rather than at boot** (§30.4). Every
migration is backward-compatible with the previous application version, so a rollback never
needs a down-migration against live data.

```
uv run alembic upgrade head        # release step, before the new version serves
uv run alembic downgrade -1        # development only
```

A rollback is a deploy of the previous image, not a database operation. The schema the new
version added is one the old version ignores.

**The release step of an image from before a migration fails once that migration has run**:
`alembic upgrade head` finds a revision it has no file for and stops with `Can't locate revision
identified by`. Where the deploy runs that step, go back with a new commit that reverts the code and
keeps every migration file, never with one that takes a migration file away. This holds for every
entry below that calls a rollback a deploy of an earlier image.

**0023 (the ingestion closure)** is expand-only: `corpus_documents.ingestion_version` (default
`1`), `corpus_page_images`, `corpus_document_references`, `ingest_status_changed_at` on
`attachments` and `library_items`, and a nullable `turn_requests.attachment_ids`. The previous
version never reads any of it, so a rollback is a deploy of the previous image. **Running the
book-library batch after this release re-reads every existing book once**, because the pipeline
version moved from 1 to 2 (`knowledge.ingestion.INGESTION_VERSION`): that is how the corrections
reach documents the byte-digest skip would freeze, and it **bills OCR for every scanned page once**
(approved 2026-10-12). Those pages are checkpointed as they are read (`ocr_page_results`), so a run
that fails part-way resumes at the page it stopped on and the next version bump re-reads without
re-billing; run it deliberately, with the budget alert (§7) in view. A manifest-only change (title,
silo, language, licence) is applied without re-extraction. The same migration creates
`ocr_page_results`, which the previous version never reads.

**Ingestion version 3** (no migration; `knowledge.ingestion.INGESTION_VERSION` 2 to 3, approved
2026-10-17) changes what the same bytes ingest to: a page the structural parser failed on is read
by OCR instead of dropped, a page set in a font that maps to no Unicode goes to OCR instead of
being indexed as wrong letters (§32.86), footnotes are kept (§32.87), the cells of tables reach
the index and any line of the text layer the layout model drops is put back (§32.91), and every
page of a document is recorded (§32.92). **Migration 0040 adds `corpus_document_pages`** (expand-only, one table, no backfill; a document ingested earlier has no rows, which reads as *not recorded*). **Nothing has to be
re-read on the first deploy:** no production environment or book library existed when this
shipped (stated by the founders, 2026-10-17), so every document is first ingested under version
3. The bump matters from the next change that moves the version: a batch run re-reads every
book below it, which for a scanned book is served from the OCR checkpoint and not billed again,
and for a born-digital one is Docling's time plus re-embedding. A student upload is never
re-read; it is ingested under the current version when it is uploaded. A refusal for pages
nothing could read is `parse_failed` to the student, and the log line
`An upload could not be read` carries `ingestion_failure` naming the pages.

**Ingestion version 6** (no migration; what each version changed is listed at
`knowledge.ingestion.INGESTION_VERSION`) has the next `ingest` run read every book below it once.
A scanned page comes from the OCR checkpoint and is not billed again, except a page past 40
megapixels: earlier versions left those out, so OCR reads them for the first time. A born-digital
book costs Docling's time. Every book's chunks and pages are embedded again, within the daily spend
ceiling that is checked before each book. A student's upload is not read again. From this version
a run also gives an unchanged book the page vectors it lacks, and counts it as `updated`.

**Reference-manager continuation** (no migration; founder decision 2026-10-27) changes the
arguments of three queued jobs. `import_zotero`, `import_mendeley` and `import_reference_file`
now take a position, the counts so far and the sync they belong to, because a library or file
larger than `REFERENCE_MANAGER_IMPORT_MAX_ENTRIES` is written across several runs, each queuing
the next. `api` also hands `import_reference_file` the file's declared SHA-256. Every new
argument has a default, so a new worker runs any job an old `api` or worker queued. The reverse
fails: an old worker cannot accept the new arguments. **So deploy `worker-long-running` before
`api` for this release, and roll it back after `api`.** If a job does land on an old worker
during the overlap, it fails after its retries. An EndNote upload must then be uploaded again,
and a sync stops at `truncated` until the student syncs again (dedup skips what was already
written). Nothing is written wrong.

Each continuation is queued under one job id per sync and position. ARQ refuses that id while
the job waits or runs, and for `KEEP_RESULT_SECONDS` (an hour) after it finishes. That window
outlasts every retry, so a run retried after queuing its successor never starts a second
chain (proved against a real Redis in `test_a_real_queue_takes_one_continuation_per_sync_and_position`).
Three limits are accepted with it, because each costs work or a delay and never a wrong record:

- **A retried run counts its own writes as `skipped`.** Its first attempt wrote the entries
  and failed afterwards; the retry finds them already there. The Library is right; only the
  sync's `imported`/`skipped` split is off, and only after a retry.
- **"Sync now" during a continuing sync starts a second sync beside it.** Each is its own
  chain, so neither is refused. Dedup keeps the Library right. The vendor is asked twice, and
  the connection's outcome follows whichever run recorded last until both end at `ok`.
- **A Zotero item deleted between two runs of a sync shifts the offsets after it**, so up to
  as many items as were deleted are not read by that sync. The next sync, which starts at the
  beginning, imports them.

**0021 (study-group history and invite revocation)** adds `study_group_events`, a nullable
`study_group_invites.revoked_at` and two indexes. Rolling back leaves the history written but
unread. Two limits ship with it, `STUDY_GROUP_MAX_OWNED` (10 live groups per account) and
`STUDY_GROUP_MAX_MEMBERS` (50 seats per group, members plus open invites); both are read at
request time, so changing one is a restart and never a migration, and lowering one refuses new
groups and invites without touching any group that already exceeds it.

**0020 (memory anchors and the ceiling's ownership marker, §11.7, §32.77)** adds
`user_memories.university_id`, `user_memories.major_id`, `user_memories.edited_by_student_at`
and `users.context_changed_at`, all nullable, and backfills nothing: a fact written before it
depends on nothing, exactly as it always behaved, and no anchor is inferred from text. The
previous version ignores the columns, so rolling the image back leaves facts that are
anchored applying in every context again. `alembic downgrade` drops the columns and keeps
every row.

**0018 (the exact-cost ledger)** adds `ledger_lines` and nullable columns only; the held and
charged credit columns keep their physical names. Rows written before it carry a null
`credit_usd` — they were charged in peg-era credits — and no balance is converted. Rolling
back leaves `ledger_lines` written but unread, and the previous version settles against
`credit_ledger` exactly as it did.

**0085 (who a designation named)** adds `institution_events.admin_user_id` and
`previous_admin_user_id`, both nullable with `ON DELETE SET NULL`, and a check that only an
`admin_designated` row sets them, apart from a `provisioned` row naming the admin the provisioning
set (the first designation; never a previous admin). Nothing is backfilled: the account a past
designation replaced was never recorded, so rows from before it show both as null. The previous version never
writes either column, so every row it writes satisfies the check, and rolling the image back
leaves the columns unread. It also renames 0050's two checks, which the naming convention had
prefixed twice, to `ck_institution_events_operator_attributed` and `…_stripe_attributed`.
`alembic downgrade` drops the check, the keys and the columns, names those checks back, and keeps
every row.

**0104 (seats added, keys replaced)** adds `institution_events.seats` and `.discount`, both
nullable, two event kinds and two checks. Nothing is backfilled. The previous version writes none of
it, reads the two kinds as `unknown`, and still redeems an added seat. `alembic downgrade` drops the
columns and checks and keeps every event, seat and key.

**0105 (when an address was asserted)** adds `users.email_asserted_at`, nullable, and backfills
nothing: until an account's next change of address any token may set it, as before. The previous
version ignores the column. `alembic downgrade` drops it and keeps every address.

**0106 (citations indexed by passage)** adds an index on `message_citations.chunk_id` and one on
`document_citations.chunk_id`, and changes no row. Each table takes no writes while its index is
built. `alembic downgrade` drops both.

**0107 (what each account agreed to)** adds `consents` and gives no account a row, so every account is
asked the next time it is used. **Deploy the frontend that asks first**: until a person can agree,
every change they make is refused with `consent_required` (§5.7). The previous version ignores the
table and asks nobody. Scheduled tasks, queued messages, recaps and reminders of every existing
account wait until it accepts. `alembic downgrade` drops the only record of who agreed to what; export it
first, or roll forward.

**0108 (accounts erased)** adds `account_erasures`. The previous version ignores it. `alembic
downgrade` drops the record of requests answered, and the list of stored files still to delete; export
it first, or roll forward.

**0109 (suspended and closed accounts)** adds two empty columns to `users` and the table
`account_actions`. **The previous version lets every suspended or closed account back in**, so after a
rollback expect them to sign in until you roll forward. `alembic downgrade` drops who was shut out and
why; export it first.

**0110 (notices of a change)** adds `account_notices` and `account_notice_deliveries`. The previous
version ignores them. Do not downgrade past it while a notice is part-way: the record of who was told
goes with the tables, and the notice would start again from the beginning.

**0111 (plans given by staff)** adds the plan status `granted`, three plan-history reasons, the
tables `plan_grants` and `plan_renewal_stops`, and an index on `lower(users.email)`. **The previous
version cannot read `granted`**: `subscriptions.status` is a strict column (below), so every request
of an account on a granted plan fails until the newer image is restored. **Before rolling the image
back past this release, revoke every open grant** (§5), and check that
`SELECT count(*) FROM plan_grants WHERE ended_at IS NULL` answers 0. Give them again once you have
rolled forward: `plan_grants` keeps who had what, until when and why. The previous version ignores
both tables. It has no `sweep_expired_grants` job, so the one `due_work` row left behind is
dispatched once and fails; this release seeds it again when it starts. **Rolling forward can lose
the same row.** A `worker-scheduled` of the previous version that is still running while this one
is deployed fails the job it does not know, and the job is what schedules its next run. Railway
deploys every service at once, so the order cannot be chosen there. Once this release runs
everywhere, `SELECT 1 FROM due_work WHERE kind = 'sweep_expired_grants'` must return a row. On a
healthy system the row is missing for a moment every quarter of an hour, between the scheduler
handing the job over, which deletes it, and the job starting, which writes the next one. So if
it is not there, ask again after a minute; if it is still not there, restart `scheduler`, which
seeds the row when it starts. `alembic downgrade` drops both
tables, and with them who was given a plan and whose renewal was stopped; export them first, or roll
forward. The status stays in the database either way, because Postgres cannot drop an enum value.

**0112 (who pays for a call in flight)** adds `call_exposures.absorbed`, not null and false by
default. The previous version neither reads nor writes it, and a row it inserts takes the default.
`alembic downgrade` drops the column and keeps every row.

**0113 and 0114 (the six hold columns go, over three releases; §32.156).** Only `api` runs
migrations, and the scheduler and the workers start on their own, so each of the three is merged
only once the one before it is the active deployment of every service. Railway's `SUCCESS` is
not that proof for a service without a health check (§1): read each service's log. Both migrations
wait at most five seconds for a table's lock and fail the deploy rather than queue the ledger
behind them; a failed deploy changes nothing and is run again.

1. **0113, with no code.** `credit_ledger.estimated_credits` gets a default of zero. Expand-only:
   the running version writes the column itself. `alembic downgrade` takes the default away and
   keeps every row. Before the second release is merged, `api`'s active deployment must be this
   release's commit: its pre-deploy command is what runs the migration, a failure there fails the
   deployment, and the previous one then keeps serving. The migration itself logs nothing.
2. **No migration.** The hand-back of older holds is removed and the six columns are no longer
   mapped; a row written without `estimated_credits` takes the default from step 1. A rollback is a
   deploy of the previous image. Before it is merged, every `sweep_holds` run since holds stopped
   must have logged `legacy_holds_returned=0`: nothing hands an older hold back afterwards. Before
   the third release is merged, every service must be running this one: `sweep_holds` logs
   `actions_released=N movements_applied=N` with no `legacy_holds_returned`, and every other
   service's active deployment is this release's commit and its log shows it started.
3. **0114, the contract. Not reversible.** It drops `estimated_credits`, `retained_credits`,
   `retention_charged_credits` and `retention_closed_at` from `credit_ledger`, and
   `credits_reserved` from `deep_research_runs` and `council_sessions`. A rollback of this release
   is a deploy of the second release's image. **An image older than the second release can no
   longer run** once 0114 has: it selects columns that are gone. `alembic downgrade` restores the
   six columns empty, `estimated_credits` at zero and the rest null. The dropped values are not
   restored.

**0115 (`credits_settled` goes from runs and sessions, over two releases; §32.157).** The rule of
the entry above holds: the second release is merged only once the first is the active deployment
of every service, read from each service's log.

1. **No migration.** `deep_research_runs.credits_settled` and `council_sessions.credits_settled`
   are no longer mapped. No code ever gave either a value or used one, and both are nullable, so a
   row written without them needs no default. A rollback is a deploy of the previous image. Before
   the second release is merged, every service's active deployment must be this release's commit
   and its log must show it started.
2. **0115, the contract.** It drops the two columns, which hold nothing. It waits at most five
   seconds for each table's lock and fails the deploy rather than queue requests behind it; a
   failed deploy changes nothing and is run again. `task_runs.credits_settled` stays. A rollback of
   this release is a deploy of the first release's image. **An image older than the first release
   can no longer run** once 0115 has: it selects columns that are gone. `alembic downgrade`
   restores both columns, null.

**0116 (whether web search was the person's own choice, over two releases; §32.160).** The rule of
the two entries above holds, because every service reads `users`: the second release is merged only
once the first is the active deployment of every service, and `api`'s active deployment must be the
first release's commit, since its pre-deploy command is what runs the migration.

1. **0116, with no code.** `users.web_search_chosen`, not null and `false` by default, and `true`
   for every account whose web search is on, and for every one whose web search is off but that has a
   `web_search_call` in `credit_ledger`: a search is admitted only while it is on, so they turned it
   off. That release neither reads nor writes the column.
   - *The locks.* The ledger is read first, without holding `users`. The migration then waits at
     most five seconds for `users`, and requests that arrive meanwhile wait behind it. Not getting it
     fails the deploy, which changes nothing and is run again. Once it has `users`, requests wait
     until it commits. Measured on 2026-12-31, on a laptop, with 100,000 accounts and two million
     ledger rows: under half a second to read the ledger, and about a second holding `users`.
   - *Going back.* This release has no code, so there is nothing in it to roll back. If an older
     version is needed for another reason, revert that code in a new commit and keep this migration's
     file.
2. **No migration.** The code reads and writes the column. A rollback of it is a deploy of the first
   release's image, which has the migration's file and reads `web_search_enabled` alone. Every
   release writes that as the person set it, so whoever chose keeps their choice, and web search is
   off for whoever only had it by default. A person who turns it off for the first time while that
   image runs is not recorded as having chosen.

**Do not run `alembic downgrade` past 0116 once the second release has served anybody.** It drops the
only record of who turned web search off, and rolling forward again would give those people the
default. Export the ids first (`SELECT id FROM users WHERE web_search_chosen AND NOT
web_search_enabled`) and set the column for them again, or roll forward.

**0117 (which paper a stored document is, over two releases; §32.164).** The rule of the entries above
holds, because every service reads `corpus_documents`: the second release is merged only once the
first is the active deployment of every service, and `api`'s active deployment must be the first
release's commit.

1. **0117, with no code.** `corpus_documents.source_name`, nullable, and `fastupdate = off` on
   `ix_source_records_external_ids`, whose pending entries are filed in the same step. That release
   neither reads nor writes the column.
   - *The locks.* `ACCESS EXCLUSIVE` on the index, which stops every new query on `source_records`,
     then on `corpus_documents`, both until the migration commits. No row is read or rewritten under
     them. The entries, 4 MB at most, are filed before the index is locked. Each lock is waited for
     five seconds at most; not getting one fails the deploy, which changes nothing and is run again.
   - *Going back.* This release has no code, so there is nothing in it to roll back. If an older
     version is needed for another reason, revert that code in a new commit and keep this migration's
     file.
2. **0118, and the code that writes and reads the column.** 0118 names the papers and web pages
   stored by then, from the identifiers in `source_records` and the addresses in `web_cache`. It
   reads both tables in full: about six seconds with 150,000 rows and 50,000 documents.
   - *The locks.* Row locks alone, on the documents it names, until it commits. It waits for
     nobody: a document a turn is writing is passed over and is named when a search next finds it.
   - *Who waits for it.* A turn that writes one of those documents, and behind it every other that
     stores sources, because the first holds the lock they share (`lock_lexeme_statistics`): 5.1
     seconds at most with 30,000 documents, measured on 2026-12-31. The rows are locked only once
     both tables have been read. Production held 287 documents to name that day. Run the count below
     first: if it is in the tens of thousands, deploy when few people are studying.
   - *Going back.* Revert the code in a new commit and keep 0118's file: the image of the release
     before has no file for it, and `api` would stop at `alembic upgrade head`. The code before
     ignores the names, checks earlier evidence no more, and leaves the documents it stores unnamed.
   - *What is unnamed*: before it, what 0118 will try to name; after it, what is not checked when it
     is used again:
     `SELECT count(*) FROM corpus_documents WHERE source_name IS NULL AND kind IN ('paper', 'web')
     AND owner_user_id IS NULL;`

**An upload names the reservation it is read for** (no migration). Until an engine has read it,
`ingest_engine` on `attachments` and `library_items` holds `reading:<reservation id>`, also after it
failed, so that a job the queue delivers again cannot act on a file its student has sent again since
(`EULEN_BACKEND_ARCHITECTURE.md` §24.3). Jobs already queued need nothing, and an upload the previous
version opened has no such value and is treated as before. The previous version never clears the value
when a failed file is sent again, which leaves two cases, both uncharged and both ended by
`sweep_stalled_ingestions` after two hours as `interrupted`, when the student can send the file again:

- *While both versions run.* A file opened by the new `api` that fails and is sent again to an old
  `api` still running is not read by a new worker, and waits as `pending`.
- *After a rollback.* A picture that had failed, is sent again, and whose text then cannot be read,
  waits as `processing`. `UPDATE attachments SET ingest_engine = NULL WHERE ingest_status = 'failed'
  AND ingest_engine LIKE 'reading:%'`, run once the previous version is the only one running, avoids
  it.

One case can still be charged twice, as it could before: a file that the previous version read and
charged, whose worker died before closing its action, and that the student sends again within about two
hours of the release. Its first reading named no reservation, so it cannot be told apart.

**0119 (a plan found by its processor customer; §32.165)** adds an index on
`subscriptions.stripe_customer_id` and changes no row. The table, one row for each account that ever
had a plan, takes no writes while the index is built. The previous version's statements stay valid,
so it ships with its code in one release. `alembic downgrade` drops the index.

**0120 (which paper an uploaded PDF is, over two releases; §32.167).** The rule of 0117 holds, because
every service reads `source_records` and `corpus_documents`: the second release is merged only once
the first is the active deployment of every service, and `api`'s active deployment must be the first
release's commit.

1. **0120, with no code.** `source_records.title` and `corpus_documents.stated_dois`, both nullable.
   That release neither reads nor writes them.
   - *The locks.* `ACCESS EXCLUSIVE` on `source_records`, then on `corpus_documents`, both until the
     migration commits. No row is read or rewritten. Each lock is waited for five seconds at most;
     not getting one fails the deploy, which changes nothing and is run again.
   - *Going back.* This release has no code, so there is nothing in it to roll back. If an older
     version is needed for another reason, revert that code in a new commit and keep this migration's
     file.
2. **The code.** Every upload keeps the DOIs its opening pages print, and a PDF that is a retracted
   paper, or is headed by one, says that the paper was retracted. Nothing is run by hand.
   - *Files already stored* are read by `read_stated_dois`, due an hour after `scheduler` starts:
     a worker still on the previous version would lose its row. A file the previous version stores
     after that is read a day later. None is left when this is 0:
     `SELECT count(*) FROM corpus_documents WHERE kind = 'user_upload' AND content_sha256 IS NOT NULL
     AND stated_dois IS NULL;`
   - *The titles* come with the next daily `refresh_retractions`, most or all in that run and the
     rest in the one after. Until a work has its title, nothing is said of a file that is that work.
     Still to be asked for:
     `SELECT count(*) FROM source_records WHERE retracted AND doi IS NOT NULL AND title IS NULL;`
     A title of `?` is a work Crossref gave no record of, which is asked about again once a week.
   - *Going back.* Revert the code in a new commit and keep the migration's file. The previous
     version ignores both columns, and the uploads it stores are read when this one is back. Its
     worker does not know `read_stated_dois` and refuses it once, which the log says; the row is
     made again when this version's `scheduler` starts.

**0121 (the Eulen Kit, over two releases; `EULEN_BACKEND_ARCHITECTURE.md` §16.7, §32.168).** The rule
of 0117 holds, because every service reads `threads`, `turn_requests` and `attachments`: the second
release is merged only once the first is the active deployment of every service, and `api`'s active
deployment must be the first release's commit.

1. **0121, with no code.** The tables `kit_keys` and `kit_requests`, and the columns
   `threads.kit_key_id`, `threads.kit_knows_me`, `turn_requests.instructions`,
   `turn_requests.reasoning_level` and `attachments.kit_key_id`. That release neither reads nor
   writes them.
   - *The locks.* `ACCESS EXCLUSIVE` on `threads`, `turn_requests` and `attachments`, until the
     migration commits. No row is rewritten; `threads` and `attachments` are read, to validate empty
     foreign keys and to build empty partial indexes, and the unique index over an account's files
     (`uq_attachments_owner_user_id_sha256`) is built again. The foreign keys of the two new tables also hold
     back writes to `users`, `messages`, `deep_research_runs` and `council_sessions`, which
     nothing reads through. Each lock is waited for five seconds at most; not getting one fails the
     deploy, which changes nothing and is run again.
   - *Going back.* This release has no code, so there is nothing in it to roll back. Keep the
     migration's file.
2. **The code**, with the Kit still off. Nothing changes for anyone until it is turned on.
   - *Going back before it is turned on.* Revert the code in a new commit and keep the migration's
     file.
   - *Going back afterwards.* The version before shows a Kit conversation as an ordinary one. Turn
     the Kit off and delete nothing; before reverting, archive those conversations:
     `UPDATE threads SET archived_at = now() WHERE kit_key_id IS NOT NULL AND archived_at IS NULL;`
     It also finds a file a key brought as one of the account's, under the name the key gave it.
   - *An account erased by that version* leaves its keys and the requests that had no conversation.
     They hold no content. Once the Kit's version is back, erase the account again, which takes
     them; or delete them by hand:
     `DELETE FROM kit_requests WHERE user_id = '…'; DELETE FROM kit_keys WHERE user_id = '…';`

**An institution's history survives a rollback past a new event kind, from this release on.**
Postgres cannot drop an enum value, so a kind a later release adds to `institution_event_kind` stays
after its code is rolled back. This release reads such a row as `kind: "unknown"`, with the stored
label in `unknown_kind`, in `GET /internal/v1/admin/institutions/{id}` and every response that
carries the history; it never writes one. A release built before it (0079 to 0084) cannot read an
unknown kind and fails that institution's history until the newer image is restored.

**What every other native enum column does with a value it does not know, from the release that
shipped this note on** (the founders' decision of 2026-12-14). Each column is one of two kinds, and
`tests/eulen/data/test_enum_tolerance.py` fails on a new column that is neither. No migration came
with this: the Postgres types and labels are unchanged.

- **Tolerant: histories, audit records and values only ever shown.** Nothing decides anything from
  them, so a later release's value is read as an `UnknownEnumValue` and the row is kept:
  `institution_events.kind`, `.from_status`, `.to_status`; `study_group_events.kind`, `.role`;
  `entitlement_snapshots.from_tier`, `.to_tier`, `.from_status`, `.to_status`, `.reason`;
  `picture_moderations.action`; `ledger_lines.kind`, `.attribution`, `.cause`;
  `retrieval_events.state`, `.not_checked_reason`; `generations.purpose`, `.failure_cause`;
  `card_set_attempts.scope`; `study_group_reports.resolution`.
  A response that shows one carries `unknown` with the stored label in an `unknown_…` field beside
  it: the operator's institution history (`unknown_from_status`, `unknown_to_status`), picture
  moderation history (`unknown_action`) and view of an account's plan history
  (`unknown_from_tier`, `unknown_to_tier`, `unknown_from_status`, `unknown_to_status`,
  `unknown_reason`), and the student's card attempts (`unknown_scope`) and
  group reports (`unknown_resolution`). The account export (§25.4)
  carries the label as stored, and the capability-state metric counts it under its label. SQL that
  only filters or sums on these columns never reads a value back and is unaffected.
- **Strict: every column a business rule branches on fails closed.** Subscription, institution,
  seat and fallback state; the credit ledger, balance movements and windows; roles; job, run,
  export and ingest states; editor and card kinds; languages and preferences; and three columns
  that look like display but are not: `notifications.category` (delivery decides from it whether
  the category is on, which unsubscribe link to sign and which email to write),
  `profile_pictures.source` (it chooses which picture is shown) and `document_revisions.origin`
  (the writer's history attaches a request's instruction only to an assistant revision). Read as an `UnknownEnumValue`, an
  unknown status would make every `is` / `in` test on it quietly false, and a rule could grant
  entitlement, charge or skip a refund on the wrong branch, so the read raises `LookupError`
  instead. During a rollback past a new value in one of these columns, every request that loads
  a row holding it fails until the newer image is restored, and an account export that reaches
  such a row is retried and then closed as `failed` with `error_reason = LookupError`, never
  assembled from part of the record. The full list, with the reason for each, is `STRICT` in that
  test. Adding a value to one of them carries the old rollback cost, so treat it as such.

**This protects rollbacks to this release and later ones only.** A release built before it reads
every one of these columns strictly, as before.

---

## 8a. Loading the academic catalogue

The universities, majors and courses people pick from (§5.4, §32.127, §32.128) ship with the
backend, one file per university under `eulen/accounts/assets/catalogue/<country>/`. Nothing is
ever typed into the tables by hand, and nothing a file does not say is filled in.

**A deploy loads it by itself.** The pre-deploy command runs the migrations, then:

```
python -m eulen.accounts.catalogue sync
```

It loads the bundled catalogue where the database holds a different one, and does nothing where it
already holds this one (`catalogue_imports` keeps the digest of what was loaded). The first load
writes about 45,000 courses. A refused catalogue fails the pre-deploy step, so the running release
stays up; the log line `Catalogue refused` lists every reason.

**To change it**, rebuild the files from the collected datasets, review the diff, and deploy:

```
uv run --frozen python -m tools.jordan_catalogue datasets --logos <folder of logos>
```

`datasets/` is not in the repository. A university's own file can also be edited by hand; the tests
validate every bundled file.

**To load a file without a release:**

```
uv run python -m eulen.accounts.catalogue import catalogue.json --check   # validate; write nothing
uv run python -m eulen.accounts.catalogue import catalogue.json           # import
```

**The file** is JSON: `universities`, each with `name_en` or `name_ar` or both, a two-letter
`country`, optional `aliases`, `logo` (the client's file under `public/universities/`) and
`grading`; its `courses`, each with a name, and where the source has them `code`, `other_codes`,
`credit_hours`, `prerequisites` and `outline`; and its `programmes`, each with `major_en` or
`major_ar`, optional `major_aliases`, `faculty_en` and `faculty_ar`, and a `plan` of the courses in
it, by code or by name, with `year` (1–7), `semester` (1–3) and `elective` where known.

**A university's `aliases`** are its abbreviation and the other names people write ("جامعة جرش" for
"جامعة جرش الاهلية الخاصة"), with its former names and the usual spellings. Each one names it in a
message, in a remembered fact and in the list at setup, so a word that usually means something else is
not one: "اليرموك" is also a river. The longest name is read first, so one that holds another
university's belongs in the list: without "German Jordan University", that is read as "Jordan
University". They are edited by hand in the bundled file, and rebuilding the files from the datasets
keeps them.

**The handbook** (`handbook`, optional, §8.3.2) is what the university publishes about studying
there, for the model to answer from: `site`; `sources`, each with an `id`, `title`, `url`, the day it
was `opened_on` and when it was `issued`; `facts`, each with a `topic`, what it `says` in one or two
plain sentences, its `source`, the `quote` it rests on in the source's own words, and `applies_to`
(`bachelor` or `graduate`) where it is not for all; `dates`, each with `what`, `kind`, `term`,
`starts`, optional `ends`, `source` and `quote`; and `pages`, the official pages worth linking. The
kinds and topics are in `eulen/accounts/handbook.py`. It is edited by hand in the bundled file, and
rebuilding the files from the datasets keeps it.

**It goes out of date, so the developers refresh it every year** (founder, 2026-12-22), when universities publish the next calendar
(usually July to September), and whenever one changes its regulations. For each university: open its
`sources`; replace `dates` with the new calendar's; correct any fact the page no longer says, with
its new `quote` and `opened_on`; request every link. Write down only what the page says, and leave
out what it does not. A person can open the University of Jordan's and Jordan University of Science
and Technology's regulations in a browser, which refuse automated requests. Then deploy. A date that
has passed is told as passed, so an old calendar never gives a wrong deadline as a coming one.

**Run `--check` first.** It applies the file inside a transaction it then rolls back, so it
reports exactly what the import would change. A file that contradicts itself (one code for two
courses, one name for two universities) or what is already curated is refused, with every
reason printed and nothing written; fix the file and run it again.

**Each university in the file is replaced as a whole**, and a university the file does not
mention is left alone. A programme it no longer lists is removed; a course it no longer lists is
withdrawn, never deleted, so what students filed under it stays and it can be listed again.
Every import then moves each account that typed a university or major before the catalogue
existed onto the curated row that claims that name; the report's `references_moved` counts the
references moved. Running the same file twice changes nothing the second time.

**Rollback** is importing the previous file. A withdrawn course comes back when it is listed
again; a removed programme comes back with its study plan.

## 9. What this backend deliberately does not do

Stated so nobody looks for it during an incident.

- **No scheduled purge job anywhere** (§4.6). Data retention is indefinite. The only
  scheduled deletions are the object-storage lifecycle rules on `exp/`, `tmp/` and `acct/`,
  none of which is user content.
- **No user-facing archive-everything export** (§4.6). §25.4's export is internal-only.
- **No `robots.txt` consultation** (§32.61), and no bypassing of an authentication or
  paywall boundary. Eulen identifies itself honestly and obeys `429`/`Retry-After`.
- **No revenue event to Track A** (§23.2). Stripe is Track A's own feed and the sole source
  of truth for money.
- **No ETA and no queue position** on a queued turn (§20.3) — neither is computed, so no
  future client can render one.
