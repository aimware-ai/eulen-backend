# Web-search evaluation inputs

This directory holds the **query sets and raw evidence** behind §33.1 item 7 (the
Brave-vs-Tavily provider decision) and the free-stack retrieval campaigns. It holds no
report: by the repository's convention, an item's computed report is written under
`eval/launch/`, and item 7's is **`eval/launch/websearch_provider.json`** — the artifact
that carries the decision (Brave before Tavily, both behind DeepSeek's Search API in
discovery's order, architecture §32.11) and every figure recomputed
from the raw evidence here.

## Files

| File | What it holds | Used by |
|---|---|---|
| `queries-v1.json` | Item 7's 100 bilingual queries (50 Arabic + 50 English, Jordanian-curriculum study questions) | `tools/websearch_provider.py` |
| `raw-v1.jsonl` | Item 7's raw per-call evidence — one line per `(provider, arm, language, query)`. Result URLs are stored as one-way SHA-256 hashes, not URLs, per Brave Search API ToS §2(b)(i); every statistic in the report recomputes from this file unchanged | `tools/websearch_provider.py` |
| `queries-v2.json` + `queries-v2.freeze.json` | The free-stack **held-out** split (§10.13, C4), pinned by a digest of its canonical content | `tools/free_stack_split.py`, `tools/free_stack_manifest.py` |
| `queries-v3.json` + `queries-v3.freeze.json` | The **sealed confirmation** set for CORE / Semantic Scholar (2026-10-01), pinned by digest | `tools/free_stack_split.py`, `tools/free_stack_manifest.py` |

The `*.freeze.json` files pin their set: `python -m tools.free_stack_manifest check` (also
a test) fails if `queries-v2.json` or `queries-v3.json` no longer matches its pin.

## Reproducing item 7

```
uv run --env-file .env python -m tools.websearch_provider
```

It reads `queries-v1.json` and `raw-v1.jsonl` and writes `eval/launch/websearch_provider.json`.
It needs **`EVAL_TAVILY_API_KEY` and `EVAL_BRAVE_API_KEY`** — the harness's own two variables,
not `WEB_SEARCH_API_KEY`, because a head-to-head needs both providers' keys at once — and is
bounded by `--call-budget` (default 440). See `OPERATIONS.md` §7 for the full row.
