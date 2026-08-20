# Group 2 — Scrapling & Agent-Reach: web retrieval, anti-detection, and agentic reach

Deep technical due-diligence for Eulen's **Deep Research**, **Web Search**,
**agent-task monitoring**, and **retrieval/document-processing** subsystems.

**Method.** Every claim marked `[VERIFIED]` was established by reading the actual
file named — source pulled from `raw.githubusercontent.com` and read line-by-line,
or metadata pulled from `api.github.com` / `pypi.org/pypi/<pkg>/json`. Claims
marked `[INFERRED]` are reasoned from verified evidence but not directly stated by
the source. Claims marked `[SPECULATIVE]` are judgment calls.

**Research date:** 2026-08-20. Version numbers are as of that date.

---

## 0. Executive summary of this group

| Repo | What it actually is | Verdict for Eulen |
|---|---|---|
| **D4Vinci/Scrapling** v0.4.14 | A genuinely serious, four-layer Python scraping framework: lxml parser + curl_cffi/patchright fetchers + a Scrapy-class async spider engine + an MCP server. Claims verified. | **Adopt selectively.** Two subsystems are directly liftable (`Convertor._sanitize_for_ai`, `AutoThrottle`). The adaptive-relocation headline feature is real but *not* what Eulen needs. |
| **Panniantong/Agent-Reach** v1.5.0 | **Not an agentic framework.** It is an installer/health-doctor + a Claude Code *Skill* (markdown) that teaches a host agent which upstream CLIs to run. Its MCP server exposes exactly one tool: `get_status`. | **Do not integrate.** Retain three of its *patterns* as reference — they are better than the code. |

The single highest-value finding in this group is not in either repo: it is that
**Firecrawl — already native infrastructure in Eulen's design — ships a
`read_paper(id, question, k)` API that returns answering *passages*, which is
precisely the primitive Eulen's §6.2 citation-grounding contract requires and
which Elicit's raw API does not provide.** See §3.4.

---

# 1. Repo 1: Scrapling

## 1.1 Verified metadata

`[VERIFIED]` via `GET api.github.com/repos/D4Vinci/Scrapling` and
`raw.githubusercontent.com/D4Vinci/Scrapling/main/pyproject.toml`:

| Field | Value |
|---|---|
| Canonical name | `D4Vinci/Scrapling` |
| Version | **0.4.14** (static, not dynamic — the pyproject comment says this is deliberate, for Docker layer caching) |
| License | **BSD-3-Clause** (permissive; no copyleft exposure) |
| Stars / forks | 75,295 / 7,525 |
| Open issues | 3 |
| Created / last push | 2024-10-13 / 2026-08-19 (actively maintained) |
| Author | Karim Shoair |
| Python | `requires-python = ">=3.10"`, classifiers through 3.13 |
| Dev status classifier | `"Development Status :: 4 - Beta"` — **not** marked Production/Stable; the `5 - Production/Stable` line exists in `pyproject.toml` but is commented out |
| Entry points | `scrapling = "scrapling.cli:main"`, `scrapling-mcp = "scrapling.cli:mcp"` |

The "Beta" classifier against 75k stars is a real signal worth weighing: the
author has not yet self-certified the API as stable. `[VERIFIED]` — the commented-out
line is literally present in `pyproject.toml`.

**Dependency stack** `[VERIFIED]` from `pyproject.toml`:

- Core (always): `lxml>=6.1.1`, `cssselect>=1.5.0`, `orjson>=3.11.8`, `tld>=0.13.2`, `w3lib>=2.4.1`, `typing_extensions`
- `[fetchers]`: `curl_cffi>=0.16.0`, `playwright>=1.61.0`, **`patchright>=1.61.2`**, `browserforge>=1.2.4`, `apify-fingerprint-datapoints>=0.15.0`, `msgspec>=0.21.1`, `anyio>=4.14.0`, `protego>=0.6.2`, `click>=8.3.0`
- `[ai]`: `mcp>=2.0.0`, `markdownify>=1.2.0` (+ fetchers)
- `[shell]`: `IPython>=8.37`, `markdownify>=1.2.0` (+ fetchers)

Note the base install is parser-only — importing `scrapling.fetchers` without
`pip install "scrapling[fetchers]"` raises `ModuleNotFoundError`. `[VERIFIED]` —
stated explicitly in `README.md` line ~516.

## 1.2 Actual architecture (four layers)

`[VERIFIED]` via `GET api.github.com/repos/D4Vinci/Scrapling/git/trees/main?recursive=1`:

```
scrapling/
  parser.py                       # Selector / Selectors — the lxml-backed DOM layer (1381 lines)
  cli.py
  core/
    storage.py                    # StorageSystemMixin, SQLiteStorageSystem (155 lines)
    mixins.py                     # SelectorsGeneration — CSS/XPath path synthesis
    custom_types.py               # TextHandler, TextHandlers
    shell.py                      # CurlParser, CustomShell, **Convertor** (680 lines)
    ai.py                         # MCP server (1042 lines)
    translator.py                 # CSS→XPath translation
    utils/_utils.py               # _StorageTools.element_to_dict, clean_spaces
  engines/
    static.py                     # curl_cffi HTTP engine (786 lines)
    _browsers/
      _base.py  _controllers.py  _page.py  _stealth.py  _validators.py  _types.py
    toolbelt/
      convertor.py                # ResponseFactory (325 lines)
      fingerprints.py             # browserforge header generation
      proxy_rotation.py           # ProxyRotator, is_proxy_error (104 lines)
      navigation.py  ad_domains.py  custom.py
  fetchers/
    requests.py  chrome.py  stealth_chrome.py
  spiders/
    engine.py (473)  scheduler.py (91)  throttle.py (101)  cache.py (93)
    checkpoint.py  robotstxt.py  links.py  request.py  result.py  session.py  spider.py
    templates/  crawler.py  feed.py  shopify.py  sitemap.py
  integrations/scrapy.py
```

The layering is clean and the separation is real: the parser has **zero**
dependency on any fetcher, which is why the base install works standalone.

## 1.3 The adaptive-relocation feature — verified in full

This is Scrapling's headline claim ("Smart Element Tracking"). It is real and the
algorithm is unusually transparent. `[VERIFIED]` from
`scrapling/parser.py` and `scrapling/core/storage.py`.

**What gets stored.** `_StorageTools.element_to_dict()` in
`scrapling/core/utils/_utils.py`:

```python
result = {
    "tag": str(element.tag),
    "attributes": cls.__clean_attributes(element),
    "text": element.text.strip() if element.text else None,
    "path": cls._get_element_path(element),      # tuple of ancestor tags, root→self
}
# plus, when a parent exists:
#   parent_name, parent_attribs, parent_text, siblings (tuple of sibling tags)
# plus, when children exist: children (tuple of child tags)
```

`_get_element_path` is a recursive tuple of tag names from root to element — a
**structural** path, not an index path, which is what makes it survive
re-ordering.

**Where it is stored.** `SQLiteStorageSystem` (`scrapling/core/storage.py`):

```sql
CREATE TABLE IF NOT EXISTS storage (
    id INTEGER PRIMARY KEY,
    url TEXT,
    identifier TEXT,
    element_data TEXT,
    UNIQUE (url, identifier)
)
```

Concurrency handling is deliberate and correct `[VERIFIED]`: `RLock()` (chosen
over `Lock` for reentrancy, per the inline comment), `db_connect(..., check_same_thread=False)`,
and `PRAGMA journal_mode=WAL`. Rows are scoped per-site by `_get_base_url()`,
which uses `tld.get_tld(self.url, as_object=True, fail_silently=True, fix_protocol=True)`
and returns `extracted.fld or extracted.domain`. Identifier hashing is
`f"{sha256(identifier.lower().strip().encode()).hexdigest()}_{len(bytes)}"` —
the length suffix is an explicit collision-reduction measure.

**How relocation works.** `Selector.relocate(element, percentage=40, selector_type=False)`
does a **full linear scan of every element in the tree** and scores each one:

```python
for node in cast(List, _find_all_elements(self._root)):
    score = self.__calculate_similarity_score(cast(Dict, element), node)
    score_table.setdefault(score, []).append(node)
```

The comment is explicit that it does not early-exit even on a 100% match, because
duplicates may exist. `[VERIFIED]` — this is an **O(n) scan with a
`SequenceMatcher` call per node**, so relocation cost scales with page size.

**The scoring function**, `__calculate_similarity_score` (parser.py:805) — a
normalized-average of independently-counted checks:

| Signal | Contribution |
|---|---|
| Tag name | `+1` if exact match, else `0` |
| Element text | `SequenceMatcher(None, orig, cand).ratio()` (only if original had text) |
| All attributes | `__calculate_dict_diff()` — `0.5 × ratio(keys) + 0.5 × ratio(values)` |
| `class`, `id`, `href`, `src` | one `SequenceMatcher.ratio()` **each**, only when the original had that attribute |
| Structural path | `SequenceMatcher(None, orig["path"], cand["path"]).ratio()` |
| Parent tag / parent attribs / parent text | three separate ratios, only if the original had a parent |
| Siblings | `SequenceMatcher` over the sibling-tag tuple |

Final: `round((score / checks) * 100, 2)`. Acceptance threshold defaults to
`percentage=40`. Below threshold it logs a warning naming the top score and
returns `[]` — an honest failure, not a silent wrong answer.

`find_similar(similarity_threshold=0.2, ignore_attributes=("href","src"), match_text=False)`
is the sibling feature: find structurally-equivalent elements on the *same* page
(the "scrape all the result cards" case).

### Assessment for Eulen

**This feature solves a problem Eulen does not have.** Adaptive relocation is
built for *maintaining hardcoded per-site extraction rules* against site
redesigns. Eulen's Deep Research/Firecrawl-equivalent path is **schema-free**:
it fetches an arbitrary URL the model chose and wants readable prose out. There
is no saved selector to relocate.

`[INFERRED]` The one place it *would* pay is **agent-task recurring monitoring**
(`EULEN_UX_BLUEPRINT.md` §7.4, item 1): a standing task like "watch this course
page / this journal's new-issues listing weekly" pins a *specific region* of a
specific page. If that page is restyled between runs, a naive CSS selector
silently returns empty and the task reports "nothing new" forever — which is
exactly the failure mode §7.4's UX contract forbids ("always gets a real result
or an honest 'nothing worth surfacing yet'"). Scrapling's relocation converts
that silent failure into either a recovered element or a logged, thresholded
warning. That is a genuine fit.

- **Recommendation:** *adapt as an idea, test experimentally* for recurring
  monitoring only. Do **not** wire it into Deep Research.
