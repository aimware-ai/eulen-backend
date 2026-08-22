# The four process roles one codebase runs as (§30.1), declared from the first deploy so
# the process split is legible in the deployment manifest rather than discovered later.
#
# `api` and `scheduler` are live. The other two are written out with the commands they
# will take and the phase that activates them, because a Procfile entry pointing at code
# that does not exist -- or at code that cannot start -- is not a placeholder for a
# process; it is a crash loop, and on Railway it is a crash loop in a service that bills
# for it.
#
# `--factory` is deliberate: `eulen.main` exposes `create_app` and no module-level `app`,
# so importing the module configures nothing (see `eulen/main.py`).

api: uvicorn eulen.main:create_app --factory --host 0.0.0.0 --port $PORT

scheduler: python -m eulen.scheduler

# worker:    arq eulen.worker.WorkerSettings
#            ARQ, asyncio-native and Redis-backed, queues separated by class so a batch
#            of ingestion jobs cannot starve post-turn memory writes (§24.2). The
#            configuration exists (`eulen/worker.py`); the job registry is empty, and ARQ
#            refuses to construct a worker with no functions registered. So this stays
#            commented for the same reason it always did -- an entry pointing at
#            something that cannot start is a crash loop, not a placeholder -- and the
#            phase that adds the first job uncomments it in the same change.
#
# ingest:    python -m eulen.knowledge.ingest
#            The batch book-library image -- a separate image with its own heavier
#            dependency set, run-and-release rather than always-on, because paying for an
#            idle worker between scanning batches is exactly the utilization mistake the
#            managed-provider decision avoids (§10.3, §30.1, §32.1).
#            Activated in Phase 9.
