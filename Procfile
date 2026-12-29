# The four process roles one codebase runs as (§30.1), declared from the first deploy so
# the process split is legible in the deployment manifest rather than discovered later.
#
# All seven entries are now live. The remaining commented note is about *which dependency
# group each image installs*, not about which code exists.
#
# `worker-post-turn` went live in Phase 4: it processes verified Stripe webhooks (§19.2),
# which is the post-turn class's "seconds, must not block the response" contract applied
# to a payment that has already been acknowledged (§24.1).
#
# `worker-long-running` went live in Phase 9, with §7.7's interactive attachment path.
# §10.3's book-library path is the separate `ingest` process below, and not a queue worker:
# §32.28 makes them separate pipelines sharing a chunk schema, and a book is hours of work
# that a shared queue's time limit would end mid-document. It once had a `batch` queue and a
# worker that nothing enqueued for; there is one way to run it now.
#
# There is one worker entry per queue class, not one worker (§24.2). The classes are
# separated so they can be scaled against each other, and a process draining all of them
# would put a batch of ingestion jobs ahead of a post-turn memory write. The queue is an
# argument rather than an environment variable, on the same reasoning the scheduler
# records for its role: it is a fact about which command ran.
#
# **Dependency groups per image.** Nixpacks installs the runtime dependencies alone; the
# `ingest` group (§27's "Document processing" list -- `docling`, `pdfplumber` and
# the adopted OCR engine's SDK) is what `scheduler`, `worker-interactive`, `worker-post-turn`
# and `worker-scheduled` never import, and §32.1 puts ingestion in its own image for exactly
# that reason. What remains heavy in it is `torch`, behind Docling's layout models; the OCR
# half is now an endpoint and a key, because §10.3.4's gate selected a hosted service and
# the four local engines it beat moved to `bakeoff`. A service asks for the group with
# `EULEN_INGEST_GROUP=1`, which `nixpacks.toml`'s install phase turns into
# `uv sync --frozen --no-dev --group ingest`:
#
#     EULEN_INGEST_GROUP=1   # api, worker-long-running, ingest
#     (unset)                # scheduler, worker-interactive, worker-post-turn, worker-scheduled
#
# **`api` asks, and that is a correction rather than a preference.** §32.44 makes
# availability an *import probe* in the process that answers it, and the process that
# answers `GET /v1/capabilities/attachments` -- and validates `POST /v1/attachments` against
# the same answer -- is `api`. An `api` image without the group does not merely publish
# fewer types: production refuses to start, because hosted OCR is an extension it cannot
# honestly run without (`Unavailable.REFUSES`). `tests/eulen/test_extensions.py` holds that
# refusal, and `tests/eulen/test_nixpacks.py` holds the install phase and its opt-in guard.
#
# The alternative -- publishing from configuration and a declared role rather than from a
# probe -- is exactly the claim §32.44 refuses, so the group follows the endpoint. One
# lockfile still governs all of it (§32.2), and the other four never parse an upload: a
# turn reads what ingestion already extracted. `worker-interactive` and
# `worker-scheduled` do read the text layer of a PDF fetched from the web, with `pypdfium2` and
# `pypdf` from the runtime dependencies (§32.82).
#
# `--factory` is deliberate: `eulen.main` exposes `create_app` and no module-level `app`,
# so importing the module configures nothing (see `eulen/main.py`).
#
# `--forwarded-allow-ips` names the proxies `uvicorn` believes about who sent a request and
# whether it came over HTTPS. The platform's edge reaches this process on a private address, and
# unnamed it is not believed: every request reads as plain HTTP, so no answer carries
# `Strict-Transport-Security` and a redirect points at `http://`. The list is
# `trusted_proxy_networks`' own default (`config/base.py`).
#
# Each line is also its Railway service's start command, set on the service (`OPERATIONS.md` §1).

api: uvicorn eulen.main:create_app --factory --host 0.0.0.0 --port $PORT --forwarded-allow-ips 127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,169.254.0.0/16,fc00::/7,fe80::/10

scheduler: python -m eulen.scheduler

worker-scheduled: python -m eulen.worker scheduled

# Chat turns (§7.9). A turn runs here rather than in the request that asked for it, so a
# dropped connection or an API deploy no longer ends an answer, and a queued turn starts
# with nobody connected. Always on: every answer the product gives is produced here, and
# scaled against `api` on its own, because what it holds is open provider streams.
worker-interactive: python -m eulen.worker interactive

worker-post-turn: python -m eulen.worker post_turn

# Deep Research, Council, attachment and Library ingestion, exports (§24.1). Minutes. Two
# pools in this one process (`eulen.worker.SERVED_WITH`): ingestion, exports and imports at
# ARQ's ten jobs, bounded by memory; Deep Research and Council at enough runs to fill every
# provider slot, bounded by admission. One process, so one pool's worth of connections.
worker-long-running: python -m eulen.worker long_running

# The batch book-library image -- a separate image with its own heavier dependency set,
# run-and-release rather than always-on, because paying for an idle worker between
# scanning batches is exactly the utilization mistake the managed-provider decision avoids
# (§10.3, §30.1, §32.1). It exits when the manifest is exhausted; a run against no
# manifest exits zero having ingested nothing, which §10.1.1 makes ordinary rather than a
# failure.
ingest: python -m eulen.knowledge.ingest

# The staff console: an eighth entry, and not one of the roles above. A separate service behind
# the staff dashboard at `admin.eulen.ai`, which signs staff in with Google and forwards a fixed
# table of operations to `api`'s signed operator surface (`eulen/console`). It reads its own
# settings and none of the backend's (`config/console.py`), installs the runtime dependencies
# alone (`EULEN_INGEST_GROUP` unset), and has no public domain: the dashboard's server passes
# `/api/*` to it over the private network, which is why it believes the same proxies as `api`.
console: uvicorn eulen.console.main:create_app --factory --host 0.0.0.0 --port $PORT --forwarded-allow-ips 127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,169.254.0.0/16,fc00::/7,fe80::/10