- **Effort:** Low if used via Scrapling directly (`Selector(..., adaptive=True)` +
  `save()`/`css(..., adaptive=True)`); Medium if reimplemented against Supabase
  Postgres instead of its SQLite file (which you would want, since Railway
  containers are ephemeral).
- **Impact:** Medium, and narrow. **Cost-efficiency:** Good — no LLM tokens are
  spent on relocation at all, which is the point.

## 1.4 `Convertor._sanitize_for_ai` — the standout finding

`[VERIFIED]` in `scrapling/core/shell.py` lines 572–653. This is
**prompt-injection hardening applied at the HTML→text extraction boundary**, and
it is the single most transferable piece of code in this group.

```python
_HIDDEN_XPATH = XPath(
    './/*[contains(@style,"display:none") or contains(@style,"display: none")'
    ' or contains(@style,"visibility:hidden") or contains(@style,"visibility: hidden")'
    ' or contains(@style,"opacity:0") or contains(@style,"opacity: 0")'
    ' or contains(@style,"font-size:0") or contains(@style,"font-size: 0")'
    ' or contains(@style,"height:0") or contains(@style,"height: 0")'
    ' or contains(@style,"width:0") or contains(@style,"width: 0")]'
    " | .//*[@aria-hidden='true']"
    " | .//template"
)
_ZWC_PATTERN = re_compile(r"[\u200b\u200c\u200d\ufeff\u2060\u180e]")  # zero-width chars
_CONTROL_CHARS_PATTERN = re_compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
```

```python
@classmethod
def _sanitize_for_ai(cls, page: Selector) -> Selector:
    """Strip hidden content that could be used for prompt injection.

    Removes CSS-hidden elements, aria-hidden elements, <template> tags,
    HTML comments, zero-width Unicode characters, and XML-incompatible
    control characters.
    """
    clean_root = deepcopy(page._root)
    for element in cast(list, _HIDDEN_XPATH(clean_root)):
        element.drop_tree()
    for element in clean_root.iter():
        if element.text:
            element.text = _CONTROL_CHARS_PATTERN.sub("", _ZWC_PATTERN.sub("", element.text))
        if element.tail:
            element.tail = _CONTROL_CHARS_PATTERN.sub("", _ZWC_PATTERN.sub("", element.tail))
    return Selector(root=clean_root, url=page.url, keep_comments=False)
```

The pipeline order in `_extract_content(page, extraction_type="markdown", css_selector=None, main_content_only=False)` is:

1. `page.css("body").first` (drop `<head>`)
2. `_strip_noise_tags` — drops `{"script", "style", "noscript", "svg"}` via `element.drop_tree()`
3. `_sanitize_for_ai` — the above
4. optional user `css_selector`
5. `markdownify(page.html_content)` / raw HTML / `get_all_text(strip=True, ignore_tags=("script","style","noscript","svg","iframe"))`

`[VERIFIED]` — the MCP layer (`scrapling/core/ai.py:100–113`) then applies
`_CONTROL_CHARS_PATTERN.sub("", chunk)` a *second* time on the way out, defence
in depth, and every fetch tool defaults `main_content_only: bool = True`.

### Why this matters to Eulen, concretely

`[VERIFIED]` I grepped every root-level markdown document in `eulen-backend/`
for `prompt injection|injection|sanitiz|SSRF|robots.txt`. Every hit
(`EULEN_BLUEPRINT_AUDIT.md:26`, `:190`, `EULEN_MEMORY_ARCHITECTURE.md:149`,
`EULEN_UX_BLUEPRINT.md:671`, `:676`) treats prompt injection as a
**user-authored-content** problem — user-created Skills, memory contamination.
**Not one document addresses injection arriving inside third-party content that
Eulen itself fetched and put into the context window.** There is likewise no
mention of SSRF and no stated robots.txt posture anywhere.

That is a real, verified gap, and it is the gap Deep Research opens widest:
Eulen's whole value proposition is putting *scraped stranger text* directly
adjacent to the system prompt. `AIMWARE_CONCEPT.md` §4.15 places prompt-injection
defense in explicit MVP security scope; the retrieval-side half of that
requirement is currently unspecified.

- **Recommendation:** **integrate directly as code.** BSD-3-Clause permits
  vendoring the ~40 lines with attribution; Eulen's stack is Python + lxml-compatible.
  Apply it at the single choke point where *any* externally-fetched content
  (Firecrawl output, Deep Research pages, Elicit HTML, attachment-derived HTML)
  is converted to model-consumable text.
- **Effort:** Very low (hours). **Impact:** High — closes a named-scope security
  gap. **Cost-efficiency:** Excellent — pure regex/XPath, zero tokens, and it
  *reduces* token count by dropping hidden nodes.
- **Caveat `[INFERRED]`:** `_HIDDEN_XPATH` matches only *inline* `style`
  attributes. Content hidden via an external stylesheet class, or by `clip-path`,
  `text-indent: -9999px`, or `position: absolute; left: -9999px`, passes through.
  Treat it as a strong first layer, not a complete one — and note that a
  determined injector against Eulen specifically would target exactly those gaps.

## 1.5 `AutoThrottle` — a liftable politeness controller

`[VERIFIED]` `scrapling/spiders/throttle.py`, 101 lines, self-contained, imports
only stdlib + Scrapling's logger.

```python
BLOCK_BACKOFF_FACTOR = 2.0

class AutoThrottle:
    def __init__(self, start_delay=5.0, max_delay=60.0, target_concurrency=1.0, block_backoff=True)

    def record(self, domain, latency, ok, floor=0.0, retry_after=None) -> float:
        current_delay = self.delay_for(domain, floor)
        target_delay  = latency / self.target_concurrency
        new_delay     = max((current_delay + target_delay) / 2, target_delay)
        if not ok:
            penalty = retry_after if retry_after is not None else current_delay * BLOCK_BACKOFF_FACTOR
            new_delay = max(new_delay, penalty, current_delay)  # "A block can never speed the spider up"
        new_delay = min(max(new_delay, floor), self.max_delay)
```

`parse_retry_after(headers)` correctly handles **both** RFC forms — integer
seconds *and* an HTTP-date, via `parsedate_to_datetime`, clamped at `0.0`, with
an unreadable value logged and returning `None` rather than raising. That
second branch is the one most hand-rolled implementations get wrong.

The engine (`spiders/engine.py`) composes this with `anyio.CapacityLimiter`:
one global limiter at `spider.concurrent_requests`, plus per-domain limiters at
`concurrent_requests_per_domain`, and a `_get_domain_delay` that takes
`max(spider.download_delay, robots Crawl-delay, robots period/req_count)` — i.e.
robots.txt directives raise the floor but can never lower it.

- **Relevance:** Eulen's concept requires that saturation be absorbed by
  **queueing, never hard-failing** (`AIMWARE_CONCEPT.md` §4.14 / CLAUDE.md §4.7).
  That rule is stated for *inbound* user requests, but Deep Research and
  recurring agent tasks make Eulen an *outbound* high-volume client too, and the
  same discipline applies in reverse: a Deep Research run that hammers a
  university library server and gets 429'd wastes both the quota it charged the
  student and the tier gate that authorized it.
- **Recommendation:** **integrate directly as code** (BSD-3-Clause, ~100 lines,
  no Scrapling coupling beyond a one-line logger swap), or adopt Crawlee's
  equivalent if you take Crawlee wholesale (§3.2).
- **Effort:** Very low. **Impact:** Medium-High for Deep Research reliability.
  **Cost-efficiency:** Excellent.

## 1.6 Scheduler, checkpointing, and response cache

`[VERIFIED]` `scrapling/spiders/scheduler.py`, `cache.py`.

`Scheduler` is an `asyncio.PriorityQueue[tuple[int, int, Request]]` with
`(-request.priority, monotonic_counter, request)` ordering (negation so higher
priority dequeues first; the counter breaks ties FIFO and keeps `Request`
non-comparable). Dedup is a `set[bytes]` of request fingerprints, configurable
over `include_kwargs` / `include_headers` / `keep_fragments`, bypassable per
request with `dont_filter`.

The genuinely notable part is `snapshot()` / `restore(CheckpointData)`: a
`_pending` mirror dict lets it serialize queue state **without draining the
queue**, and `_inflight` tracks dequeued-but-incomplete requests so a checkpoint
taken mid-crawl doesn't lose them. `complete(request)` is the explicit
acknowledgement. `[INFERRED]` This is precisely the resumability contract a
long-running Deep Research job needs on Railway, where a container can be
recycled mid-run.

`ResponseCacheManager` (`cache.py`) caches to disk keyed by
`f"{fingerprint.hex()}.json"`, base64s the body, writes to `.tmp` then
`await temp_path.replace(...)` for atomicity, and — per an in-code comment
documenting a fixed bug — preserves the cookie *shape* difference between browser
responses (tuple of dicts) and static responses (flat dict) rather than collapsing
non-dict cookies to `{}`. The docstring scopes it to "replay during spider
development", not production.

- **Relevance to Eulen:** `AIMWARE_CONCEPT.md` §4.7 requires Firecrawl-scraped
  content be **cached and shared across users**, not fetched per-user-per-query.
  Scrapling's cache is *not* that — it is local, per-developer, disk-backed, and
  has no TTL, no invalidation, and no multi-tenant key. But the fingerprint→body
  contract and the atomic-write discipline are the right primitives.
- **Recommendation:** **retain as reference.** Eulen's shared cache belongs in
  Supabase Postgres + object storage with an explicit TTL and a
  content-hash-plus-normalized-URL key, not in this class.
