# The four process roles one codebase runs as (§30.1), declared from the first deploy so
# the process split is legible in the deployment manifest rather than discovered later.
#
# All five entries are now live. The remaining commented note is about *which dependency
# group each image installs*, not about which code exists.
#
# `worker-post-turn` went live in Phase 4: it processes verified Stripe webhooks (§19.2),
# which is the post-turn class's "seconds, must not block the response" contract applied
# to a payment that has already been acknowledged (§24.1).
#
# `worker-long-running` and `worker-batch` went live in Phase 9, with §7.7's interactive
# attachment path and §10.3's book-library path respectively -- which is also why they are
# two entries and not one: §32.28 makes them separate pipelines sharing a chunk schema,
# and a process draining both queues would put a batch of textbooks ahead of an upload
# somebody is looking at.
#
# There is one worker entry per queue class, not one worker (§24.2). The classes are
# separated so they can be scaled against each other, and a process draining all of them
# would put a batch of ingestion jobs ahead of a post-turn memory write. The queue is an
# argument rather than an environment variable, on the same reasoning the scheduler
# records for its role: it is a fact about which command ran.
#
# **Dependency groups per image.** `uv sync` installs the runtime dependencies alone;
# the `ingest` group (§27's "Document processing" list -- `docling`, `pdfplumber`, `pypdf`
# and the adopted OCR engine's SDK) is what the `api` and `scheduler` processes never
# import, and §32.1 puts ingestion in its own image for exactly that reason. What remains
# heavy in it is `torch`, behind Docling's layout models; the OCR half is now an endpoint
# and a key, because §10.3.4's gate selected a hosted service and the four local engines it
# beat moved to `bakeoff`. The processes that parse documents install it, and so does the one
# that publishes what can be parsed:
#
#     uv sync --frozen --group ingest      # api, worker-long-running, worker-batch, ingest
#     uv sync --frozen                     # scheduler, worker-interactive, worker-post-turn
#
# **`api` is on the first line, and that is a correction rather than a preference.** §32.44
# makes availability an *import probe* in the process that answers it, and the process that
# answers `GET /v1/capabilities/attachments` -- and validates `POST /v1/attachments` against
# the same answer -- is `api`. An `api` image without the group therefore publishes only the
# text and citation routes: no PDF, no images, no Office, no spreadsheets, whatever the
# workers can actually do. That is not "not broken", it is a product with no attachments,
# and it is measured rather than argued in
# `test_the_api_image_must_install_the_group_it_publishes_from`.
#
# The alternative -- publishing from configuration and a declared role rather than from a
# probe -- is exactly the claim §32.44 refuses, so the group follows the endpoint. One
# lockfile still governs all of it (§32.2), and `scheduler`, `worker-interactive` and
# `worker-post-turn` genuinely never parse anything: a turn reads what ingestion already
# extracted.
#
# `--factory` is deliberate: `eulen.main` exposes `create_app` and no module-level `app`,
# so importing the module configures nothing (see `eulen/main.py`).

api: uvicorn eulen.main:create_app --factory --host 0.0.0.0 --port $PORT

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

# Book-library ingestion (§24.1). Hours, and run from the `ingest` image rather than
# beside the API.
worker-batch: python -m eulen.worker batch

# The batch book-library image -- a separate image with its own heavier dependency set,
# run-and-release rather than always-on, because paying for an idle worker between
# scanning batches is exactly the utilization mistake the managed-provider decision avoids
# (§10.3, §30.1, §32.1). It exits when the manifest is exhausted; a run against no
# manifest exits zero having ingested nothing, which §10.1.1 makes ordinary rather than a
# failure.
ingest: python -m eulen.knowledge.ingest
