# The four process roles one codebase runs as (§30.1), declared from the first deploy so
# the process split is legible in the deployment manifest rather than discovered later.
#
# `api`, `scheduler` and the scheduled-queue worker are live. The rest are written out
# with the commands they will take and the phase that activates them, because a Procfile
# entry pointing at code that does not exist -- or at code that cannot start -- is not a
# placeholder for a process; it is a crash loop, and on Railway it is a crash loop in a
# service that bills for it.
#
# There is one worker entry per queue class, not one worker (§24.2). The classes are
# separated so they can be scaled against each other, and a process draining all four
# would put a batch of ingestion jobs ahead of a post-turn memory write. The queue is an
# argument rather than an environment variable, on the same reasoning the scheduler
# records for its role: it is a fact about which command ran.
#
# `--factory` is deliberate: `eulen.main` exposes `create_app` and no module-level `app`,
# so importing the module configures nothing (see `eulen/main.py`).

api: uvicorn eulen.main:create_app --factory --host 0.0.0.0 --port $PORT

scheduler: python -m eulen.scheduler

worker-scheduled: python -m eulen.worker scheduled

# worker-post-turn:    python -m eulen.worker post_turn
#            Memory lifecycle, streak and recap counters, analytics and ledger writes
#            (§24.1). Seconds, and must not block the response. No job registered yet;
#            Phase 4's ledger writes and Phase 6's memory lifecycle are the first.
#
# worker-long-running: python -m eulen.worker long_running
#            Deep Research, Council, agent tasks, attachment ingestion, exports (§24.1).
#            Minutes. First jobs arrive in Phase 9.
#
# worker-batch:        python -m eulen.worker batch
#            Book-library ingestion (§24.1). Hours, and run from the `ingest` image
#            rather than beside the API. Phase 9.
#
# ingest:    python -m eulen.knowledge.ingest
#            The batch book-library image -- a separate image with its own heavier
#            dependency set, run-and-release rather than always-on, because paying for an
#            idle worker between scanning batches is exactly the utilization mistake the
#            managed-provider decision avoids (§10.3, §30.1, §32.1).
#            Activated in Phase 9.