- **Effort (Eulen's own):** Medium. **Impact:** High (it is a stated requirement).
  **Cost-efficiency:** Excellent — a shared scrape cache is one of the largest
  single levers on Deep Research unit cost.

## 1.7 Anti-detection: what is actually there

`[VERIFIED]` `scrapling/engines/_browsers/_stealth.py` (576 lines),
`scrapling/engines/toolbelt/fingerprints.py`, `scrapling/engines/static.py`.

**Three tiers, verified:**

1. **`Fetcher` / `FetcherSession`** → `curl_cffi` TLS/JA3 impersonation.
   `static.py` defaults: `impersonate="chrome"`, `retries=3`, `http3=False`.
   `_select_random_browser()` supports passing a *list* of impersonation targets
   and picks one with `random.choice` per request. There is an explicit inline
   warning that `http3=True` + `impersonate` can produce curl errors. When
   `impersonate` is set, curl generates the headers itself and Scrapling's
   `_headers_job` stands down.
2. **`DynamicFetcher`** → standard Playwright.
3. **`StealthyFetcher` / `AsyncStealthySession`** → **`patchright`**
   (`from patchright.sync_api import sync_playwright`), a CDP-leak-patched
   Playwright fork, plus `block_webrtc` ("Forces WebRTC to respect proxy settings
   to prevent local IP address leak") and a real Cloudflare Turnstile/Interstitial
   solver.

The Cloudflare solver, `_cloudflare_solver(page)`, detects via
`__CF_PATTERN__ = re_compile(r"^https?://challenges\.cloudflare\.com/cdn-cgi/challenge-platform/.*")`
plus a `_detect_cloudflare(html)` classifier that reports a challenge *version*
(`log.info(f'The turnstile version discovered is "{challenge_type}"')`), then
clicks through `box_selector = "#cf_turnstile div, #cf-turnstile div, .turnstile>div>div"`.
It is marked `# pragma: no cover` — **not covered by the test suite** `[VERIFIED]`,
which is expected (it needs a live challenge) but means the 92% coverage headline
does not cover the most brittle code in the library.

Fingerprints come from `browserforge` (`HeaderGenerator`, `Browser`) plus
`apify-fingerprint-datapoints`, with `MINIMUM_VERSION = 149` for Chrome (147
Firefox, 145 Edge) and `driven_browser_version(package="playwright")` reading the
Chromium major version out of the automation package's bundled `browsers.json`
so the spoofed UA matches the browser actually driving. That last detail is a
real correctness touch most stealth libraries miss.

### Assessment for Eulen — and the tension the briefing flagged

Eulen's academic-source posture is **free/open-access only at MVP** (PubMed/PMC OA,
arXiv, Springer free tier, CrossRef, DOAJ). Those endpoints have **public APIs and
no anti-bot walls**. Cloudflare-solving buys nothing there.

Where it *could* matter is the verified **Arabic-language academic source gap** —
no Arabic academic source with genuine public API access was found. `[OPEN — I am
not resolving this.]` Scrapling is *relevant* to that open question because it is
the class of tool one would reach for to read Arabic university repositories,
Shamaa, or the Arab Journals Platform without an API. But I flag two things
before anyone treats it as the answer:

1. **The legal/ToS posture is a separate question from the technical one,** and it
   is a live one for Eulen already (textbook copyright, `[OPEN]` item 1). Adding
   "we defeat anti-bot controls on Arabic academic hosts" to an unreviewed legal
   posture compounds an existing unreviewed exposure. That is a founder decision,
   not an engineering one.
2. **The irony the briefing names is architecturally real.** Eulen's §4.15
   requires anti-scraping/anti-cloning defense *for itself*. A codebase that
   contains a Turnstile solver is a codebase whose own defensive posture is
   informed by knowing exactly how these bypasses work — which cuts *for*
   reading the code and *against* casually shipping it in the product path.

- **Recommendation:** **retain as reference** for the stealth tier. Do not put a
  Cloudflare solver on Eulen's MVP critical path. **Test experimentally**, in an
  isolated spike, *only* if the founders decide to pursue non-API Arabic sources
  and only after a legal read.
- **Effort:** Low to run. **Impact:** Contingent on an unresolved `[OPEN]` item.
  **Cost-efficiency:** Poor at MVP — browser-based stealth fetches are the most
  expensive retrieval mode per document by a wide margin.

## 1.8 The MCP server (`scrapling/core/ai.py`)

`[VERIFIED]`, 1042 lines, `mcp>=2.0.0`. Nine tools:
`open_session`, `close_session`, `list_sessions`, `get`, `bulk_get`, `fetch`,
`bulk_fetch`, `stealthy_fetch`, `bulk_stealthy_fetch`, plus `screenshot`.

Design details worth stealing:

- `_MAX_POOL_PAGES = 50` with `_page_pool_size(urls) = min(max(len(urls),1), 50)` —
  the batch pool is sized to the actual batch, bounded by the validator's ceiling.
- `ToolAnnotations(read_only_hint=True, open_world_hint=True)` on every fetch tool;
  `read_only_hint=False, destructive_hint=False` on session tools. Honest
  capability declaration to the calling model.
- Auth via `MCP_AUTH_TOKEN_ENV = "SCRAPLING_MCP_AUTH_TOKEN"` compared with
  `hmac.compare_digest` — constant-time, correct.
- A `# nosec B105` annotation on the env-var *name* constant, with the comment
  "the name of the variable, not a token" — good secret hygiene discipline,
  directly aligned with Eulen's "don't log or persist secrets" rule.
- `ResponseModel` returns `content: list[str]`, not a single blob — chunk-aware
  from the API shape up.

- **Recommendation:** **retain as reference** for tool-surface design. Eulen's
  backend is FastAPI; it does not need Scrapling's MCP server, but
  `_translate_response` → `Convertor._extract_content` → double control-char
  strip is the exact shape Eulen's own "fetch a URL for the model" internal tool
  should have.

## 1.9 Performance benchmarks — verified, with a caveat

`[VERIFIED]` from `README.md` lines 477–505 (text extraction, 5000 nested
elements, "averages of 100+ runs", methodology in `benchmarks.py`):

| # | Library | Time (ms) | vs Scrapling |
|---|---|---|---|
| 1 | Scrapling | 1.99 | 1.0x |
| 2 | Parsel/Scrapy | 2.06 | 1.035 |
| 3 | Raw Lxml | 2.56 | 1.286 |
| 4 | PyQuery | 23.98 | ~12x |
| 5 | **Selectolax** | **197.02** | **~99x** |
| 6 | MechanicalSoup | 1545.15 | ~776.5x |
| 7 | BS4 with Lxml | 1562.1 | ~785.0x |
| 8 | BS4 with html5lib | 3412.73 | ~1714.9x |

Element similarity: Scrapling 2.3 ms vs AutoScraper 12.58 ms (5.47x).

`[SPECULATIVE]` **The Selectolax row should not be taken at face value.**
Selectolax is a Cython binding over Lexbor and is normally *faster* than lxml on
parse-heavy work; a 99x loss against lxml is not consistent with its general
reputation and most likely reflects a benchmark shape that favours lxml's
`::text` pseudo-element path (e.g. repeated per-node Python-level calls, or
re-parsing). These are **vendor-run benchmarks**. If parse throughput ever
becomes a real constraint in Eulen's document pipeline, re-measure on Eulen's own
corpus rather than trusting either party's numbers. Note also that Scrapling
beating "Raw Lxml" by 1.286x means the comparison is against a particular lxml
*usage pattern*, not against lxml's ceiling.

Practically: at 1.99 ms vs 2.56 ms for a 5000-element page, **parser choice is
not a meaningful lever on Eulen's economics.** Network latency and model tokens
dominate by three to four orders of magnitude. Do not optimize here.

## 1.10 Subsystem mapping — Scrapling

| Eulen subsystem | Relevance | Specific hook |
|---|---|---|
| **Deep Research** | **High** | `Convertor._sanitize_for_ai` + `_strip_noise_tags` + `main_content_only=True` as the mandatory ingest filter; `AutoThrottle` for outbound politeness; `Scheduler` snapshot/restore for resumable multi-hour runs |
| **Web Search** | Medium | The `Fetcher` (curl_cffi impersonate) tier is the cheap default for reading result URLs; browser tiers only on demonstrated failure |
| **Agent tasks (recurring monitoring)** | **High** | Adaptive relocation is the only credible answer found in this group to "the watched page got restyled and my task now silently reports nothing" (`EULEN_UX_BLUEPRINT.md` §7.4 item 1) |
| **Retrieval / indexing** | Medium | `_extract_content`'s markdown path is a reasonable HTML→chunk-ready-text stage for Firecrawl-adjacent content; **not** for the scanned book library (that is an OCR problem, §3.7) |
| **Infrastructure** | Medium | `CapacityLimiter` global+per-domain composition; `robots.txt` floor-raising semantics; atomic-write cache discipline |
| **Security** | **High** | `_sanitize_for_ai`; `hmac.compare_digest` auth; the `# nosec` naming discipline |
| **Model / Agent performance** | Low-Medium | `main_content_only` and noise-tag stripping are a direct token reduction on every fetched page — the "better results at equal-or-fewer tokens" mandate, applied at the cheapest possible layer |
| Council, chat harness, Memory | **None found** | No relevance |

## 1.11 Blind spots in Eulen's design that Scrapling exposes

1. `[VERIFIED]` **No retrieval-side prompt-injection defense is specified
   anywhere in Eulen's documents.** Injection is treated purely as a user-content
   problem. §1.4 above.
2. `[VERIFIED]` **No SSRF posture, and no robots.txt posture.** Deep Research
   means an LLM chooses URLs that Eulen's server then fetches. Zero documents
   mention constraining that. Agent-Reach's `normalize_public_http_url` (§2.5) is
   the direct answer to the first; Scrapling's `RobotsTxtManager` semantics to the
   second.
3. `[INFERRED]` **No outbound rate-limiting/politeness contract.** The queueing
   rule is specified inbound-only. A Deep Research run is an outbound burst.
4. `[INFERRED]` **Recurring monitoring's failure mode is unaddressed.** §7.4's UX
   contract promises honest "nothing worth surfacing yet" — but a broken selector
   and a genuinely quiet source are indistinguishable without something like
   thresholded relocation, or at minimum a "the page structure changed, I can no
   longer read the region you asked me to watch" state.
5. `[INFERRED]` **No fetch-tier escalation ladder is specified.** Scrapling makes
   the three-tier cost gradient explicit (HTTP-impersonate → Playwright →
   stealth+solver). Eulen should decide its ladder deliberately, because the cost
   difference between tiers is roughly two orders of magnitude per document.

---

# 2. Repo 2: Agent-Reach

## 2.1 Discrepancy notice, and what it actually is

`[VERIFIED]` The URL in the assignment (`Panniantong/agent-reach`) resolves —
GitHub repository names are case-insensitive — but the **canonical name is
`Panniantong/Agent-Reach`**, which is what `api.github.com` returns. Minor, but
worth recording so downstream synthesis does not treat them as two projects.

| Field | Value `[VERIFIED]` |
|---|---|
| Canonical | `Panniantong/Agent-Reach` |
| Version | 1.5.0 |
| License | **MIT** |
| Stars / forks | 73,108 / 6,219 |
| Created / last push | 2026-02-24 / 2026-08-12 |
| Author | "Neo Reid" |
| Python | `>=3.10`; build backend `hatchling` |
| Description | "Give your AI agent eyes to see the entire internet. Read & search Twitter, Reddit, YouTube, GitHub, Bilibili, XiaoHongShu — one CLI, zero API fees." |

**The name is misleading, and the premise in the assignment brief needs
correcting.** `[VERIFIED]` from `agent_reach/core.py`, whose module docstring is
unambiguous:

```python
"""
AgentReach — installer, doctor, and configuration tool.

Agent Reach helps AI agents install and configure upstream platform tools
(twitter-cli, yt-dlp, mcporter, gh CLI, etc.). After installation, agents
call the upstream tools directly — no wrapper layer needed.
"""
```

The `AgentReach` class has exactly **two public methods**: `doctor()` and
`doctor_report()`. Its own docstring says "This class provides health-check
functionality. For reading/searching, use the upstream tools directly (see
SKILL.md for commands)."

**It is not a browser-use agent. It is not a search/retrieval agent. It is not an
orchestration framework. It has no agentic loop, no planner, no tool-calling
harness, and no prompting strategy of its own.** `[VERIFIED]` — I read
`core.py` (42 lines), `channels/base.py` (70), `integrations/mcp_server.py` (79),
`probe.py` (120), `backends/opencli.py` (196), `channels/web.py` (67),
`channels/exa_search.py` (44), `utils/url.py` (121), `config.py` (233), and the
Skill markdown. The bulk of the codebase is `cli.py` at 2,350 lines — an
installer/doctor CLI.

Its MCP server registers **one** tool:

```python
return [
    Tool(name="get_status",
         description="Get Agent Reach status: which channels are installed and active.",
         inputSchema={"type": "object", "properties": {}}),
]
```

## 2.2 The actual architecture — capability-as-documentation

The interesting idea here is real, just not the one the name implies. Agent-Reach
delivers agent capability as a **Claude Code Skill** — markdown that a host agent
reads — rather than as tool wrappers. `[VERIFIED]` `agent_reach/skill/SKILL_en.md`
(152 lines) plus seven `references/*.md` files (`search`, `web`, `social`, `dev`,
`video`, `career`, `finance`).

`SKILL_en.md` frontmatter:

```yaml
description: >
  MUST USE when user wants to research/search/look up/find anything on the
  internet ...
  15 platforms, multi-backend routing (OpenCLI / per-platform CLIs / APIs).
  Zero config for 6 channels. Run `agent-reach doctor --json` to see which
  backend serves each platform right now.

  NOT for: writing reports/analysis/translation (this skill only FETCHES
  internet content); posting/commenting/liking (write operations); platforms
  that already have a dedicated skill installed (prefer that skill).
```

Its "Standing rules" and routing table:

| User intent | Category → reference |
|---|---|
| Web / code search | `references/search.md` |
| Social platforms | `references/social.md` |
| Jobs / LinkedIn | `references/career.md` |
| GitHub / code | `references/dev.md` |
| Web pages / articles / RSS | `references/web.md` |
| Video / podcast transcripts | `references/video.md` |
| Stocks | `references/finance.md` |

Standing rule 1 is the notable one: *"Health-check before acting … Use a
populated `active_backend`; `active_backend: null` means Doctor deliberately
skipped a live probe to avoid browser-cookie reads or remote writes, **not** that
no backend exists."* Standing rule 3: *"On failure, follow the retry chains in
references/ — **never guess commands**."*

The actual retrieval commands are startlingly thin — from `references/web.md`
and the SKILL quick-commands:

```bash
curl -s "https://r.jina.ai/URL"                                  # any web page
mcporter call exa.web_search_exa query="query" numResults=5      # web search
gh search repos "query" --sort stars --limit 10                  # GitHub
yt-dlp --write-sub --write-auto-sub --skip-download -o "/tmp/%(id)s" "URL"
curl -s "https://www.v2ex.com/api/topics/hot.json" -H "User-Agent: agent-reach/1.0"
```

That is the whole web-reading strategy: **`https://r.jina.ai/<url>`**, a
third-party hosted reader.

## 2.3 The `Channel` abstraction and health-gated backend routing

`[VERIFIED]` `agent_reach/channels/base.py` — the best-designed part of the repo,
and its docstring states the design contract explicitly:

```
Backend routing semantics:
  - `backends` is an ORDERED candidate list: backends[0] is the preferred
    backend, the rest are fallbacks. "Switching backends" for a platform
    means reordering this list (or a user override) — not rewriting code.
  - check() must set `self.active_backend` to the backend that is actually
    serving the channel right now (None when nothing usable is found).
    shutil.which() alone is NOT proof of health — a stale venv shim passes
    which() but cannot execute (see agent_reach.probe).
```

```python
class Channel(ABC):
    name: str = ""
    description: str = ""
    backends: List[str] = []       # ordered candidates — backends[0] = preferred
    tier: int = 0                  # 0=zero-config, 1=needs free key, 2=needs setup
    active_backend: Optional[str] = None

    @abstractmethod
    def can_handle(self, url: str) -> bool: ...

    def ordered_backends(self, config=None) -> List[str]:
        """... unknown values are ignored so a stale override can never hide
        working backends."""
```

`check()` returns `(status, message)` where status ∈ `'ok' | 'warn' | 'off' | 'error'`.

`agent_reach/probe.py` implements the "which() is not proof" discipline:

```python
_BROKEN_EXIT_CODES = (126, 127)

@dataclass
class ProbeResult:
    status: str  # "ok" | "missing" | "broken" | "timeout" | "error"
```

with a docstring warning that `probe_command` is for **side-effect-free** probes
only, because `retries` re-runs the command verbatim with no backoff.

`backends/opencli.py` shows the discipline applied under adversarial conditions,
with findings marked *"(verified live)"*:

```
  - `opencli doctor` AUTO-STARTS the daemon — a side effect, so health
    checks must never use it.
  - Only ``--version`` is a side-effect-free CLI fast path; live daemon state
    is read from its documented loopback ``/status`` API.
  - "Extension: disconnected" can mean a sleeping service worker, a disabled
    extension, or an extension that was never loaded. ... only a live daemon
    connection proves the browser actually loaded and enabled the extension.
```

And `exa_search.py` refuses to overstate:

> *"Exa 已写入 mcporter 配置，但 Doctor 未启动远端服务做连通验证，不能仅凭配置宣称可用。"*
> ("Exa is written into the mcporter config, but Doctor did not start the remote
> service to verify connectivity — configuration alone cannot be claimed as
> availability.")

`[INFERRED]` **This epistemic discipline is the single genuinely valuable idea in
the repository, and it maps directly onto Eulen's most load-bearing UX
commitment.** `EULEN_UX_BLUEPRINT.md` §6.2: *"When nothing grounds an answer …
Eulen says so plainly and offers the next real option (checking the web, if that
capability is enabled) rather than answering ungrounded and looking equally
confident either way."* Agent-Reach applies the same rule one layer down, to
*capability* rather than *content*: never claim a source is available on the
strength of configuration alone; distinguish "unavailable", "present but broken",
"deliberately not checked", and "verified working" as four different states with
four different honest messages.

Eulen's retrieval layer has exactly this problem in a harder form. When
university+major silo retrieval returns nothing, the honest answers are
genuinely different: *no such silo exists for your university* vs. *the silo
exists but the index is empty* vs. *the silo has content but nothing matched* vs.
*the retrieval service errored*. Collapsing all four to "I couldn't find
anything" is exactly the ungrounded-confidence failure §6.2 forbids, moved one
level down the stack where nobody is currently looking for it.

- **Recommendation:** **adapt as an idea.** Give Eulen's retrieval silos and web
  tools an explicit health/availability state machine with a four-way vocabulary,
  and surface the distinction in the grounding UX.
- **Effort:** Low-Medium (a design decision plus plumbing).
  **Impact:** **High** — it protects §6.2, the blueprint's self-declared "single
  most load-bearing pattern". **Cost-efficiency:** Excellent — zero token cost.

## 2.4 The `_is_antibot_page` heuristic

`[VERIFIED]` `agent_reach/channels/web.py`:

```python
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_ANTIBOT_SCAN_BYTES = 4096

def _is_antibot_page(body: bytes) -> bool:
    """Recognize high-confidence Jina/Cloudflare challenge responses."""
    sample = body[:_ANTIBOT_SCAN_BYTES].decode("utf-8", errors="ignore").casefold()
    jina_captcha_warning = "warning:" in sample and "requiring captcha" in sample
    challenge_structure = any(marker in sample for marker in (
        "title: just a moment...",
        "## performing security verification",
        "title: attention required! | cloudflare",
    ))
    cloudflare_block = "title: attention required! | cloudflare" in sample and (
        "ray id" in sample or "/cdn-cgi/challenge-platform/" in sample
    )
    return (jina_captcha_warning and challenge_structure) or cloudflare_block
```

The right instinct — *never hand a challenge page to the model as if it were
content* — with a hard size cap and a bounded 4 KB scan window. But it covers
only two vendors, and requires conjunctions that make it conservative. Crawl4AI's
`antibot_detector.py` (§3.3) does the same job across roughly nine vendors in
three confidence tiers, with an explicitly stated cost asymmetry. **Take
Crawl4AI's, not this one.**

## 2.5 `normalize_public_http_url` — directly liftable SSRF guard

`[VERIFIED]` `agent_reach/utils/url.py`, MIT, 121 lines, stdlib-only
(`ipaddress`, `socket`, `urllib.parse`). This is the answer to the SSRF blind
spot identified in §1.11.

```python
_BLOCKED_PUBLIC_FETCH_HOSTS = {
    "home.arpa", "instance-data", "internal", "ip6-localhost", "ip6-loopback",
    "lan", "local", "localdomain", "localhost", "metadata.google.internal",
}
_BLOCKED_PUBLIC_FETCH_SUFFIXES = (
    ".home.arpa", ".internal", ".lan", ".local", ".localdomain", ".localhost",
)
```

`normalize_public_http_url(url)` rejects unless *all* hold: no backslash, no
whitespace/control chars in the raw string; scheme ∈ `{http, https}`; non-empty
host; **no userinfo** (`parsed.username`/`parsed.password` both `None`); no `%`
in host; host not in the blocklist and not suffix-matched; host contains a `.`
*or* is a valid IP literal; and any IP literal satisfies `.is_global`.

Two details most hand-rolled guards miss:

- `_literal_ip_address()` falls back to `socket.inet_aton()` to catch **legacy
  IPv4 spellings** — `0x7f.1`, `2130706433`, `127.1` all normalize to loopback
  and would otherwise slip past `ipaddress.ip_address()`.
- `_ = parsed.port` is accessed purely for its side effect: `urlsplit` is lazy
  and only validates a malformed/out-of-range port when `.port` is read. The
  comment says so: *"Force that validation here so hostile authorities fail closed."*

`host_matches()` / `domain_matches()` use `parsed.hostname` rather than substring
matching, with the comment naming the attacks: *"prevents lookalikes such as
`x.com.evil.test` and userinfo disguises such as `x.com@evil.test`."*

`[INFERRED]` **Known limitation:** this validates the *hostname* and does not
re-check the resolved IP at connect time, so it does **not** stop DNS rebinding
(a public hostname whose A record points at `169.254.169.254`). For a service on
Railway, cloud metadata endpoints are the concrete threat. Eulen's version should
add resolve-then-validate-then-pin, or route all outbound Deep Research fetches
through an egress proxy that enforces the same policy at the network layer.

- **Recommendation:** **integrate directly as code** (MIT, ~120 lines,
  stdlib-only), **extended** with post-resolution IP validation.
- **Effort:** Low (a day including the rebinding hardening).
  **Impact:** **High** — closes a verified, entirely unaddressed hole in a
  system whose defining feature is "the model picks a URL and the server fetches it".
  **Cost-efficiency:** Excellent.

## 2.6 Secret hygiene

`[VERIFIED]` — worth noting because it aligns with Eulen's explicit rule:

- `Config(read_only=True)` in the MCP server.
- All exception text passes through `scrub_url_credentials(e)` before reaching
  the model: `text=f"Error: {scrub_url_credentials(e)}"`.
- `SKILL_en.md` on Twitter: *"explicitly provide `TWITTER_AUTH_TOKEN` and
  `TWITTER_CT0` in the child-process environment **without logging their values**."*
- `SECURITY.md` present at root; `docs/dependency-locking.md` and a
  `constraints.txt` at root indicate pinned transitive dependencies.

`[INFERRED]` The "scrub credentials out of exception text before it reaches the
model" pattern is a small, cheap, and non-obvious control that Eulen should adopt
wholesale — every tool error that surfaces into a model's context is a
potential credential leak into a conversation that is, per Eulen's own legal
posture, **retained indefinitely**.

## 2.7 Why not to integrate Agent-Reach

`[VERIFIED]` unless noted:

1. **Platform coverage is wrong for the audience.** Fifteen platforms, heavily
   Chinese-social: XiaoHongShu, Bilibili, V2EX, Xueqiu, Xiaoyuzhou. For Jordanian
   university students, near-zero overlap. Zero academic sources. No Arabic
   platform of any kind.
2. **Login-backed channels are architecturally incompatible with multi-tenant
   SaaS.** Reddit, Twitter, Instagram, Facebook, LinkedIn, XiaoHongShu all require
   the *user's own* browser cookies. OpenCLI drives "the user's real Chrome via a
   browser-bridge extension + local daemon … desktop-only (no headless)"
   (`backends/opencli.py` docstring). Eulen is a hosted service.
3. **The web-reading path is a single third-party dependency.**
   `https://r.jina.ai/` for every page: an unbounded external dependency, no SLA,
   and `[INFERRED]` a data-flow concern — every URL Eulen reads would be disclosed
   to a third party, which sits awkwardly beside `AIMWARE_VOICE.md`'s
   no-internal-disclosure posture and Eulen's indefinite-retention legal stance.
4. **Bilingual strings.** Channel `description` and `check()` messages are
   Chinese (`description = "任意网页"`, `"全网语义搜索"`). Not a defect in the
   project; a hard blocker for reuse in a product with an English-first,
   Arabic-second localization contract.
5. **Supply-chain surface.** Working capability requires `opencli`, `twitter-cli`,
   `mcporter`, `gh`, `yt-dlp`, `bili-cli`, `rdt-cli` — a fleet of third-party
   CLIs, several of them cookie-consuming, none under Eulen's control.
6. `[VERIFIED]` **There is no agentic-loop design to learn from.** The planning is
   a markdown routing table; the loop belongs to whatever host agent reads it.

## 2.8 Subsystem mapping — Agent-Reach

| Eulen subsystem | Relevance | Specific hook |
|---|---|---|
| **Security / Infrastructure** | **High** | `normalize_public_http_url` (§2.5); `scrub_url_credentials` on tool errors (§2.6) |
| **Search / Web Search / Deep Research** | **Medium (as pattern only)** | Health-gated ordered-backend routing with an honest four-state vocabulary (§2.3) |
| **Retrieval** | **Medium (as pattern only)** | The same four-state honesty applied to silo fallback (university+major → major → global): distinguish absent / empty / no-match / errored |
| **Citation & grounding UX (§6.2)** | Medium | `active_backend: null` means "deliberately not probed", **not** "unavailable" — the exact distinction Eulen's grounding honesty needs one layer down |
| **Skills (§7.5)** | Low-Medium | Its `SKILL.md` + `references/*.md` split (thin always-loaded router, fat lazily-loaded references) is a defensible token-budget shape for Eulen's platform-provided skills |
| Model perf, Agent perf, Council, chat harness, Memory, Document processing | **None found** | — |

## 2.9 Blind spots Agent-Reach exposes

1. `[VERIFIED]` **SSRF is entirely unaddressed in Eulen's docs.** §2.5.
2. `[INFERRED]` **Eulen has no specified "source unavailable vs. source empty vs.
   source errored" vocabulary.** §2.3. Highest-leverage finding in this repo.
3. `[INFERRED]` **No specified handling for credentials leaking into model
   context via tool exception text.** §2.6.
4. `[INFERRED]` **Retrieval-tool health-checking is unspecified.** If Elicit's API
   is down mid-Deep-Research, does Eulen say "no papers found" (a lie) or "I
   couldn't reach the paper index" (the truth)? §6.2's contract implies the
   latter, but nothing in the architecture guarantees it.

---

# 3. Complementary Python package landscape

All versions and licenses `[VERIFIED]` via `pypi.org/pypi/<pkg>/json` and
`api.github.com` on 2026-08-20.

## 3.1 Overview table

| Package | Version | License | Stars | Role | Eulen fit |
|---|---|---|---|---|---|
| `trafilatura` | 2.2.0 | Apache-2.0 | 6,665 | Boilerplate-stripping text/metadata extraction | **Strong — adopt** |
| `crawl4ai` | 0.9.2 | Apache-2.0 | 78,718 | LLM-oriented crawler: markdown gen, content filters, adaptive stopping, block detection | **Strong — mine for components** |
| `crawlee` (Python) | 1.9.2 | Apache-2.0 | 9,448 | Production crawler framework (Apify) | Strong if you want a framework |
| `firecrawl-py` | 4.37.0 | MIT (SDK) | *(server AGPL-3.0)* | Firecrawl API SDK — **incl. a paper index** | **Already native; under-exploited** |
| `exa-py` | 2.18.1 | MIT | — | Neural/semantic web search API | Candidate for Deep Research search |
| `tavily-python` | 0.7.27 | (unset) | — | LLM-oriented search API | Candidate |
| `ddgs` | 9.15.0 | MIT | — | Metasearch aggregator, no API key | Free fallback only |
| `browser-use` | 0.13.8 | MIT | 109,783 | LLM-driven browser agent | **Reject for MVP** |
| `playwright` | 1.62.0 | Apache-2.0 | — | Browser automation substrate | Substrate, not a decision |
| `curl-cffi` | 0.16.0 | MIT | — | TLS/JA3-impersonating HTTP client | **Adopt as default fetch tier** |
| `primp` | 1.3.1 | MIT | — | Rust impersonating HTTP client | Alternative to curl-cffi |
| `camoufox` | 0.5.5 | MIT | — | Anti-detect Firefox wrapper | Reference only |
| `selectolax` | 0.4.11 | MIT | — | Cython/Lexbor HTML parser | Marginal |
| `resiliparse` | 1.0.9 | Apache-2.0 | — | Fast, robust web-archive parsing | Reference |
| `readability-lxml` | 0.8.4.1 | Apache-2.0 | — | Classic readability port | Superseded by trafilatura |
| `docling` | 2.120.3 | MIT | — | PDF/DOCX/HTML → unified doc model | **Strong for book library** |
| `marker-pdf` | 2.0.0 | Apache-2.0 | — | PDF → markdown, high accuracy | **Strong for book library** |

## 3.2 Extraction quality — `trafilatura` is the measured winner

`[VERIFIED]` from `trafilatura.readthedocs.io/en/latest/evaluation.html`, dataset
dated 2026-08-04: **990 documents, 2,951 text and 2,966 boilerplate segments,
Python 3.13.**

| Library | Precision | Recall | Accuracy | F-Score | Speed |
|---|---|---|---|---|---|
| html2text 2025.4.15 | 0.525 | 0.900 | 0.544 | 0.663 | 2.8x |
| beautifulsoup4 4.15.0 | 0.532 | 0.980 | 0.561 | 0.690 | 2.1x |
| inscriptis 2.7.3 | 0.534 | 0.991 | 0.564 | 0.694 | 1.1x |
| newspaper4k 0.9.6 | 0.878 | 0.736 | 0.817 | 0.801 | 6.6x |
| goose3 3.1.22 | 0.936 | 0.714 | 0.833 | 0.810 | 10.2x |
| resiliparse 1.0.9 | 0.705 | 0.955 | 0.778 | 0.811 | **0.3x** |
| readability-lxml 0.8.4.1 | 0.898 | 0.764 | 0.839 | 0.826 | 2.6x |
| justext 3.0.2 | 0.864 | 0.859 | 0.862 | 0.862 | 2.3x |
| magic-html 0.1.8 | 0.887 | 0.891 | 0.889 | 0.889 | 3.5x |
| **trafilatura 2.2.0 (standard)** | **0.906** | **0.943** | **0.923** | **0.924** | 3.2x |

`[SPECULATIVE]` These are the *maintainer's own* benchmarks, so weight
accordingly — but unlike Scrapling's, they are published with dataset size,
segment counts, and a reproducible harness, and trafilatura's lead over the
nearest competitor (0.924 vs 0.889 F) is comfortable. `resiliparse` at 0.3x speed
is ~10x faster than trafilatura for 0.811 F — the right pick only if throughput
dominates quality, which for Eulen it does not.

**Why this matters economically.** `[INFERRED]` The gap between
`markdownify(body)` — which is what Scrapling's `Convertor` does, and it does
*no* boilerplate scoring, only tag-dropping — and trafilatura's 0.906-precision
extraction is nav bars, cookie banners, related-article rails, and footers. On a
typical article that is plausibly 40–70% of the tokens. Every one of those tokens
is billed against Eulen's per-message economics **and** competes for the shared
128K–200K context budget against RAG passages and memory output. This is the
cheapest available instance of the "better results at equal-or-fewer tokens"
mandate.

- **Recommendation:** **integrate directly as code.** Use `trafilatura` as the
  primary HTML→text stage for all fetched web content; keep Scrapling's
  `_sanitize_for_ai` as a *pre*-pass (they solve different problems: trafilatura
  removes boilerplate, `_sanitize_for_ai` removes *deliberately hidden* content,
  and boilerplate scoring will not reliably catch a `display:none` injection
  payload because such payloads are written to look like body prose).
- **Effort:** Very low. **Impact:** High. **Cost-efficiency:** Excellent —
  arguably the single best token-per-dollar change available in this group.

**Pipeline recommendation** `[INFERRED]`:

```
fetch → antibot/block gate (crawl4ai patterns)
      → _sanitize_for_ai (Scrapling: hidden nodes, ZWC, control chars)
      → trafilatura.extract (boilerplate removal, metadata)
      → chunk → index / context
```

## 3.3 `crawl4ai` — mine it for three components, not the framework

`[VERIFIED]` `unclecode/crawl4ai`, Apache-2.0, 78,718 stars, pushed 2026-08-19.
Module list read from the git tree; three modules read in full.

### (a) `antibot_detector.py` — a three-tier block-detection table

`[VERIFIED]`, 281 lines. Its stated philosophy:

> *"Detection philosophy: false positives are cheap (the fallback mechanism
> rescues them), false negatives are catastrophic (user gets garbage). Err on the
> side of detection."*

Tier 1 (structural, any page size — 14 patterns) covers **Akamai** (`Reference #`
regex `r"Reference\s*#\s*[\d]+\.[0-9a-f]+\.\d+\.[0-9a-f]+"`, "Pardon Our
Interruption"), **Cloudflare** (`__cf_chl_f_tk=`, `<span class="cf-error-code">\d{4}</span>`,
`/cdn-cgi/challenge-platform/\S+orchestrate`), **PerimeterX/HUMAN**
(`window._pxAppId\s*=`, `captcha.px-cdn.net`), **DataDome**
(`captcha-delivery.com`), **Imperva/Incapsula** (`_Incapsula_Resource`,
"Incapsula incident ID"), **Sucuri**, and **Kasada**
(`KPSDK.scriptStart = KPSDK.now()`).

Tier 2 (generic phrases, only on pages `< _TIER2_MAX_SIZE = 10000` bytes or any
error status) covers "Access Denied", "Checking your browser",
`<title>Just a moment`, `class="g-recaptcha"`, `class="h-captcha"`.

Tier 3 is a structural-integrity check on pages `< _STRUCTURAL_MAX_SIZE = 50000`,
catching "silent blocks, anti-bot redirects, incomplete renders that pass pattern
detection but are structurally broken", with `_BLOCK_PAGE_MAX_SIZE = 5000` and
`_EMPTY_CONTENT_THRESHOLD = 100`.

The tier discipline is exactly right: the patterns that appear in *legitimate*
article text ("Access Denied" in a security blog post) are gated behind a size
constraint; the ones that never do are not.

- **Recommendation:** **integrate directly as code** (Apache-2.0). This is the
  gate that stops Eulen paying inference tokens to summarize a Cloudflare
  interstitial, and — more importantly for §6.2 — stops it *citing* one as a
  grounded source.
- **Effort:** Very low. **Impact:** High. **Cost-efficiency:** Excellent.

### (b) `adaptive_crawler.py` — an LLM-free stop condition for Deep Research

`[VERIFIED]`, 1,922 lines. `AdaptiveConfig` defaults:

```python
confidence_threshold: float = 0.7
strategy: str = "statistical"            # statistical | embedding | llm
saturation_threshold: float = 0.8
coverage_weight: float = 0.4
saturation_weight: float = 0.3           # consistency_weight makes up the rest
coverage_threshold: float = 0.85         # embedding strategy
embedding_min_confidence_threshold: float = 0.1
embedding_coverage_radius: float = 0.2
```

`StatisticalStrategy.calculate_confidence` — **no LLM, no embeddings**:

```python
confidence = 0.4 * coverage + 0.3 * consistency + 0.3 * saturation
```

- **coverage** — per query term, `doc_coverage = df / total_documents` boosted by
  `freq_signal = log(1+tf)/log(1+max_tf)`, combined as
  `doc_coverage * (1 + 0.5 * freq_signal)`, averaged over terms, then
  `min(1.0, sqrt(coverage))` "to make score more intuitive".
- **consistency** — mean pairwise **Jaccard** similarity of term sets across the
  knowledge base; returns `1.0` for `< 2` documents.
- **saturation** — `1 - (recent_new_term_rate / initial_new_term_rate)`, clamped
  to `[0,1]`: the diminishing-returns signal.

`rank_links` scores pending links by expected information gain, with BM25
parameters `k1=1.2`, `b=0.75`. `CrawlState` has `save(path)` / `load(path)` for
resumability.

`[INFERRED]` **This is directly on point for Eulen's Deep Research, and for its
economics.** §6.3's Deep Research draws a tier-gated quota (Idle none, Mach
limited, Escape full) and promises "a few minutes of deeper research across more
sources". The hardest engineering question in that feature is *when to stop* —
and the naive answer (ask the model after every batch) is precisely the
token-burning pattern Eulen's economic discipline exists to prevent. Crawl4AI
gives a defensible stop condition computed from **term statistics alone, at zero
inference cost**, and the saturation term is the one that maps most directly onto
"we are no longer learning anything new."

