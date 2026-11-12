"""A non-billable capacity simulation of the whole backend against its providers' documented
contracts.

```
uv run --frozen python -m tools.capacity_sim.run <scenario> --out <dir>
uv run --frozen python -m tools.capacity_sim.report --runs <dir> --out <dir>
uv run --frozen python -m tools.capacity_sim.capacity --out <dir>
```

**What it measures.** Eulen's own production processes — two `api` replicas, five
`worker-interactive`, `worker-post-turn`, `worker-long-running`, `worker-scheduled` and the
`scheduler`, exactly the launch topology `OPERATIONS.md` recommends — are started unmodified
against a real Postgres and a real Redis. Every byte they would send to DeepSeek or to the
model gateway goes to one loopback process (`provider.py`) that answers both documented wire
contracts: DeepSeek's chat, streaming and structured-output routes with its limit of **2,500
concurrent requests per account** answered with `429` above it, and the gateway's embedding and
rerank routes. Its latency is not invented: time-to-first-token, decode speed and output length
are drawn from the repository's own committed live measurements (`evidence.py` names each file
and pins its digest) — taken on the previous provider, so DeepSeek's own speeds are not what a
run reproduces. A load generator (`driver.py`) then plays students over real HTTP and Server-Sent
Events, with real signed tokens verified against a JWKS the provider process publishes, while a
sampler (`sampler.py`) records admission depth, broker backlog, Redis and Postgres pressure and
every process's CPU and memory once a second.

**Why it cannot bill.** The job that runs it is given no provider credential at all, every
outbound retrieval vendor is disabled by the same setting the test suite uses, and the workflow
drops every outbound packet that is not loopback before the processes start
(`.github/workflows/capacity-sim.yml`). A call that escaped the doubles would fail, be counted,
and invalidate the run — it could not reach an account.

**What it cannot measure, stated once.** DeepSeek's own capacity. The provider process enforces the
limit DeepSeek *documents*; whether DeepSeek actually serves Eulen's 400 concurrent streams at the
measured speeds is a fact about DeepSeek that no simulation can establish. What this establishes is
how Eulen's backend behaves *given* that contract: where its throughput stops rising, what queues,
what fails, what it costs Redis and Postgres, and how it recovers. External retrieval vendors are
disabled rather than doubled — their endpoints are constants in code, not configuration — so a
grounded turn's descent runs its database rungs only; the descent holds no inference lease
(`eulen/chat/turn.py`), so it does not change what competes for the provider's slots.

Nothing here is imported by application code or shipped in a process role (§30.1).
"""

from __future__ import annotations

__all__: list[str] = []
