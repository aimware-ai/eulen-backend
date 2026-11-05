# The 262,144-token operating point, measured

**§33.1 item 3. Run 2026-09-30. Model `deepseek-ai/DeepSeek-V4-Flash-0731` on DeepInfra.**

This directory is the complete evidence for one experiment: **is the configured 256K input
operating point actually served by the route — accepted, not rejected, at tolerable latency,
with a reconciled token count?**

## The finding, in one sentence

**At 262,144 estimated input tokens (the provider counted 257,180), 200 of 200 streamed
requests succeeded with zero failures — 100 single-stream and 100 at eight concurrent —
with a median total latency of ~13 s and a median time-to-first-token of ~12 s, and Eulen's
tokenizer over-counted the provider's own count by a stable +1.94%, inside §8.7's ±10%.**

No previous run tested this. The one artifact that was read as settling it
(`eval/launch/load_test.json`, 2026-09-09) sent 23,086-token prompts — 8.8% of the ceiling —
ran at most 40 requests in flight despite labels up to 200, and was 98.3% prefix-cache hit.

## Result table

| arm | concurrency (true in-flight) | input target / measured | n | failures | p50 | p95 | max | TTFT p50 | TTFT p95 |
|---|---|---|---|---|---|---|---|---|---|
| control | 1 (1) | 24,000 / 23,997 | 40 | 0 | 2.96 s | 4.66 s | 5.24 s | 2.16 s | 2.70 s |
| **primary** | 1 (1) | 262,144 / 262,139 | 100 | **0** | **13.42 s** | 26.90 s | 88.07 s | **12.10 s** | 25.64 s |
| **load** | 8 (8) | 262,144 / 262,139 | 100 | **0** | **12.82 s** | 25.79 s | 29.23 s | **11.86 s** | 25.61 s |

Measured prompt tokens are `count_text` (Eulen's estimator); the provider's own count is
recorded per request in `observations.jsonl` and was 257,180 for the 256K arms — 1.94% below
the estimate.

- **Acceptance:** the route accepted every 262K request; no 400/413, no truncation signal.
- **Failure-rate bound:** 0/100 per arm gives a 95% upper bound of ≈3% (rule of three); 0/200
  across the 256K arms gives ≈1.5%. Enough to say the point is not grossly broken; *not*
  enough to certify a low single-digit rate.
- **Latency vs. the control:** 256K prefill costs ≈5.6× the 24K prefill at the median
  (12.1 s vs 2.16 s TTFT), and a maxed request stays two orders of magnitude inside the
  1,200 s request timeout / 3,200 s longest stream deadline.
- **Throughput (live-measured):** the 8-concurrent arm sustained 0.52 completed requests/s.

## The caveat that matters: caching was only partly defeated

The plan intended fully cold prefill via a unique per-request nonce. The nonce defeats
*prefix* caching, but DeepInfra also matched repeated content blocks, so the shared filler
body was partly served from cache:

| arm | cached share of prompt tokens |
|---|---|
| control (24K) | 0.00% |
| primary (256K, C=1) | 2.65% |
| load (256K, C=8) | **18.69%** |
| overall | 11.21% |

**Consequence:** the `primary` arm (2.65% cached) is effectively a cold-prefill measurement
and its ~13 s p50 is trustworthy as a near-worst case; the `load` arm (18.69% cached) is
*optimistic* — a fully cold eight-way load would be slower, and its tight p95 (25.8 s) partly
reflects cache hits rather than the provider's concurrency behaviour. A future run that wants
a fully cold load arm should vary the filler body itself per request, not just the prefix.

## What this resolves, and what it does not

**Resolved:** whether the 262,144-token input point is served, at what latency, with what
failure rate, and whether the tokenizer reconciles at the ceiling.

**Not resolved here (and not this run's question):**

- **The §20.2 concurrency semaphore.** It is not measured by a load test. `INFERENCE_MAX_CONCURRENCY = 200`
  is DeepInfra's documented default of **200 concurrent requests per model**, adopted directly as the
  account ceiling (§20.2) — so there is no knee below the account limit to locate.
- **Fleet-wide capacity / deployment-host behaviour.** This ran from a Windows dev host
  (`POLARIS`, Windows 10.0.19045), not the Railway deployment host; and one client cannot
  measure the provider's account ceiling.
- **The output reserve** (16k/32k/48k/64k) and cached-prefix production latency.

## Provenance

- `manifest.json` — run config, git revision (`25d21ce`, the base this branch forks from),
  host/platform/Python, model/provider/service tier, `base_url_host` only (never the key),
  tokenizer identity, generation parameters, the price version in force and its rates, and the
  SHA-256 of every evidence file (see `SHA256SUMS`).
- The instrument that produced this run is `tools/load_test.py` on branch
  `feat/b2-256k-operating-point` (the diff from `25d21ce`). The `verify_evidence` function was
  added after the run and does not affect any recorded figure.
- **No credential can appear here:** only request/response *bodies* are written, never a
  transport header, and every observation string passes through the §21.1 `Redactor` before it
  is persisted. Verified: no `sk-`, `Bearer`, `Authorization` or `api_key` substring in any file.

### Files

| file | contents |
|---|---|
| `requests.jsonl.gz` | every request body sent (240 requests), gzipped, each line carrying its own `_payload_sha256` |
| `responses.jsonl` | every response body: reconstructed content, `finish_reason`, and the provider's `usage` block |
| `observations.jsonl` | per-request timing, token reconciliation, in-flight context and failure class |
| `report.json` | the derived aggregates (the table above) |
| `manifest.json` | provenance and file hashes |
| `SHA256SUMS` | hashes of the above |

The prompt corpus compresses to 1.1 MB from ~250 MB of raw text.

## Reproduce and verify

```bash
# verify integrity and re-derive every derivable figure from the raw observations
uv run python -m tools.load_test --verify-evidence eval/launch/load_test_256k
```

`--verify-evidence` checks every SHA-256, rebuilds each level's counts, failure classes,
latency and TTFT percentiles from `observations.jsonl`, and recomputes the spend from the
provider's own token counts and the catalogued rates. It reports `"verified": true` and the
derived cost `2.84728284`, matching `report.json` exactly.

`wall_seconds` and `throughput_per_second` are the only fields that are not re-derivable: they
are measured by the live run and are not recoverable from a per-request record.

### Re-running (spends money)

```bash
uv run --env-file .env python -m tools.load_test \
  --arm control:1:24000:40 \
  --arm primary:1:262144:100 \
  --arm load:8:262144:100 \
  --stream --unique --max-tokens 64 \
  --max-spend-usd 3.80 \
  --evidence-dir eval/launch/load_test_256k
```

The projected cost was **$3.206**; the actual provider cost was **$2.847** (240 calls:
45,768,880 uncached + 6,609,920 cached input tokens, 11,118 output). Combined with a
superseded pilot run ($1.192), total spend for this investigation was **$4.039**, inside the
$5 ceiling.

## Note on the superseded pilot

`eval/launch/load_test_256k_pilot/` (local, not committed) is a first run aborted after
120 requests. Its prompt builder repeated one paragraph without a separator, letting the
tokenizer merge across joins and undershooting the target by 5.6% — it measured ~243K while
labelled the ceiling. The sizing fix (iterative rescaling, `tools/load_test.py`) is what this
committed run uses; the pilot is retained for the record but is not a result.