The three weights (0.4/0.3/0.3) and `confidence_threshold=0.7` are unvalidated
defaults, not laws. They should be calibrated against Eulen's own corpora
(scanned textbooks behave nothing like web articles), and the coverage term is
purely lexical — a real weakness for a **bilingual** product, where Arabic
morphology makes surface term-frequency a poor coverage proxy. `[SPECULATIVE]`
For Arabic, either lemmatize before tokenizing or fall back to the embedding
strategy.

- **Recommendation:** **test experimentally, then adapt as an idea.** Do not
  vendor the 1,922-line module; port the ~120-line `StatisticalStrategy` and
  calibrate.
- **Effort:** Medium (port is small; calibration is the real work).
  **Impact:** **High** — it is the core algorithm of a flagship, tier-gated
  feature. **Cost-efficiency:** **Excellent** — its entire purpose is avoiding
  inference calls.

### (c) `content_filter_strategy.py` — query-aware pruning

`[VERIFIED]`, 1,110 lines. Two production filters:

- `BM25ContentFilter(user_query=None, bm25_threshold=1.0, ...)` — chunks the body
  into tag-boundary segments, `rank_bm25.BM25Okapi` scores each against the query
  (falling back to page metadata when no query is given), keeps chunks above
  threshold. `min_word_threshold` drops short fragments.
