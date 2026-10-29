"""§33.1 item 6 — an **exploratory, post-hoc** probe: Exa's domain filter over Jordanian hosts.

**Labelled exploratory because it is, and the label is load-bearing.** This measurement is
not in `eval/papers/PREREGISTRATION.md`. It was prompted by a single result seen while
reading Exa's docs interactively — an Arabic economics query restricted to `*.edu.jo`
returned Zarqa University's journal, the University of Jordan's `jjes`, and Al al-Bayt
University's thesis repository, none of which any arm of the pre-registered run can reach.
A number produced after seeing one encouraging case is not evidence on the same footing as a
pre-registered one, and it is reported as what it is: a reason to run a registered
experiment, not a result that decides anything.

**Why it is worth the probe anyway.** §10.7.1 closed with "no Arabic-*specialist* index is
reachable without a negotiated licence", and §33.2 item 3 still carries e-Marefa, Shamaa and
Arcif as unreachable. Jordanian university repositories are a different surface from all of
those: they are public web, they are in Arabic, and they are exactly the material a Jordanian
undergraduate's curriculum sits on. If a domain filter reaches them, that is a capability
Eulen's whole academic stack lacks rather than a better version of one it has.

**What this deliberately does not do.** It does not grade relevance, because grading it
against the same rubric would invite reading an exploratory number as a pre-registered one.
It counts reachability: how often a Jordanian-scoped query returns anything at all, and how
much of what it returns is actually in Arabic, by the repository's own detector.

```
uv run --env-file .env --env-file <keys> python -m tools.exa_jordan_probe
```
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from eulen.accounts.pricing.vendors import Vendor
from eulen.knowledge.external.language import letter_count, script_ratio
from tools import clients
from tools.paper_retrieval_comparison import EXA_SEARCH, LIMIT, Limiter, load_queries
from tools.paths import REPOSITORY_ROOT
from tools.spend import recorder as spend_recorder

REPORT: Final = REPOSITORY_ROOT / "eval/launch/exa_jordan_probe.json"

DOMAINS: Final = ("*.edu.jo", "*.gov.jo", "doaj.org")
"""Jordanian universities, Jordanian government, and the one open-access index §10.7 already
names. Universities and government because that is where a Jordanian curriculum's primary
material lives; DOAJ because including a source Eulen already has makes the filter's overlap
with the existing stack visible rather than assumed.
"""


async def run() -> int:
    settings = load_settings(Environment.LOCAL)
    key = settings.eval_exa_api_key or ""
    if not key:
        print("unrunnable: EVAL_EXA_API_KEY is not set")  # noqa: T201 — this is a CLI
        return 2

    queries = [q for q in load_queries(None) if q["language"] == "ar"]
    limiter = Limiter(2.0)
    rows: list[dict[str, Any]] = []
    spent = 0.0

    async with clients.web(timeout=90) as client:
        # §18.9 Group D: every request here is an Exa invoice line, filed under item 6's
        # activity. Exa reports `costDollars.total` per response, which is the invoice
        # itself — better than any rate this deployment could configure (§25.2).
        spend = spend_recorder(settings, client, Activity.PAPER_RETRIEVAL_COMPARISON)
        for index, query in enumerate(queries, start=1):
            await limiter.acquire()
            started = time.perf_counter()
            try:
                response = await client.post(
                    EXA_SEARCH,
                    json={
                        "query": query["text"],
                        "numResults": LIMIT,
                        "type": "auto",
                        "includeDomains": list(DOMAINS),
                        "contents": {"text": {"maxCharacters": 1200}},
                    },
                    headers={"x-api-key": key, "Content-Type": "application/json"},
                )
                response.raise_for_status()
                payload = response.json()
            except Exception as error:
                rows.append({"id": query["id"], "error": f"{type(error).__name__}"})
                continue
            elapsed = (time.perf_counter() - started) * 1000
            charged = Decimal(str((payload.get("costDollars") or {}).get("total") or 0.0))
            spent += float(charged)
            await spend.record_vendor(Vendor.EXA, reported_cost_usd=charged)
            results = payload.get("results") or []
            arabic = 0
            measured = 0
            hosts: list[str] = []
            for result in results:
                url = str(result.get("url") or "")
                hosts.append(url.split("/")[2] if "://" in url else "")
                text = f"{result.get('title') or ''} {result.get('text') or ''}"
                if letter_count(text) >= 40:
                    measured += 1
                    if script_ratio(text) >= settings.arabic_verification_ratio:
                        arabic += 1
            rows.append(
                {
                    "id": query["id"],
                    "discipline": query["discipline"],
                    "n": len(results),
                    "arabic": arabic,
                    "measured": measured,
                    "hosts": sorted({h for h in hosts if h}),
                    "latency_ms": round(elapsed, 1),
                }
            )
            print(  # noqa: T201 — this is a CLI
                f"[{index:>3}/{len(queries)}] {query['id']} n={len(results)} ar={arabic}",
                flush=True,
            )

    answered = [r for r in rows if not r.get("error")]
    with_results = [r for r in answered if r["n"]]
    total_measured = sum(r["measured"] for r in with_results)
    total_arabic = sum(r["arabic"] for r in with_results)
    host_counts: dict[str, int] = {}
    for row in with_results:
        for host in row["hosts"]:
            host_counts[host] = host_counts.get(host, 0) + 1
    report = {
        "item": "EULEN_BACKEND_ARCHITECTURE.md §33.1 item 6 — exploratory probe",
        "status": "EXPLORATORY — not pre-registered. See the module docstring.",
        "at": datetime.now(UTC).date().isoformat(),
        "domains": list(DOMAINS),
        "queries": len(queries),
        "queries_with_at_least_one_result": len(with_results),
        "mean_results_per_query": round(sum(r["n"] for r in with_results) / len(with_results), 2)
        if with_results
        else None,
        "arabic_share_of_measurable_results": round(total_arabic / total_measured, 4)
        if total_measured
        else None,
        "arabic_threshold": settings.arabic_verification_ratio,
        "results_too_short_to_measure": sum(r["n"] - r["measured"] for r in with_results),
        "hosts_seen": dict(sorted(host_counts.items(), key=lambda kv: -kv[1])[:30]),
        "cost_measured_usd": round(spent, 4),
        # The same spend as it reaches §18.9's register. Exa prices its own calls, so this
        # line needs no configured rate and is never "unpriced" (§25.2).
        "spend": spend.report(),
        "errors": [r for r in rows if r.get("error")],
        "per_query": rows,
    }
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {k: v for k, v in report.items() if k not in {"per_query", "hosts_seen"}}
    print(json.dumps(summary, ensure_ascii=False, indent=2))  # noqa: T201 — this is a CLI
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
