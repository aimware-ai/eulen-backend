"""External sources, and the single choke point every externally fetched byte passes
through (§10.7–§10.10, §21.1, §21.4, §32.40–§32.43, §32.60, §32.61).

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