- `PruningContentFilter(min_word_threshold=None, threshold_type="fixed", threshold=0.48)`
  — query-independent structural pruning with an optional dynamic threshold.

`[INFERRED]` `BM25ContentFilter` is a **second, query-aware** token reduction
sitting *after* trafilatura's query-independent boilerplate removal. On a 15,000-token
article where the student's question touches two sections, this is the difference
between spending 15,000 tokens and 2,000. Given that Eulen budgets its context as
**one shared pool** across system prompt, user prompt, RAG, memory, and history,
every token a Deep Research page does not consume is a token available to memory
and history — this is a context-budget lever, not only a cost lever.

- **Recommendation:** **test experimentally.** Measure whether BM25 pruning
  degrades citation quality before shipping it — over-pruning would directly
  damage §6.2's "show the passage, not the title" contract by removing the
  surrounding context a passage needs to be checkable.
- **Effort:** Low. **Impact:** Medium-High. **Cost-efficiency:** Excellent if
  quality holds.

### (d) The framework itself

`crawl4ai` also ships `async_dispatcher.py`, `async_url_seeder.py`,
`browser_profiler.py`, `proxy_strategy.py`, `table_extraction.py`,
`chunking_strategy.py`, `markdown_generation_strategy.py`,
`extraction_strategy.py`, `link_preview.py`, `docker_client.py`, and
`async_database.py`. `[SPECULATIVE]` Taking the whole framework brings a large
dependency surface (it imports BeautifulSoup in the filter path, `rank_bm25`, and
its own SQLite layer) for capability Eulen mostly does not need. **Mine the three
components; do not adopt the framework.**

