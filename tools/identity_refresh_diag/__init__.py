"""Why is GoTrue's refresh grant slow? An instrument, not an argument.

The bake-off measured self-hosted Supabase Auth at 14.3 refresh grants a second at concurrency 16,
with a tight client-side latency distribution (p50 1100.6 ms, p95 1288.4 ms, max 1305.2 ms against
Keycloak's 257/s at p95 94.1 ms and Logto's 104/s). A tight distribution is evidence in itself: lock
contention and retry loops produce a long tail, so a narrow band around 1.1 s means a cost that is
paid on *every* operation rather than one that is paid occasionally.

This tool measures that cost and attributes it, so the cause is read off numbers rather than
inferred from a symptom. For one phase of refresh load it records, from five independent sources:

* **The client's view** — the per-operation latency the harness itself sees.
* **GoTrue's own view** — `duration` on its `request completed` log line, which is the time inside
  the HTTP handler. The gap between this and the client's number is queueing outside the handler.
* **Each container's CPU** — cgroup counters read from inside, so a handler cost can be separated
  from a wait. CPU seconds per operation is the discriminator: a CPU-bound GoTrue and a CPU-bound
  Postgres imply different numbers, and neither implies a wait.
* **Postgres's own statement timing** — `log_min_duration_statement = 0` makes the server log every
  statement with its duration, so the database's share is measured rather than blamed.
* **Durability and IO** — `pg_stat_io` counts fsyncs and their time, and `pg_stat_database` counts
  commits. A durable commit per refresh is a real cost and would show up here, not in the query log.

The phases differ one variable at a time: the concurrency sweep separates a fixed per-operation cost
from a saturated serial resource; the hook variants split the Custom Access Token hook's SQL from
the dispatch and claim validation around it; `synchronous_commit = off` tests the durability
hypothesis directly; and the repeat pins drift between the first and last measurement.

Everything runs against containers created exactly as the bake-off's own driver creates them — same
images, same 2 CPU / 2 GiB identity limit, same 1 CPU / 1 GiB Postgres — so a number measured here
is comparable with the scoreboard the bake-off published.
"""
