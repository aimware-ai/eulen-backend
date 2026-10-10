"""External sources, and the single choke point every externally fetched byte passes
through (§10.7–§10.10, §21.1, §21.4, §32.40–§32.43, §32.60, §32.61).

**Phase 8's three rungs, and the boundary they all sit behind.** Phase 7 registered
`academic`, `paper_passages` and `web_search` as unavailable so their absence was recorded
rather than invisible; this package replaces those registrations with real implementations.
The descent, the telemetry and the citation guarantee are unchanged — that was the point of
`UnavailableSource`.

**The security boundary is built before the sources that need it, and it is one function.**
§21.4 fixes the pipeline order and §32.60 makes it a single choke point:

```
fetch → anti-bot / block gate → is it a page? → sanitize → trafilatura → chunk
```

"Is it a page?" (`boundary.disposition`, added 2026-10-10) is the check that a status of
success and a body of markup or text is what arrived: an error page, a PDF's bytes or a JSON
document is not a page however much text it holds. Nothing may reach the model by another
route. That is why `boundary.py` is the only module
that returns model-consumable text, why `cache.py` stores *post-pipeline* text rather than
raw HTML, and why `fetch.py` returns bytes that are useless until the boundary has seen
them. A second path to the model that skipped the gate would be the whole of the exposure
§21.3 closes — Deep Research's entire mechanic is putting scraped stranger text next to the
system prompt.

| Module | Owns |
|---|---|
| `scrub` | §21.1's credential scrubbing for evaluation evidence (see below) |
| `guard` | §21.4's SSRF guard: resolve, validate, **pin every validated address** |
| `antibot` | §21.4's three-tier block detection, so an interstitial is never cited |
| `sanitize` | §21.4's hidden-content rules, read as declarations, and the character rules |
| `boundary` | The choke point: the fixed order, `disposition`, and `trafilatura` |
| `throttle` | §32.61's per-host limiting, adaptive backoff, and `429`/`Retry-After` |
| `pacing` | §32.73's vendor policy table, and the gate every content API call passes |
| `fetch` | §32.43's ladder: `curl-cffi` → Firecrawl → hosted browser, every request guarded |
| `firecrawl` | The Firecrawl SDK boundary — hosted only (§32.42), typed at the edge |
| `cache` | §10.10's shared scraped-content cache, content-scoped and never user-scoped |
| `language` | §10.7.1's mandatory local re-verification of both noisy upstream Arabic flags |
| `credibility` | §10.7's signals and §32.40's exclusion: retracted means excluded |
| `materialise` | Turning an external result into the `corpus_chunks` row a citation needs |
| `providers/` | One module per API: OpenAlex, DOAJ, Crossref, PubMed/PMC, arXiv, Springer |
| `academic` | Rung 3 — the academic stack, assembled and ranked |
| `candidate_ranking` | The verify/exclude/materialise/rank tail rungs 3 and 4 share (§33.1/6) |
| `papers` | Rung 4 — Firecrawl's research index, abstract-level with passage enrichment (§33.1/6) |
| `websearch` | Rung 5 — Brave primary, Tavily secondary (§32.11), behind one `WebSearch` protocol |
| `models` | §4.2's `source_records` and `web_cache`, and the deterministic document identity |
| `jobs` | §32.40's scheduled retraction sweep |

**What the table does not fit** (reconciled 2026-10-10):

- `scrub` is not on the product's request path, and need not be. The tool loop returns a fixed
  string for a failed tool and never renders an exception to the model, and the logging
  boundary redacts what it writes. Its caller is `tools/evidence.py`, which writes evaluation
  evidence; a future caller that renders an exception into a conversation must route it here.
- `guard` has two forms: `resolve_and_pin` at fetch time, and `admissible_url`, which resolves
  nothing, for a URL stored to be fetched later (a monitoring target).
- `sanitize` reads an inline `style` as declarations (property and value), not as text, and
  decides the Unicode rules by category with the Arabic orthography as the stated exception —
  carried across the extractor, which would otherwise delete it.
- `fetch` is a ladder of three rungs, of which the third is a second renderer and not an
  interaction layer, and is dormant until `BROWSER_CDP_URL` is set. Rung 3 validates every
  request the browser makes; rung 1 ignores proxy environment variables, because a proxy
  resolves the name itself and would make the pin decorative.
- `firecrawl` wraps three calls: `scrape` (rung 2), `search_papers` and `read_paper` (rung 4).

**Four rules travel with everything here and none is negotiable.**

1. **`robots.txt` is not consulted** (§32.61, founder). Identification, per-host throttling,
   `429`/`Retry-After` compliance and the prohibition on bypassing authentication all stand
   regardless — they protect Eulen rather than the origin, and none of them reinstates the
   gate.
2. **Authentication and paywall boundaries are never bypassed, and no challenge is ever
   solved** (§21.4). A login wall or an interstitial is a *terminal* block that is recorded
   and never enters context; the ladder escalates for pages that need rendering or
   interaction, never to get past a control somebody put there on purpose.
3. **A non-academic source is never presented as an academic one** (§22.4, §10.1.1). Every
   passage carries its rung's plain-language disclosure, so misrepresenting a web page
   requires contradicting the line directly above it.
4. **A retracted source is excluded from grounding entirely, not down-ranked** (§32.40).
   Down-ranking still permits a retracted paper to ground a claim, which is precisely the
   failure the signal exists to prevent.

**No source's unavailability is a failure** (§10.1.1). An unset provider key, an unset
Firecrawl key and a web-search toggle the student left off are all the same thing from the
descent's side: a rung that reports unavailable, recorded with why, and retrieval proceeds.
"""