## 3.4 `firecrawl-py` — the finding that matters most

Firecrawl is **already native infrastructure** in Eulen's design, so this is not
a proposal to add anything. It is a claim that a capability already paid for is
being left on the table.

`[VERIFIED]` from `pypi.org/pypi/firecrawl-py/json` (v4.37.0, MIT SDK), the
package **summary** reads:

> *"Python SDK for the Firecrawl API: web scraping, crawling, web search, and
> **scientific literature search over a research paper index of PubMed, bioRxiv,
> medRxiv and arXiv abstracts**"*

And from the long description, verbatim:

> **Research / paper search**
>
> Use `search_papers` to search Firecrawl's research paper index: ~43M paper
> abstracts, roughly 90% biomedical and life sciences (PubMed, bioRxiv, medRxiv),
> plus arXiv for physics, mathematics and computer science.

```python
papers = firecrawl.search_papers("CRISPR base editing off-target effects ...", k=10)
paper  = firecrawl.inspect_paper("pmid:<id>")          # accepts pmid:, pmcid:, doi:, arxiv:
passages = firecrawl.read_paper(
    "pmid:<id>",
    "what was the primary endpoint and the reported hazard ratio?",
    k=4,
)                                                       # ← passages, not abstracts
related = firecrawl.related_papers("pmid:<id>", intent="replication attempts in larger cohorts", k=20)
```

Also documented `[VERIFIED]`:

- `search(query, categories=["research"])` — explicitly documented as *"a website
  filter, not the paper index. It restricts ordinary web search to roughly 14
  academic domains (arxiv.org, pubmed.ncbi.nlm.nih.gov, nature.com, biorxiv.org, …)."*
  A useful, cheap Deep Research source restriction that is **not** the paper index.
- `parse(bytes, filename=, content_type=, options=ParseOptions(formats=["markdown"]))`
  — upload local `html`/`pdf`/`docx` bytes as multipart and get a parsed document.
- Research methods **return raw JSON dicts, not typed models, and are camelCase**
  (`paperId`, `primaryId`, `articleRank`, `poolSize`) — unlike the rest of the SDK.
  A real integration gotcha, documented by the vendor.
- All methods exist on `AsyncFirecrawl` with the same names — important for a
  FastAPI backend.

### Why this is architecturally significant

`[INFERRED]` The briefing states, as verified against Elicit's OpenAPI spec, that
Elicit's raw API (`POST /search/papers`, `/search/trials`) returns **structured
metadata + abstracts only, with no LLM-generated synthesis field**. Eulen's §6.2
contract demands *"exactly where the claim came from — the passage, not just a
title."* There is a gap between what Elicit's API returns and what §6.2 requires,
and closing it means Eulen fetching and passage-extracting papers itself — which
costs tokens, latency, and engineering.

`firecrawl.read_paper(id, question, k)` returns **the passages inside a paper
that answer a specific question**. That is the §6.2 primitive, from a vendor
already in the stack.

**Necessary caveats, and I am not resolving anything with this:**

1. **Coverage is wrong-shaped for Eulen's audience.** ~90% biomedical/life
   sciences plus arXiv (physics/math/CS). Jordanian university majors span law,
   business, engineering, humanities, education — largely uncovered. It
   supplements Elicit; it does not replace it.
2. **No Arabic.** This does **not** touch the verified Arabic-academic-source gap.
   `[OPEN]` — unchanged.
3. **Firecrawl's own server is AGPL-3.0** `[VERIFIED]` via
   `api.github.com/repos/mendableai/firecrawl` (which now resolves to
   `firecrawl/firecrawl`, 169,667 stars). The **SDK is MIT**, so calling the
   hosted API carries no copyleft obligation — but **self-hosting the Firecrawl
   server and building Eulen against it would raise AGPL §13 network-use
   questions.** This is a real decision point that should be recorded explicitly,
   not discovered later. I am flagging it, not resolving it.
4. Deepening reliance on one vendor for scraping *and* paper retrieval *and*
   parsing concentrates risk. The briefing correctly notes replacing Firecrawl is
   a real architectural swap; the same logic says *expanding* its role is one too.

- **Recommendation:** **test experimentally, urgently.** Run
  `search_papers` / `read_paper` against a realistic sample of Jordanian
  curriculum queries in **both** English and Arabic, and measure recall against
  Elicit on the same set. Then decide whether it is a complement to Elicit's
  conditional invocation, a fallback, or nothing.
- **Effort:** Low (an afternoon; the SDK is already a dependency).
  **Impact:** **Potentially very high** — it bears on §6.2, on the routing layer's
  Elicit-invocation decision, and on Deep Research's source set.
  **Cost-efficiency:** Unknown until measured — Firecrawl's research endpoints are
  priced separately and must be modelled into `EULEN_UNIT_ECONOMICS.md` before commitment.

## 3.5 Search APIs: `exa-py`, `tavily-python`, `ddgs`

`[VERIFIED]` versions/licenses: `exa-py` 2.18.1 MIT; `tavily-python` 0.7.27
(license field unset on PyPI — **verify before adopting**); `ddgs` 9.15.0 MIT
("Dux Distributed Global Search. A metasearch library that aggregates results
from diverse web search services").

`[INFERRED]` Positioning for Eulen:

- **`exa-py`** — neural/semantic search, strong on technical and documentation
  content. Notably, Agent-Reach itself routes *all* of its web search to Exa
  (`references/search.md`: *"擅长英文内容和技术文档"* — "good at English content
  and technical documentation") while explicitly delegating Chinese-language
  search to a different provider. That is a directly relevant warning:
  **English-optimized semantic search degrades on non-English queries**, and
  Eulen is bilingual by requirement. Any search-provider evaluation must be run
  in Arabic as well as English or it is not an evaluation.
- **`tavily-python`** — purpose-built for LLM agents, returns pre-condensed
  results. Reduces token spend but at a real cost to §6.2: pre-condensed results
  are harder to trace back to a checkable passage. Weigh that explicitly.
- **`ddgs`** — no API key, no cost, but it is a metasearch scraper: rate-limited,
  fragile, and with no availability guarantee. Acceptable only as a
  last-resort fallback, and only if the four-state honesty vocabulary from §2.3 is
  in place so the student is told the result came from a degraded path.

- **Recommendation:** **test experimentally**, bilingually, before choosing.
  **Effort:** Low. **Impact:** Medium-High (search quality is the input to Deep
  Research quality). **Cost-efficiency:** Must be modelled per-provider.

## 3.6 Browser automation: `playwright`, `curl-cffi`, `primp`, `camoufox`, `browser-use`

`[VERIFIED]`: `playwright` 1.62.0 Apache-2.0; `curl-cffi` 0.16.0 MIT (*"libcurl
ffi bindings for Python, with impersonation support"*); `primp` 1.3.1 MIT
(*"HTTP client that can impersonate web browsers"*, Rust-backed); `camoufox`
0.5.5 MIT; `browser-use` 0.13.8, **109,783 stars**, GitHub license MIT, PyPI
license field empty, `requires-python = ">=3.11,<4.0"`.

**Escalation ladder** `[INFERRED]`, roughly two orders of magnitude of cost per
document across the tiers:

1. `curl-cffi` / `primp` — TLS-fingerprint impersonation, no browser. Milliseconds,
   negligible memory. **Should be Eulen's default**; it is what Scrapling's
   `Fetcher` already wraps.
2. `playwright` (or `patchright`) — real browser, for JS-rendered pages. Hundreds
   of MB and seconds per page.
3. `camoufox` / Scrapling `StealthyFetcher` — anti-detect browser + challenge
   solving. Most expensive, most brittle, most legally-adjacent.

**`browser-use` — reject for MVP,** despite being the most-starred project in
this entire review. `[INFERRED]` It drives a browser via **LLM decisions per
step**: every page becomes a vision/DOM-serialization prompt plus a reasoning
step plus an action. For reading a known academic URL that is straightforwardly
the most expensive possible way to accomplish the task, and it is squarely
against Eulen's stated economic discipline. Its actual use case — *interactive*
sites requiring multi-step navigation and form-filling — is not Eulen's use case.
`requires-python >=3.11` is also a constraint worth noting if the backend targets
3.10.

- **Recommendation:** `curl-cffi` **integrate directly**; `playwright`
  **integrate directly** as tier 2; `camoufox` **retain as reference**;
  `browser-use` **retain as reference** and revisit only if a future scope adds
  interactive-site automation.

## 3.7 Document processing: `docling`, `marker-pdf`

Outside strict web-scraping scope but squarely inside the "Document
processing/indexing/reading" subsystem, and connected to the book library
(physical acquisition → scanning → **OCR** → cleaning → chunking → ingestion).

`[VERIFIED]` `docling` 2.120.3, MIT, *"SDK and CLI for parsing PDF, DOCX, HTML,
and more, to a unified document representation for powering downstream workflows
such as gen AI applications."* `marker-pdf` 2.0.0, Apache-2.0, *"Convert
documents to markdown with high speed and accuracy."*

`[INFERRED]` from web research: Surya (the OCR engine behind marker) advertises
90+ languages **including Arabic**, and can be used as Docling's OCR engine.
However, `docling-project/docling` issue **#3021, "How to Extract Scanned Arabic
Text?"** exists as an open question against Docling — `[SPECULATIVE]` a signal
that scanned-Arabic extraction is not turnkey in that stack.

This matters because the book library is **Jordanian university textbooks**, a
substantial fraction of which will be Arabic-language scans, and because
`_extract_content`-style HTML converters are irrelevant to that pipeline
entirely. Two very different document paths need two very different toolchains.

- **Recommendation:** **test experimentally**, and treat Arabic scanned-textbook
  OCR quality as a **first-class risk to measure early**, not a late
  implementation detail. OCR error rate propagates into chunk quality, into
  retrieval quality, and finally into §6.2's promise that an expandable citation
  shows a *checkable* passage — a garbled OCR passage shown as a citation is
  worse than no citation, because it visibly undermines the grounding contract.
- `[OPEN]` This touches the Arabic-source gap and the textbook copyright
  exposure. **Neither is resolved here.**
- **Effort:** Medium-High. **Impact:** High. **Cost-efficiency:** Unknown; OCR is
  a one-time-per-book cost amortized across all retrievals, which is a favourable
  shape.

## 3.8 Parsers: `selectolax`, `resiliparse`, `readability-lxml`

`[VERIFIED]` `selectolax` 0.4.11 MIT (Cython over Modest/Lexbor);
`resiliparse` 1.0.9 Apache-2.0; `readability-lxml` 0.8.4.1 Apache-2.0.

`[INFERRED]` `readability-lxml` (F 0.826) is comprehensively superseded by
trafilatura (F 0.924); no reason to choose it new. `resiliparse` is the
throughput option (0.3x time, F 0.811) — relevant only at web-archive scale,
which Eulen is not at. `selectolax` is a raw parser, not an extractor; given
trafilatura is lxml-based and parse time is not a bottleneck (§1.9), an
`httpx`+`selectolax` stack offers Eulen no advantage over
`curl-cffi`+`trafilatura`, and `curl-cffi` additionally provides TLS
impersonation that `httpx` does not.

## 3.9 `crawlee` (Python)

`[VERIFIED]` `crawlee` 1.9.2, Apache-2.0, `apify/crawlee-python` 9,448 stars,
pushed 2026-08-19. Description: *"...Extract data for AI, LLMs, RAG, or GPTs …
Works with Parsel, BeautifulSoup, Playwright, and raw HTTP. Both headful and
headless mode. With proxy rotation."*

`[SPECULATIVE]` Crawlee is the most *production-shaped* option in this group —
Apify runs it commercially at scale, and it provides the storage/queue/
autoscaling/session-pool/proxy-rotation layer as a coherent whole rather than as
parts to assemble. If Eulen's Deep Research crawling grows beyond
fetch-a-handful-of-URLs into genuine multi-page crawling with resumability, the
build-vs-adopt calculation favours Crawlee over hand-assembling Scrapling's
`Scheduler` + `AutoThrottle` + `ResponseCacheManager`, and it aligns with the
founders' stated **dependency-first** standard.

- **Recommendation:** **retain as reference** for MVP; **re-evaluate** the moment
  Deep Research needs true crawling rather than targeted fetching. Adopting it
  would supersede §1.5 and §1.6.
- **Effort (if adopted):** Medium-High. **Impact:** High at scale, low at MVP.

---

# 4. Cross-cutting synthesis for Group 2

Ranked by practical value × impact ÷ effort.

### 1. Eulen has no retrieval-side content-safety layer, and this group hands you one nearly complete. `[VERIFIED]`

I grepped every root markdown document in `eulen-backend/`. Prompt injection is
discussed **only** as a user-authored-content problem (`EULEN_BLUEPRINT_AUDIT.md:26`,
`:190`; `EULEN_MEMORY_ARCHITECTURE.md:149`; `EULEN_UX_BLUEPRINT.md:671`, `:676`).
**Nothing addresses injection arriving inside content Eulen itself fetched.**
There is no SSRF posture and no robots.txt posture anywhere in the documentation.

Deep Research is precisely the feature that puts scraped stranger text next to
the system prompt, and `AIMWARE_CONCEPT.md` §4.15 already places
prompt-injection defense in explicit MVP scope. The retrieval half of that
requirement is currently unwritten.

Three pieces, all permissively licensed, together roughly 250 lines:

| Piece | Source | License | Effort |
|---|---|---|---|
| `Convertor._sanitize_for_ai` + `_HIDDEN_XPATH` + `_ZWC_PATTERN` | Scrapling `core/shell.py:591–614` | BSD-3 | hours |
| `normalize_public_http_url` (+ post-resolution IP check) | Agent-Reach `utils/url.py` | MIT | ~1 day |
| `_TIER1/2/3_PATTERNS` block detection | crawl4ai `antibot_detector.py` | Apache-2.0 | hours |

**Effort: Low. Impact: High. Cost-efficiency: Excellent.** Recommend
**integrate directly as code**, at the single choke point where any
externally-fetched content becomes model-consumable text.

### 2. Boilerplate-stripped extraction is the cheapest available token lever. `[VERIFIED]` benchmark, `[INFERRED]` savings

trafilatura 2.2.0 measures **F 0.924 / precision 0.906** against 990 documents,
versus `markdownify`-style tag-dropping (Scrapling's approach) which does no
boilerplate scoring at all. The difference is nav, banners, related-article
rails, footers — plausibly 40–70% of a typical article's tokens `[INFERRED]`.

Because Eulen budgets its context as **one shared pool**, those tokens are not
only billed, they are actively competing against RAG passages and memory output
inside a 128K–200K window. Layering crawl4ai's `BM25ContentFilter` afterward adds
a second, query-aware cut.

**Effort: Very low (trafilatura) / Low (BM25 filter). Impact: High.
Cost-efficiency: Excellent.** Recommend **integrate directly** (trafilatura),
**test experimentally** (BM25 filter, measuring citation quality — over-pruning
would damage §6.2's checkable-passage contract).

### 3. Firecrawl's `read_paper` returns exactly the primitive §6.2 requires, from a vendor already in the stack. `[VERIFIED]` API, `[INFERRED]` significance

`firecrawl.read_paper(id, question, k)` — *"Read the passages inside a paper that
answer a specific question"* — over ~43M abstracts (PubMed/bioRxiv/medRxiv/arXiv),
with `search_papers`, `inspect_paper` (accepting `pmid:`/`pmcid:`/`doi:`/`arxiv:`),
and `related_papers(intent=...)` alongside. Elicit's raw API, per the briefing's
own OpenAPI verification, returns metadata + abstracts and no synthesis.

Caveats that must travel with this finding: ~90% biomedical coverage is
wrong-shaped for most Jordanian majors; **no Arabic** (the `[OPEN]` Arabic gap is
untouched); research methods return raw camelCase dicts, not typed models; and
**the Firecrawl server is AGPL-3.0 while the SDK is MIT** `[VERIFIED]` — calling
the hosted API is unencumbered, self-hosting is a licensing decision that should
be recorded explicitly rather than stumbled into.

**Effort: Low to evaluate. Impact: Potentially very high. Cost-efficiency:
Unknown — must be priced into `EULEN_UNIT_ECONOMICS.md`.** Recommend
**test experimentally, urgently**, bilingually, against Elicit on the same query set.

### 4. Deep Research needs a stop condition, and crawl4ai has one that costs zero tokens. `[VERIFIED]` algorithm, `[INFERRED]` fit

`StatisticalStrategy.calculate_confidence` = `0.4·coverage + 0.3·consistency +
0.3·saturation`, where coverage is `sqrt` of a df/tf-weighted term score,
consistency is mean pairwise Jaccard over document term sets, and saturation is
`1 − recent_new_term_rate / initial_new_term_rate`. Default
`confidence_threshold = 0.7`. **No LLM, no embeddings.**

The naive alternative — asking the model "do we have enough yet?" after every
batch — is exactly the pattern Eulen's economic discipline exists to prevent, and
it scales linearly with crawl depth. The weights are unvalidated defaults, and
the lexical coverage term is a known weakness for Arabic morphology
`[SPECULATIVE]` — calibrate against Eulen's own corpora, in both languages.

**Effort: Medium (port small, calibration real). Impact: High — core algorithm of
a flagship tier-gated feature. Cost-efficiency: Excellent.** Recommend
**test experimentally, then adapt as an idea** (port ~120 lines, do not vendor 1,922).

### 5. "Configuration is not availability" — the honesty discipline generalizes from capability to grounding. `[INFERRED]`

Agent-Reach's most valuable contribution is not code. Its `Channel` contract
insists that `shutil.which()` is not proof of health; that `active_backend: null`
means *"deliberately not probed"*, **not** *"unavailable"*; that a configured Exa
server *"不能仅凭配置宣称可用"* — cannot be claimed available on the strength of
configuration alone; and that four distinct states (`ok`/`warn`/`off`/`error`)
deserve four distinct messages.

`EULEN_UX_BLUEPRINT.md` §6.2 calls citation and grounding *"the single most
load-bearing pattern in the whole product"* and forbids answering ungrounded
while *"looking equally confident either way."* Agent-Reach applies that same
principle one layer down, to capability. Eulen's retrieval layer needs it there:
when the university+major silo returns nothing, *no such silo exists* /
*silo exists but is empty* / *silo has content but nothing matched* /
*retrieval service errored* are four different truths, and collapsing them into
"I couldn't find anything" is the §6.2 failure mode relocated to a layer nobody
is currently watching. The same applies when Elicit is unreachable mid-Deep-Research.

Companion, cheap, and non-obvious: Agent-Reach routes every tool exception
through `scrub_url_credentials(e)` before it reaches the model — worth adopting
wholesale, given that Eulen's conversations are retained **indefinitely**.

**Effort: Low-Medium (a design decision plus plumbing). Impact: High — it
protects the blueprint's own most-load-bearing pattern. Cost-efficiency:
Excellent — zero tokens.** Recommend **adapt as an idea.**

---

## Appendix A — Recommendation index

| Item | Source | License | Action | Effort | Impact |
|---|---|---|---|---|---|
| `_sanitize_for_ai` hidden-content stripping | Scrapling `core/shell.py` | BSD-3 | **Integrate** | Very low | High |
| `normalize_public_http_url` SSRF guard (+ IP re-check) | Agent-Reach `utils/url.py` | MIT | **Integrate** | Low | High |
| Anti-bot block detection (3 tiers) | crawl4ai `antibot_detector.py` | Apache-2.0 | **Integrate** | Very low | High |
| `trafilatura.extract` as primary HTML→text | trafilatura 2.2.0 | Apache-2.0 | **Integrate** | Very low | High |
| `curl-cffi` as default fetch tier | curl-cffi 0.16.0 | MIT | **Integrate** | Low | Medium-High |
| `AutoThrottle` + `Retry-After` parsing | Scrapling `spiders/throttle.py` | BSD-3 | **Integrate** | Very low | Medium-High |
| `scrub_url_credentials` on tool errors | Agent-Reach `utils/text.py` | MIT | **Integrate** | Very low | Medium |
| `firecrawl.read_paper` / `search_papers` | firecrawl-py 4.37.0 | MIT (SDK) | **Test experimentally** | Low | Potentially very high |
| `StatisticalStrategy` stop condition | crawl4ai `adaptive_crawler.py` | Apache-2.0 | **Test → adapt** | Medium | High |
| `BM25ContentFilter` query-aware pruning | crawl4ai `content_filter_strategy.py` | Apache-2.0 | **Test experimentally** | Low | Medium-High |
| Search provider choice (Exa/Tavily/ddgs), **bilingual** eval | — | mixed | **Test experimentally** | Low | Medium-High |
| Arabic scanned-textbook OCR (docling/marker/Surya) | — | MIT / Apache-2.0 | **Test experimentally** | Medium-High | High |
| Four-state capability/grounding honesty vocabulary | Agent-Reach `channels/base.py` | MIT | **Adapt as idea** | Low-Medium | High |
| Adaptive element relocation for recurring monitoring | Scrapling `parser.py` | BSD-3 | **Test experimentally** | Low-Medium | Medium |
| Shared cross-user scrape cache (fingerprint + atomic write) | Scrapling `spiders/cache.py` | BSD-3 | **Adapt as idea** | Medium | High |
| Scheduler snapshot/restore for resumable runs | Scrapling `spiders/scheduler.py` | BSD-3 | **Adapt as idea** | Medium | Medium |
| Skill split: thin router + fat lazy references | Agent-Reach `skill/` | MIT | **Retain as reference** | — | Medium |
| Crawlee as full crawling framework | crawlee 1.9.2 | Apache-2.0 | **Retain; re-evaluate at scale** | Med-High | High (later) |
| Cloudflare/Turnstile solving | Scrapling `_stealth.py` | BSD-3 | **Retain as reference** | — | `[OPEN]`-contingent |
| `browser-use` LLM-driven browsing | browser-use 0.13.8 | MIT | **Retain as reference** | — | Low for MVP |

## Appendix B — Open items this report touches but does **not** resolve

1. **Arabic academic source gap.** Scrapling (§1.7) and Arabic OCR (§3.7) are
   *relevant* to it. Firecrawl's paper index (§3.4) explicitly does **not** cover
   Arabic. Nothing here closes the gap, and the ToS/legal question of scraping
   Arabic academic hosts without an API is a founder decision compounding an
   already-unreviewed exposure.
2. **Textbook copyright exposure.** §3.7 discusses OCR tooling for scanned
   textbooks purely as an engineering-quality question. No legal position is
   offered or implied.
3. **Provider/model pairing permanence.** Untouched by this report.
4. **Context-window ceiling (128K–200K).** §3.3(c) and §3.2 argue that extraction
   quality changes how much of the budget web content consumes. That is an
   argument about *allocation*, not about the ceiling itself, which remains open.
5. **Attachment-type allowlist.** `firecrawl.parse()` (§3.4) accepts
   `html`/`pdf`/`docx` bytes and is noted as a *capability* data point for the
   allowlist's two-part test. It does not enumerate the list.
6. **Firecrawl AGPL-3.0 (server) vs MIT (SDK)** — newly surfaced here. Calling
   the hosted API is unencumbered; self-hosting is a licensing decision that
   should be recorded explicitly.
