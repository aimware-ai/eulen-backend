# Scrapling evaluation

| Item | Value |
|---|---|
| Source | https://github.com/D4Vinci/Scrapling |
| Source commit | `7a684934907a8c7feaafe9ff1ccfd9d45cc26faf` (2026-10-11, `v0.4.15-24-g7a68493`, package version 0.4.15) |
| Source licence | BSD 3-Clause (`LICENSE`, © 2024 Karim Shoair); permissive, same class as the register in `EULEN_BACKEND_ARCHITECTURE.md` §28 |
| Our commit | `origin/main` `6e97525fdd88f49730d69082d7fad23a363eec60` |
| Evaluated | 2026-10-15 |
| Runtime used for every measurement | Python 3.13.16; versions from `uv.lock`: lxml 6.1.2 (libxml2 2.14.6), curl-cffi 0.16.2 (libcurl 8.21.0-IMPERSONATE), playwright 1.62.0, trafilatura 2.2.0, tinycss2 1.5.1, httpx2 2.12.0, htmldate 1.10.0; Chromium 141.0.7390.37 (build 1194) driven over CDP; Linux 6.18.44, 4 CPUs |
| Scrapling environment | Python 3.13.16 virtual environment; `scrapling[fetchers,rag]` plus `mcp` 2.3.0, `scrapy`, `IPython`; lxml, curl-cffi, playwright, tld, anyio, orjson, click, beautifulsoup4, httpx, pytest pinned to our lock; resolved by uv: patchright 1.64.1, browserforge 1.2.4, msgspec 0.22.0, protego 0.7.0, w3lib 2.5.0, cssselect 1.6.0, markdownify 1.2.3 |
| Network | Outbound HTTPS to hosts outside the session allowlist is refused (`CONNECT` answered 403). Every fetch probe ran against a local server. |
| Prior record | `docs/evaluations/diligence/GROUP2_SCRAPLING_AGENTREACH.md` (v0.4.14, 2026-08-20) and `EULEN_REPO_RESEARCH_SYNTHESIS.md` rows 18 and 53 |

Source permalink base used below: `https://github.com/D4Vinci/Scrapling/blob/7a684934907a8c7feaafe9ff1ccfd9d45cc26faf/`.

Adoption types used: **idea, written natively** (the idea is stated and realised in our codebase in our conventions; no Scrapling code or package enters); **package as is**; **deep engineering**. No finding is a package adoption and none is deep engineering.

---

## 1. Findings

Five findings. Each was proven by executed output against our code at the commit above. F3, F4 and F5 concern rung 3 of the fetch ladder, which is dormant in every deployment (`browser_cdp_url` defaults to `None`, `config/base.py:1177`; `eulen/knowledge/external/fetch.py:20-21`; `EULEN_BACKEND_ARCHITECTURE.md:1039`); the measured share of pages rung 3 could rescue is 2 of 282 (`EULEN_BACKEND_ARCHITECTURE.md:3271`, item (h)). Their measured effect applies when that rung is configured.

### F1. Cap the decoded size of a response body

- **Useful and where in the source.** `scrapling/spiders/templates/_utils.py:10-11` defines a 64 MiB output ceiling commented "defends against gzip bombs"; `:14-24` decompresses incrementally in 8,192-byte reads and raises `OSError` the moment the output passes the ceiling; called from `scrapling/spiders/templates/feed.py:52,124` and `scrapling/spiders/templates/sitemap.py:111`. URL: `…/scrapling/spiders/templates/_utils.py#L10-L24`. The source applies the ceiling to a gzip body it already holds (application layer). Its HTTP path (`scrapling/engines/static.py:257,476`, `session.request`, not streamed) carries no byte ceiling; that path was not executed against a bomb.
- **Why.** `fetch.py:479-485` states that streaming makes `max_bytes` "a bound on what is allocated". For a `Content-Encoding` body the allocation is the decoded size, and the loop at `fetch.py:519-532` bounds only what the loop keeps.
- **How.** Realised by bounding the bytes libcurl decodes rather than the bytes the loop keeps. libcurl's maximum-file-size option (`CurlOpt.MAXFILESIZE_LARGE`) counted decoded bytes in the measurement below: the transfer aborted at the ceiling with curl error 63.
- **Proof (executed, target).** A local server answered with a 1,943,931-byte body, `Content-Encoding: gzip`, decoding to 2,000,000,000 bytes. `ImpersonatingFetcher.fetch` (policy `max_bytes` 5,000,000, address pinned to 127.0.0.1) returned a 5,000,000-character body after 16.81 s; process maximum RSS grew 1,926 MB. Mechanism: curl-cffi builds the stream queue with no bound (`curl_cffi/requests/utils.py:994` `q = queue_class()`, `session.py:1446` passes `asyncio.Queue`), so the transfer runs to completion after the loop stops reading. Idea check outside the repository, same session options, one fresh process per variant: unchanged → RSS +1,907 MB, 15.4 s; `Accept-Encoding: identity` sent → RSS +1,907 MB, 15.2 s (the server ignored it); `MAXFILESIZE_LARGE`=5,000,000 → 4,996,348 bytes read, then curl error 63 "Would have exceeded max file size", RSS +3 MB, 0.0 s. `fetch.py` sets neither a maximum file size nor an `Accept-Encoding` option. Error-path fact: `_rung_one` (`fetch.py:869-889`) converts any exception into a synthetic status 503 with an empty body, and 503 is an escalation signal (`antibot.py:55`, `fetch.needs_escalation`).
- **References.** `fetch.py:479-485`, `fetch.py:486-534`, `fetch.py:869-889`, `antibot.py:55`; `curl_cffi/requests/utils.py:994`; `curl_cffi/requests/session.py:1446`.
- **Exact target point.** `eulen/knowledge/external/fetch.py:486-534` (`ImpersonatingFetcher.fetch`: `curl_options` 487-499, `session.stream` 504-514, read loop 519-532). PDF bodies use the larger cap `FetchPolicy.pdf_max_bytes` (`fetch.py:213`).
- **Adoption type.** Idea, written natively.

### F2. Remove characters outside the XML 1.0 `Char` production before an XML-backed writer

- **Useful and where in the source.** `scrapling/spiders/result.py:17-18` defines `_XML_FORBIDDEN_CHARS` (every character other than U+0009, U+000A, U+000D, U+0020–U+D7FF, U+E000–U+FFFD, U+10000–U+10FFFF) and `:108-109` applies it to element text and attribute values before `ElementTree.write` (`:117`). `scrapling/core/shell.py:83` defines `_CONTROL_CHARS_PATTERN` (U+0000–U+0008, U+000B, U+000C, U+000E–U+001F), applied at `:616,618` and `scrapling/core/ai.py:145`. `CHANGELOG.md:177` records the failure it fixed: "All strings must be XML compatible" on pages containing control characters (issue #366, PR #368). URL: `…/scrapling/spiders/result.py#L17-L18`.
- **Why.** Text containing these characters makes the XML writers behind our DOCX and XLSX exports raise, so the export job fails for that document.
- **How.** Realised by filtering each string with the `Char` production before it reaches `python-docx` or `openpyxl`, at the one acceptance point (`writer_content.validate`) or at each renderer's text sinks.
- **Proof (executed, target).** For each of NUL, U+0001, U+0008, U+000B, U+000C, U+001B, U+001F, U+FFFE, U+FFFF placed inside `Run.text`, `HeadingBlock.text` and `SheetCell.value`, and passed as the export title: the `writer_content` models accepted all nine in the three fields (they bound length only; a lone surrogate alone is refused by pydantic). `render_doc_docx` raised `ValueError` "All strings must be XML compatible: Unicode or ASCII, no NULL bytes or control characters" for the run, the heading and the title in 9 of 9. `render_sheet_xlsx` raised in 9 of 9 (`openpyxl` `IllegalCharacterError` for the seven C0 characters, `ValueError` for U+FFFE and U+FFFF). `render_sheet_csv` raised in 0 of 9. `render_slides_pptx` raised for U+FFFE and U+FFFF (2 of 2) in title, bullet and notes and accepted the seven C0 characters (7 of 7). Tab and line feed were accepted everywhere. Idea check: with characters outside the `Char` production removed from the same strings, DOCX and XLSX rendering succeeded for all ten inputs. Entry facts: `eulen/knowledge/ingestion/sniff.py:61-75` admits form feed and vertical tab in uploaded text files and tolerates stray control characters (`\x1a`, `\x7f`) up to a ratio; whether such characters reach an exported document was not traced (see ledger).
- **References.** `eulen/workspace/writer_content.py:52-60,121-125,178-197`; `eulen/workspace/jobs.py:463,541,548`; `eulen/knowledge/ingestion/sniff.py:61-75`.
- **Exact target point.** `eulen/workspace/export/docx_export.py:65,71,89,96,118`; `eulen/workspace/export/xlsx_export.py:25,30`; `eulen/workspace/export/pptx_export.py:68,93,150-153` (U+FFFE and U+FFFF only); or the single acceptance point `eulen/workspace/writer_content.py:178-197` (`validate`).
- **Adoption type.** Idea, written natively.

### F3. Describe the page by the last main-frame document response (rung 3)

- **Useful and where in the source.** `scrapling/engines/_browsers/_base.py:157-180` (sync) and `:357-380` (async), `_create_response_handler`: a `response` listener records every response whose resource type is `document`, that is a navigation request, and whose frame is the main frame; the last one recorded is passed to the response builder (`_controllers.py:153,187,342,373-376`; `toolbelt/convertor.py:114,262` fall back to the first response only when none was recorded). URL: `…/scrapling/engines/_browsers/_base.py#L357-L380`.
- **Why.** `fetch.py:430-431` takes status and headers from the `goto()` response, which describes the first document. A page that navigates after DOMContentLoaded is read by `page.content()` from its last document.
- **How.** Realised by registering a `response` listener on the page before `goto()`, keeping the last main-frame document response, and building `RawResponse.status` and `headers` from it.
- **Proof (executed, target, Playwright 1.62.0 over CDP, Chromium 141).** A page that navigates (by `<meta http-equiv="refresh" content="0;url=…">` and, separately, by a head script calling `location.replace`) to a URL answering 404 with a 688-character apology page: the `goto()` response status was 200; the last main-frame document response status was 404; the content read was the 404 page (688 characters). Through `boundary.extract`: a `RawResponse` with status 200 and that body produced a document of 617 characters; the same body with status 404 produced `None` (`boundary.disposition` → `GONE`, `boundary.py:263-264`).
- **References.** `fetch.py:417-431`, `fetch.py:445-452`, `boundary.py:69-80` (an error page with a paragraph of apology was extracted, cached and shared until 2026-10-10), `boundary.py:248-277`, `EULEN_BACKEND_ARCHITECTURE.md:3248` (§32.80).
- **Exact target point.** `eulen/knowledge/external/fetch.py:417-431` (`BrowserFetcher.fetch`: `page.goto` 417, `status`/`headers` 430-431), feeding `RawResponse` at 445-452.
- **Adoption type.** Idea, written natively.

### F4. Re-read `page.content()` while the page is navigating (rung 3)

- **Useful and where in the source.** `scrapling/engines/toolbelt/convertor.py:200-212` (sync) and `:215-227` (async): up to 20 attempts, 500 ms apart, on a Playwright or Patchright `Error`; used at `:125` and `:273`. URL: `…/scrapling/engines/toolbelt/convertor.py#L215-L227`.
- **Why.** `Page.content` raises while a navigation is in flight; `fetch.py:426` calls it once, and any exception becomes `BrowserSessionError` (`fetch.py:433-434`), a billed session whose result the ladder discards (`fetch.py:766-773`).
- **How.** Realised by catching the Playwright `Error` around the single read and repeating it every 500 ms inside the session's time budget.
- **Proof (executed, target).** Five runs per page through `BrowserFetcher.fetch` (resolver injected, name mapped to a local server): plain page → 5 of 5 returned the page (1,086 characters); head script `location.replace('/final')` → 5 of 5 returned the final page (2,113 characters); `<meta http-equiv="refresh" content="0;url=/final">` → 5 of 5 raised `BrowserSessionError` caused by "Page.content: Unable to retrieve content because the page is navigating and changing the content". Idea check, same page and browser: one read → final page reached 0 of 5; reads repeated every 500 ms → final page reached 5 of 5, each on the second attempt. Budget facts: `billed_minutes` bills whole minutes with a one-minute minimum (`eulen/accounts/pricing/bounds.py:83-88`); `browser_bound` is `billed_minutes(3 × timeout)` = 1 minute at the default 20 s (`fetch.py:688-691`); 20 attempts add up to 10 s.
- **References.** `fetch.py:406-436`, `fetch.py:688-691`, `bounds.py:83-88`.
- **Exact target point.** `eulen/knowledge/external/fetch.py:426` (`html = await page.content()`, inside the `try` at 406-434).
- **Adoption type.** Idea, written natively.

### F5. Wait for `load`, then a bounded network-idle wait whose timeout is swallowed (rung 3)

- **Useful and where in the source.** `scrapling/engines/_browsers/_base.py:342-354` (async; sync at `:142-154`): `_wait_for_page_stability` waits for the `load` state, optionally `domcontentloaded`, optionally `networkidle`; `_wait_for_networkidle` catches every exception, timeout included, so a page that never goes quiet is read after the wait expires. The option is opt-in in the source (`network_idle: bool = False`, `load_dom: bool = True`, `scrapling/engines/_browsers/_validators.py:65-66`). URL: `…/scrapling/engines/_browsers/_base.py#L342-L354`.
- **Why.** `fetch.py:420-424` waits for `domcontentloaded` only, on the stated ground that waiting for quiet "waits on analytics beacons and long-poll connections that never fall quiet". A page that renders from a request issued during parsing is read before it renders.
- **How.** Realised by waiting for `load` after `goto`, then for `networkidle` with a cap whose timeout is discarded, then reading the content; the cost of a never-quiet page is the cap in time.
- **Proof (executed, target).** A page whose script requests `/api/article` (server delay 0.4 s) and inserts the article into the DOM; three runs each. `BrowserFetcher.fetch`: article absent 3 of 3 (1 billed minute each). `load` only: article absent 3 of 3 (0.05 s). `load` plus `networkidle` capped at 8 s, timeout swallowed: article present 3 of 3 at 0.94–0.95 s. The same page plus a request that never completes (30 s long poll): `BrowserFetcher.fetch` article absent 3 of 3; `load` plus capped `networkidle`: article present 3 of 3 at 8.04–8.06 s, `billed_minutes(8.06)` = 1 (`bounds.py:83-88`).
- **References.** `fetch.py:417-426`, `fetch.py:688-691`, `bounds.py:83-88`.
- **Exact target point.** `eulen/knowledge/external/fetch.py:417-426` (`page.goto(..., wait_until="domcontentloaded")` 417-425, comment 420-423, `page.content()` 426).
- **Adoption type.** Idea, written natively.

---

## 2. Rejected

Each entry: what was dropped, where in the source, proof of rejection. Entries that conflict with a `[DECIDED]` item or would close an `[OPEN]` one state the conflict. Rejection bases are executed output (X), a traced code path (T), or a recorded repository measurement (M).

### R1. Hidden-content sanitiser (`Convertor._sanitize_for_ai`)
- **Source.** `scrapling/core/shell.py:70-83` (`_HIDDEN_XPATH`, `_ZWC_PATTERN`, `_CONTROL_CHARS_PATTERN`), `:599-620`; `scrapling/engines/toolbelt/custom.py:88-102`. The prior record's verdict for this unit is "integrate directly as code" (`doc/repo-research/GROUP2_SCRAPLING_AGENTREACH.md` §1.4).
- **Proof (X).** 17 constructed pages run through `Convertor._sanitize_for_ai` and through `eulen/knowledge/external/sanitize.py`. Scrapling removed visible content in 5 of 17 (wrappers styled `min-width:0`, `opacity:0.9`, `font-size:0.9em`, `height:0;overflow:visible`; Persian ZWNJ and Arabic RLM stripped from visible text) and left 7 injections in place (`hidden` attribute, `left:-9999px`, `font-size:1px`, `color:transparent`, `scale(0)`, bidi override U+202E, Unicode tag characters U+E0041). `sanitize.py`: 0 visible-content losses, 0 injections left (17 of 17 correct).
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:2124-2126` (§22.1, `[DECIDED]`: English and MSA are equal); `sanitize.py:83-93` records why ZWNJ, ZWJ and the directional marks are kept.

### R2. `AutoThrottle` and `parse_retry_after`
- **Source.** `scrapling/spiders/throttle.py:10-101`; `scrapling/spiders/engine.py` (use at the request path).
- **Proof (X).** `Retry-After` parsing compared on 11 inputs: identical on 6; different on 5 (`0`, `-5`, two past dates, `1.5`). Scrapling returns 0.0 for `0`, `-5` and the past dates, where `throttle.retry_after_delay` returns `None` and the configured penalty applies (`throttle.py:137-165`); the one positive delay Scrapling yields that ours does not is for `1.5`, outside the header's delay-seconds grammar (RFC 9110 §10.2.3: digits only). Latency-proportional delay (`AutoThrottle.record`) has no measurement here, and `eulen/knowledge/external/throttle.py:27-31` states the adaptation is a cooldown rather than a shrinking rate.
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:3028-3035` (§32.61, per-host limit 60/min as a token bucket with burst 6, `Retry-After` obeyed).

### R3. `robots.txt` handling (`RobotsTxtManager`, `robots_txt_obey`, crawl-delay and request-rate floors)
- **Source.** `scrapling/spiders/robotstxt.py:1-77`; `scrapling/spiders/engine.py:48-55,106-132,187-193,334-349`; `scrapling/spiders/spider.py:76`; `scrapling/spiders/templates/sitemap.py` (robots sitemap discovery).
- **Proof (T).** `fetch.py`, `guard.py:41-43` and `throttle.py:3-8` state `robots.txt` is not consulted.
- **Conflict.** `[DECIDED]` founder decision 2026-08-21: `EULEN_BACKEND_ARCHITECTURE.md:2095` (§21.4) and `:3028-3029` (§32.61).

### R4. Cloudflare solver, patchright stealth browser, challenge detection used to solve
- **Source.** `scrapling/engines/_browsers/_stealth.py:19,108-194,393-481` (`_cloudflare_solver`, `__CF_PATTERN__`); `scrapling/engines/_browsers/_base.py:582-620` (`_detect_cloudflare`, `_challenge_cleared`); `solve_cloudflare` in `_validators.py`; patchright dependency (`pyproject.toml`, `[fetchers]`).
- **Proof (T).** `fetch.py:58-64` records "a challenge is never solved" and that climbing at a locked door "would be detection evasion wearing a retrieval architecture"; `antibot.py` is a detector that stops, not a solver. `_cloudflare_solver` is marked `# pragma: no cover` in the source (`_stealth.py:108,393`) and was not executed (needs a live challenge).
- **Conflict.** The in-code rule at `fetch.py:58-64` (cited to §21.4). Reaching subscription Arabic indexes by this route would close `EULEN_BACKEND_ARCHITECTURE.md` §33.2 item 3 ("Narrowed, not closed"; closes by "a licensing conversation") in code, which `CLAUDE.md` §8.2 prohibits.

### R5. Browser-fingerprint headers, Google referer, `stealthy_headers`
- **Source.** `scrapling/engines/toolbelt/fingerprints.py:66-93`; `scrapling/engines/static.py:168-191` (`_headers_job`); `scrapling/engines/_browsers/_config_tools.py`.
- **Proof (T).** Our fetch presents an honest `User-Agent` naming Eulen with a contact URL and `From` (`throttle.py:284-293`, `fetch.py:122-134`); the TLS fingerprint is already impersonated by curl-cffi (`IMPERSONATION_PROFILE`, `fetch.py:122`).
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:3029` (§32.61 decision: identification stands) and the table row at `:2101` ("Honest identification").

### R6. Proxy rotation, proxy arguments, DNS-over-HTTPS
- **Source.** `scrapling/engines/toolbelt/proxy_rotation.py:1-104`; `scrapling/engines/static.py:72-96`; `dns_over_https` in `_validators.py` and `_base.py`.
- **Proof (T, X).** Rung 1 sets `CurlOpt.PROXY=""` and `NOPROXY="*"` so the validated address pin is the connection (`fetch.py:497-499`, measured there: `trust_env=False` alone still connected through a proxy).
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:2087` (§21.4 SSRF row: "rung 1 uses no proxy whatever the environment says").

### R7. Adaptive element relocation (`Selector.relocate`, `css(adaptive=True)`, `SQLiteStorageSystem`, `find_similar`)
- **Source.** `scrapling/parser.py:530-577,822-894,896-929,1030-1089`; `scrapling/core/storage.py:14-155`; `scrapling/core/utils/_utils.py:76-115`.
- **Proof (X).** On a saved element renamed from `section.notice-board` to `div.bulletin-x7`: plain selector 0 hits; relocation recovered 1 element in 0.9 ms on a small page and in 5,567.9 ms on a page with 5,000 unrelated nodes (a `SequenceMatcher` call per node, `parser.py:553-558`). Storage is a local SQLite file keyed by registrable domain (`storage.py:24-38,74-155`).
- **Proof (T).** Monitoring stores no element or region: `agent/monitoring.py:21-33,230-241` compares `ExtractedDocument.content_hash` of the whole extracted text against `scheduled_tasks.monitoring_fingerprint`.
- **Conflict.** `EULEN_BACKEND_ARCHITECTURE.md:1396-1405` (§14.3: "Eulen's version is the content fingerprint on the task row").

### R8. Crawl framework (`Spider`, `CrawlerEngine`, `SessionManager`, `LinkExtractor`, `CrawlSpider`)
- **Source.** `scrapling/spiders/spider.py`, `engine.py`, `session.py`, `links.py`, `templates/crawler.py`.
- **Proof (T).** Eulen fetches one URL the router or model chose per call through `FetchLadder.fetch` (`fetch.py:650-679`); no URL frontier, no link following (`include_links=False`, `boundary.py:555`). No consumer exists.

### R9. MCP server (`ScraplingMCPServer`)
- **Source.** `scrapling/core/ai.py:182-1239`; `server.json`.
- **Proof (T).** Zero occurrences of `mcp` in `eulen/`, `config/`, `tools/` and in `EULEN_BACKEND_ARCHITECTURE.md`; elsewhere in the repository MCP appears only in research and competitor documents (`README.md:819`, `EULEN_COMPETITIVE_LANDSCAPE.md:36`, `doc/`). The server exposes browser, stealth and Cloudflare tools (R4, R5).

### R10. Markdown conversion (`Response.markdown`, `Convertor._extract_content`, `markdownify`, `SiteToMarkdownSpider`)
- **Source.** `scrapling/engines/toolbelt/custom.py:88-102`; `scrapling/core/shell.py:584-660`; `scrapling/spiders/templates/site_to_markdown.py`.
- **Proof (T, M).** The pipeline's output is plain text (`output_format="txt"`, `boundary.py:556`) after `trafilatura`; Scrapling's extraction has no boilerplate scoring. Over the same 282 pages `trafilatura` read 257 documents (84.3% prose recall) against readability-lxml 239, jusText 234, Goose3 231 (`EULEN_BACKEND_ARCHITECTURE.md:3271`, item (d)).

### R11. Parser layer and `huge_tree=True` parsing (`Selector`, `TextHandler`, `AttributesHandler`, CSS-to-XPath translator)
- **Source.** `scrapling/parser.py:93-170` (`huge_tree` default), `core/custom_types.py`, `core/translator.py`, `core/mixins.py`.
- **Proof (X).** Ten page depths (0–1,000 nested `div`) through `sanitize.sanitize` and `boundary.extract`: documents for depths 0–250; `None` for depths 254–1,000. lxml with `HTMLParser(huge_tree=True)` kept the text at every depth tested (200–1,000), but `trafilatura.extract` on that sanitised markup returned 0 characters at depths 300 and 1,000 (and on the raw page), so enabling `huge_tree` in `sanitize.py` recovers no document. Parser cost: `sanitize.sanitize` 6.6 ms, `trafilatura.extract` 130.6 ms, `boundary.extract` 729.5 ms on a 370,623-byte page (median of 7).

### R12. Charset handling in `Response` construction
- **Source.** `scrapling/engines/toolbelt/convertor.py:14,303-326`; `scrapling/engines/static.py` (curl-cffi `response.encoding`).
- **Proof (X).** Arabic page encoded in windows-1256: charset in header → Scrapling 0 replacement characters, ours 0; charset only in `<meta>` → Scrapling 207 U+FFFD, ours 0; no declaration → Scrapling 207, ours 0 (`eulen/knowledge/external/decode.py`).

### R13. `follow_redirects="safe"`
- **Source.** `scrapling/engines/static.py:82`; `scrapling/core/shell.py:298`; `CHANGELOG.md:378`.
- **Proof (T).** The mode is curl-cffi's own (`curl_cffi/requests/session.py:517-518`, `requests/utils.py:823`); rung 1 follows redirects by hand, re-validating and re-pinning every hop (`fetch.py:662-679`, `guard.py:427-467`).

### R14. Request and browser-session retries; block-and-retry status set
- **Source.** `scrapling/engines/static.py:224-280`; `_controllers.py:199-207,388-396`; `_stealth.py:298-306,586-594`; `scrapling/spiders/spider.py:16` (`BLOCKED_CODES` includes 444, 500, 502, 504).
- **Proof (M).** Retrying a transport failure before escalating: 0 of 22 failed fetches succeeded on an immediate retry (`EULEN_BACKEND_ARCHITECTURE.md:3271`, item (a)). Statuses 500/502/504 are `FAILED` dispositions, not blocks (`boundary.py:263-267`).

### R15. Ad/tracker domain list and `disable_resources` set
- **Source.** `scrapling/engines/toolbelt/ad_domains.py` (3,528 entries, Peter Lowe's list), `scrapling/engines/constants.py:2-13` (`EXTRA_RESOURCES`), `toolbelt/navigation.py:22-95`.
- **Proof (X, T).** Rung 3 bills whole minutes with a one-minute minimum: `billed_minutes(1)`, `(20)`, `(60)` = 1; `(60.01)` = 2; `browser_bound` = 1 at the default timeout; fewer requests per page cannot change a one-minute bill. Four of the ten names in `EXTRA_RESOURCES` (`beacon`, `object`, `imageset`, `csp_report`) are not Playwright 1.62.0 resource types (documented set: `document, stylesheet, image, media, font, script, texttrack, xhr, fetch, eventsource, websocket, manifest, other`). Our guard already refuses `image, media, font, websocket, eventsource` (`fetch.py:260-265`).

### R16. Strip NUL before parsing
- **Source.** `scrapling/parser.py:148,150`.
- **Proof (X).** A NUL in a page body becomes one U+FFFD in the extracted text (`…AAA�BBB…`); effect limited to one replacement character per NUL. No other effect found; prevalence not measurable here.

### R17. URL canonicalisation for deduplication (`w3lib.canonicalize_url`)
- **Source.** `scrapling/spiders/request.py:103`, `scrapling/spiders/links.py:255,279`.
- **Proof (T).** `guard.normalise_url` keeps the query string exactly as it arrived because reordering "would silently fetch a different page than the one the router chose" (`guard.py:480-491`); no cache-miss rate caused by query order is recorded.

### R18. Compiled-regex removal of invisible characters
- **Source.** `scrapling/core/shell.py:82-83,616,618`.
- **Proof (X).** A single compiled character class over the 482 code points `sanitize._is_removable` removes, output identical to `strip_invisible_characters`: 256.1 ms against 107.8 ms for 342,000 English characters; 145.3 ms against 138.0 ms for 286,000 Arabic characters (median of 7).

### R19. Page pool and tab reuse across requests
- **Source.** `scrapling/engines/_browsers/_page.py:1-108`; `_base.py:109,190,293,390`; `CHANGELOG.md:14-18`.
- **Proof (T).** Rung 3 opens a connection and a context per fetch and closes both because a long-lived session "would share cookies and storage between two students' fetches" (`fetch.py:390-394`).

### R20. `page_action`, `page_setup`, `wait_selector`, `capture_xhr`, `init_script`
- **Source.** `scrapling/engines/_browsers/_controllers.py:155-180,344-369`, `_validators.py`.
- **Proof (T).** Rung 3 "does not click, fill or paginate" (`fetch.py:16-21`; `EULEN_BACKEND_ARCHITECTURE.md:2909-2914`, §32.43 decision: no LLM-driven browsing).

### R21. Tooling: CLI, interactive shell, curl-command parser, Scrapy integration, agent skill, documentation site, CI, Docker image
- **Source.** `scrapling/cli.py`, `core/shell.py:99-333,385-570`, `core/_shell_signatures.py`, `integrations/scrapy.py`, `agent-skill/`, `docs/`, `.github/`, `Dockerfile`, `.bandit.yml`, `ruff.toml`, `.pre-commit-config.yaml`.
- **Proof (T).** No Scrapy use, no interactive shell, no curl-command ingestion in the repository; the agent skill is written for coding agents, not for Eulen's runtime Skills (§15).

### R22. Benchmark and README performance claims
- **Source.** `benchmarks.py:1-146`, `README.md` benchmark section.
- **Proof (X).** First section of `benchmarks.py` run with 20 repeats instead of 100 on lxml 6.1.2, selectolax 0.4.13 (selectolax 1.0.0 removes the backend the script imports and raises `ImportError` on import): Parsel 3.7 ms, Scrapling 3.72 ms, raw lxml 5.75 ms, PyQuery 30.31 ms, selectolax 299.21 ms (80.4× Scrapling), BS4+lxml 2,120.61 ms, MechanicalSoup 2,121.57 ms, BS4+html5lib 5,060.5 ms. Order identical to the README's except Parsel/Scrapling (3.7 against 3.72 ms) and BS4+lxml/MechanicalSoup (2,120.61 against 2,121.57 ms); absolute figures differ (README: Scrapling 1.99 ms, selectolax 197.02 ms). Against `boundary.extract` at 729.5 ms on a 370,623-byte page (R11) parser choice is not a measurable share. The second section (element similarity versus AutoScraper) downloads `books.toscrape.com` and was not run.

### R23. Response cache, crawl checkpoint, scheduler
- **Source.** `scrapling/spiders/cache.py`, `checkpoint.py` (`pickle`), `scheduler.py`.
- **Proof (T).** The shared content-scoped page cache exists (`eulen/knowledge/external/cache.py:1-47`); Deep Research is "a durable, resumable, cancellable job" (`eulen/agent/deep_research.py:1`).

### R24. Feed, sitemap and Shopify templates
- **Source.** `scrapling/spiders/templates/feed.py`, `sitemap.py`, `shopify.py`.
- **Proof (T).** No feed, sitemap or storefront consumer in `eulen/` (search returned only `boundary.py:197`, which classifies feeds as "not pages").

### R25. Adoption of the `scrapling` package as is
- **Source.** `pyproject.toml`.
- **Proof (T, X).** Licence BSD 3-Clause (compatible). Base install adds `cssselect` and `w3lib` (absent from `uv.lock`) and uses `lxml`, `orjson`, `tld` (present in `uv.lock`; `tld` is the tri-licensed package recorded in `pyproject.toml`); it provides a parser and selectors, which no code path of ours uses. The `[fetchers]` extra adds `patchright` 1.64.1 (a second Playwright driver beside playwright 1.62.0), `browserforge`, `apify-fingerprint-datapoints`, `msgspec`, `protego` (all absent from `uv.lock`) and the code rejected in R3–R6; the `rag` extra adds `markdownify` (absent). Tests: 915 passed (see ledger).

---

## 3. Coverage ledger

Method codes: **RF** read in full, every line viewed. **RD** read with blank lines and docstring parameter lines omitted from the view; all logic lines viewed. **RS** read a stated line subset. **SV** structure or spot validation (listing, hash, counts). **X** executed. **NR** not read line by line; a keyword sweep (12 terms: gzip/decompress/bomb, huge_tree, robots, retry-after, ssrf, prompt injection, network_idle, meta refresh, content-length, control char, charset/encoding, redirect) covered every non-Python text file (103 files). **T** traced code path.

Execution totals (Scrapling at the commit above, Python 3.13.16, our pinned versions): 985 tests collected; 58 deselected by name (browser launch); 927 run: **915 passed, 12 failed**. All 12 failures are in `tests/ai/test_ai_mcp.py` and raise "Executable doesn't exist" for `chromium-1234` (Playwright 1.62.0) or `chromium-1248` (Patchright 1.64.1); the installed browser is build 1194. Behaviour of Scrapling's browser engines was not executed; reads of those files are the only evidence for them (**unverified by execution**).

Unverified, stated once: prevalence in real traffic of every condition measured here (compression bombs, XML-illegal characters in exported text, meta-refresh pages, XHR-rendered pages, nesting depth ≥ 254, NUL bytes), because outbound HTTPS to non-allowlisted hosts is refused; licence of the data in `ad_domains.py` (Peter Lowe's list) and of Scrapling's transitive dependencies other than the ones named; behaviour of Scrapling's own HTTP path against a compression bomb; whether control characters from uploaded text files (`sniff.py:61-75`) reach an exported document; the Cloudflare solver (`# pragma: no cover` in the source, no live challenge available).

Target-side files read in full for exact target points: `eulen/knowledge/external/fetch.py`, `sanitize.py`, `boundary.py`, `antibot.py`, `throttle.py`, `guard.py`, `decode.py`, `scrub.py`, `cache.py`; `eulen/agent/monitoring.py`; `eulen/workspace/export/docx_export.py`, `xlsx_export.py`; `eulen/workspace/writer_content.py` lines 40-200; `eulen/workspace/jobs.py` lines 380-470; `pyproject.toml` lines 1-140; `EULEN_BACKEND_ARCHITECTURE.md` §10.9-§10.11, §14.3, §21.4, §22.1, §27-§28, §32.43, §32.60-§32.61, §32.80-§32.82, §33.

Probes executed (outside the repository, results above): sanitiser head-to-head (17 cases); nesting-depth sweep; control-character sweep through `sanitize` and `boundary.extract`; compression-bomb fetch and three mitigation variants; rung 3 against a local server for plain, script-redirect, meta-refresh, 404-after-redirect and XHR-rendered pages; export sweep over ten characters × DOCX/XLSX/CSV/PPTX; charset comparison; `Retry-After` comparison; adaptive relocation; regex-versus-loop invisible-character strip; `boundary.extract` cost split; first section of `benchmarks.py`.

### Scrapling files (260 tracked)

| File | Lines | Classification | Method |
|---|---:|---|---|
| `.bandit.yml` | 11 | no target (R21) | RF |
| `.dockerignore` | 110 | no target | NR |
| `.github/FUNDING.yml` | 3 | no target (R21) | NR; keyword sweep only |
| `.github/ISSUE_TEMPLATE/01-bug_report.yml` | 82 | no target (R21) | NR; keyword sweep only |
| `.github/ISSUE_TEMPLATE/02-feature_request.yml` | 19 | no target (R21) | NR; keyword sweep only |
| `.github/ISSUE_TEMPLATE/03-other.yml` | 19 | no target (R21) | NR; keyword sweep only |
| `.github/ISSUE_TEMPLATE/04-docs_issue.yml` | 40 | no target (R21) | NR; keyword sweep only |
| `.github/ISSUE_TEMPLATE/config.yml` | 10 | no target (R21) | NR; keyword sweep only |
| `.github/PULL_REQUEST_TEMPLATE.md` | 51 | no target (R21) | NR; keyword sweep only |
| `.github/workflows/code-quality.yml` | 190 | no target (R21) | RS lines 1-60 |
| `.github/workflows/docker-build.yml` | 103 | no target (R21) | NR; keyword sweep only |
| `.github/workflows/release-and-publish.yml` | 74 | no target (R21) | NR; keyword sweep only |
| `.github/workflows/tests.yml` | 141 | no target (R21) | NR; keyword sweep only |
| `.gitignore` | 112 | no target | NR |
| `.pre-commit-config.yaml` | 20 | no target (R21) | RF |
| `.readthedocs.yaml` | 21 | no target | NR; keyword sweep only |
| `AI_POLICY.md` | 64 | no target | RF |
| `CHANGELOG.md` | 1229 | source of the F2 change record (line 177) | RS lines 1-130; keyword sweep over 1,229 lines |
| `CODE_OF_CONDUCT.md` | 128 | no target | NR; keyword sweep only |
| `CONTRIBUTING.md` | 152 | no target | NR; keyword sweep only |
| `Dockerfile` | 41 | no target (R21) | RF |
| `LICENSE` | 28 | licence check: BSD 3-Clause | RF |
| `MANIFEST.in` | 12 | no target | NR; keyword sweep only |
| `README.md` | 589 | R22 (benchmark claims); sponsors section marketing only | RS lines 60-200; SV heading count 36 and code-fence count 48; keyword sweep |
| `ROADMAP.md` | 14 | no target | RF |
| `agent-skill/README.md` | 25 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill.zip` | 383 | archive of agent-skill/Scrapling-Skill | SV 26 entries, 26 byte-identical to tracked files |
| `agent-skill/Scrapling-Skill/LICENSE.txt` | 28 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/SKILL.md` | 416 | no target (R21) | RS lines 1-60; keyword sweep |
| `agent-skill/Scrapling-Skill/examples/01_fetcher_session.py` | 26 | no target (R21) | NR; example scripts |
| `agent-skill/Scrapling-Skill/examples/02_dynamic_session.py` | 26 | no target (R21) | NR; example scripts |
| `agent-skill/Scrapling-Skill/examples/03_stealthy_session.py` | 26 | no target (R21) | NR; example scripts |
| `agent-skill/Scrapling-Skill/examples/04_spider.py` | 58 | no target (R21) | NR; example scripts |
| `agent-skill/Scrapling-Skill/examples/README.md` | 45 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/building-rag-systems.md` | 104 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/fetching/choosing.md` | 84 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/fetching/dynamic.md` | 359 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/fetching/static.md` | 432 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/fetching/stealthy.md` | 261 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/integrations/scrapy.md` | 57 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/mcp-server.md` | 354 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/migrating_from_beautifulsoup.md` | 86 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/parsing/adaptive.md` | 211 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/parsing/main_classes.md` | 586 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/parsing/selection.md` | 494 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/spiders/advanced.md` | 407 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/spiders/architecture.md` | 94 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/spiders/generic-templates.md` | 255 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/spiders/getting-started.md` | 174 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/spiders/platform-templates.md` | 54 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/spiders/proxy-blocking.md` | 235 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/spiders/requests-responses.md` | 196 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `agent-skill/Scrapling-Skill/references/spiders/sessions.md` | 205 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `benchmarks.py` | 146 | R22 | RF; X first benchmark section run (20 repeats instead of 100) |
| `cleanup.py` | 42 | no target | RF |
| `docs/README_AR.md` | 577 | translation of README.md (R22) | SV heading count 36 and code-fence count 48, equal to README.md |
| `docs/README_CN.md` | 577 | translation of README.md (R22) | SV heading count 36 and code-fence count 48, equal to README.md |
| `docs/README_DE.md` | 577 | translation of README.md (R22) | SV heading count 36 and code-fence count 48, equal to README.md |
| `docs/README_ES.md` | 577 | translation of README.md (R22) | SV heading count 36 and code-fence count 48, equal to README.md |
| `docs/README_FR.md` | 577 | translation of README.md (R22) | SV heading count 36 and code-fence count 48, equal to README.md |
| `docs/README_JP.md` | 577 | translation of README.md (R22) | SV heading count 36 and code-fence count 48, equal to README.md |
| `docs/README_KR.md` | 577 | translation of README.md (R22) | SV heading count 36 and code-fence count 48, equal to README.md |
| `docs/README_PT_BR.md` | 579 | translation of README.md (R22) | SV heading count 36 and code-fence count 48, equal to README.md |
| `docs/README_RU.md` | 579 | translation of README.md (R22) | SV heading count 36 and code-fence count 48, equal to README.md |
| `docs/ai/agent-skill.md` | 37 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/ai/building-rag-systems.md` | 104 | R10 / R7 / R8 context | RF |
| `docs/ai/mcp-server.md` | 469 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/api-reference/custom-types.md` | 26 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/api-reference/fetchers.md` | 63 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/api-reference/mcp-server.md` | 61 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/api-reference/proxy-rotation.md` | 18 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/api-reference/response.md` | 18 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/api-reference/selector.md` | 25 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/api-reference/spiders.md` | 42 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/assets/cover_dark.png` | 493 | documentation asset | SV |
| `docs/assets/cover_dark.svg` | 1 | documentation asset | SV |
| `docs/assets/cover_light.png` | 174 | documentation asset | SV |
| `docs/assets/cover_light.svg` | 1 | documentation asset | SV |
| `docs/assets/favicon.ico` | 308 | documentation asset | SV |
| `docs/assets/logo.png` | 294 | documentation asset | SV |
| `docs/assets/main_cover.png` | 1209 | documentation asset | SV |
| `docs/assets/scrapling_shell_curl.png` | 812 | documentation asset | SV |
| `docs/assets/spider_architecture.png` | 472 | documentation asset | SV |
| `docs/assets/star-history.png` | 447 | documentation asset | SV |
| `docs/benchmarks.md` | 28 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/cli/extract-commands.md` | 371 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/cli/interactive-shell.md` | 234 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/cli/overview.md` | 30 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/development/adaptive_storage_system.md` | 68 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/development/scrapling_custom_types.md` | 22 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/donate.md` | 32 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/fetching/choosing.md` | 92 | R10 / R7 / R8 context | RF |
| `docs/fetching/dynamic.md` | 376 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/fetching/static.md` | 439 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/fetching/stealthy.md` | 355 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/index.md` | 241 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/integrations/scrapy.md` | 59 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/overrides/main.html` | 27 | documentation asset | SV |
| `docs/overview.md` | 342 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/parsing/adaptive.md` | 227 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/parsing/main_classes.md` | 607 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/parsing/selection.md` | 512 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/requirements.txt` | 8 | documentation asset | SV |
| `docs/spiders/advanced.md` | 425 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/spiders/architecture.md` | 103 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/spiders/generic-templates.md` | 256 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/spiders/getting-started.md` | 194 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/spiders/platform-templates.md` | 54 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/spiders/proxy-blocking.md` | 244 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/spiders/requests-responses.md` | 202 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/spiders/sessions.md` | 224 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/stylesheets/extra.css` | 29 | documentation asset | SV |
| `docs/tutorials/migrating_from_beautifulsoup.md` | 94 | documentation of units listed above | NR; keyword sweep (12 terms) |
| `docs/tutorials/replacing_ai.md` | 117 | R10 / R7 / R8 context | RF |
| `images/DataImpulse.png` | 173 | binary asset | SV existence only |
| `images/DataImpulse_Platinum.png` | 123 | binary asset | SV existence only |
| `images/HyperSolutions.png` | 109 | binary asset | SV existence only |
| `images/NodeMaven.jpg` | 30 | binary asset | SV existence only |
| `images/ProxyEmpire.png` | 43 | binary asset | SV existence only |
| `images/SerpApi.png` | 81 | binary asset | SV existence only |
| `images/SwiftProxy.png` | 61 | binary asset | SV existence only |
| `images/TWSC.png` | 39 | binary asset | SV existence only |
| `images/TikHub.jpg` | 34 | binary asset | SV existence only |
| `images/byteful.png` | 51 | binary asset | SV existence only |
| `images/cloro.jpg` | 12 | binary asset | SV existence only |
| `images/decodo.png` | 175 | binary asset | SV existence only |
| `images/evomi.png` | 111 | binary asset | SV existence only |
| `images/lundproxy.png` | 95 | binary asset | SV existence only |
| `images/proxiware.png` | 54 | binary asset | SV existence only |
| `images/proxylane.png` | 38 | binary asset | SV existence only |
| `images/webshare.png` | 186 | binary asset | SV existence only |
| `pyproject.toml` | 133 | R25 (dependency set, licence classifier) | RF |
| `pytest.ini` | 7 | test configuration | RF |
| `ruff.toml` | 24 | no target (R21) | RF |
| `scrapling/__init__.py` | 38 | no target | RF |
| `scrapling/cli.py` | 710 | no target (R21) | RS lines 1-200, 380-395, 540-582, 690-710; remaining click option/decorator blocks listed by grep |
| `scrapling/core/__init__.py` | 0 | empty | RF |
| `scrapling/core/_shell_signatures.py` | 118 | no target (R21) | RF |
| `scrapling/core/_types.py` | 57 | no target | RF |
| `scrapling/core/ai.py` | 1239 | R9; source of the control-character pattern use in F2 | RF lines 1-650; RD lines 650-1239; X tests/ai/test_ai_mcp.py |
| `scrapling/core/custom_types.py` | 345 | no target (R11) | RF |
| `scrapling/core/mixins.py` | 90 | no target (R11) | RF |
| `scrapling/core/shell.py` | 685 | R1 (sanitiser, lines 70-83, 599-620); R21 (shell, curl parser) | RF; X head-to-head against sanitize.py (17 cases) |
| `scrapling/core/storage.py` | 155 | R7 | RF; X adaptive probe |
| `scrapling/core/translator.py` | 134 | no target (R11) | RF |
| `scrapling/core/utils/__init__.py` | 11 | no target | RF |
| `scrapling/core/utils/_shell.py` | 48 | no target (R21) | RF |
| `scrapling/core/utils/_utils.py` | 120 | R7 (element_to_dict) | RF |
| `scrapling/engines/__init__.py` | 0 | empty | RF |
| `scrapling/engines/_browsers/__init__.py` | 0 | empty | RF |
| `scrapling/engines/_browsers/_base.py` | 628 | F3 (lines 157-180, 357-380); F5 (lines 142-154, 342-354); R4 (lines 582-620); R19 (page pool use) | RF; X probes against the target rung |
| `scrapling/engines/_browsers/_config_tools.py` | 4 | R5 | RF |
| `scrapling/engines/_browsers/_controllers.py` | 401 | F3, F4, F5 call sites (lines 153, 187, 342, 352, 367, 373-376); R14, R20 | RD lines 1-229 (view ended inside the sync fetch retry branch); RF lines 230-401 |
| `scrapling/engines/_browsers/_page.py` | 108 | R19 | RF |
| `scrapling/engines/_browsers/_stealth.py` | 599 | R4 | RD lines 1-599 (docstring parameter lines omitted from the view) |
| `scrapling/engines/_browsers/_types.py` | 125 | no target | RF |
| `scrapling/engines/_browsers/_validators.py` | 252 | F5 (network_idle and load_dom defaults); R15 | RF |
| `scrapling/engines/constants.py` | 97 | R15 | RF; X resource-type names checked against playwright 1.62.0 documentation strings |
| `scrapling/engines/static.py` | 788 | R5, R6, R13, R14 | RF lines 1-330, 410-500; RD lines 560-788; lines 330-410 and 500-560 by definition listing |
| `scrapling/engines/toolbelt/__init__.py` | 3 | no target | RF |
| `scrapling/engines/toolbelt/ad_domains.py` | 3537 | R15 | SV header, entry count (3,528 quoted strings); entries not individually read |
| `scrapling/engines/toolbelt/convertor.py` | 326 | F3 (lines 114, 262), F4 (lines 200-227, 125, 273) | RF; X probes against the target rung |
| `scrapling/engines/toolbelt/custom.py` | 323 | R10 (Response.markdown, line 88); R11 | RF |
| `scrapling/engines/toolbelt/fingerprints.py` | 93 | R5 | RF |
| `scrapling/engines/toolbelt/navigation.py` | 130 | R15 | RF |
| `scrapling/engines/toolbelt/proxy_rotation.py` | 104 | R6 | RF |
| `scrapling/fetchers/__init__.py` | 48 | no target | RF |
| `scrapling/fetchers/chrome.py` | 97 | no target (R4, R20) | RD |
| `scrapling/fetchers/requests.py` | 65 | no target | RF |
| `scrapling/fetchers/stealth_chrome.py` | 115 | R4 | RD |
| `scrapling/integrations/__init__.py` | 7 | no target | RF |
| `scrapling/integrations/scrapy.py` | 134 | no target (R21) | RF |
| `scrapling/parser.py` | 1398 | R7, R11, R16 | RF; X adaptive and benchmark probes |
| `scrapling/py.typed` | 1 | marker file | SV |
| `scrapling/spiders/__init__.py` | 36 | no target (R8) | RF |
| `scrapling/spiders/cache.py` | 93 | R23 | RF |
| `scrapling/spiders/checkpoint.py` | 90 | R23 | RF |
| `scrapling/spiders/engine.py` | 475 | R2, R3, R8 | RF |
| `scrapling/spiders/links.py` | 300 | R17, R8 | RF |
| `scrapling/spiders/request.py` | 174 | R17 | RF |
| `scrapling/spiders/result.py` | 215 | F2 (lines 17-18, 108-109, 117) | RF |
| `scrapling/spiders/robotstxt.py` | 77 | R3 | RF |
| `scrapling/spiders/scheduler.py` | 91 | R23 | RF |
| `scrapling/spiders/session.py` | 149 | R8 | RF |
| `scrapling/spiders/spider.py` | 330 | R8, R14 (BLOCKED_CODES, line 12) | RF |
| `scrapling/spiders/templates/__init__.py` | 15 | no target (R24) | RF |
| `scrapling/spiders/templates/_utils.py` | 24 | F1 (lines 10-24) | RF |
| `scrapling/spiders/templates/crawler.py` | 72 | no target (R24) | RF |
| `scrapling/spiders/templates/feed.py` | 140 | no target (R24); F1 call sites lines 52, 124 | RF |
| `scrapling/spiders/templates/shopify.py` | 112 | no target (R24) | RF |
| `scrapling/spiders/templates/site_to_markdown.py` | 93 | no target (R10, R24) | RF |
| `scrapling/spiders/templates/sitemap.py` | 176 | no target (R24); F1 call site line 111 | RF |
| `scrapling/spiders/throttle.py` | 101 | R2 | RF; X Retry-After comparison |
| `server.json` | 50 | no target (R9, R21) | RF |
| `setup.cfg` | 8 | no target | NR; keyword sweep only |
| `tests/__init__.py` | 1 | test evidence | X |
| `tests/ai/__init__.py` | 0 | test evidence | X |
| `tests/ai/test_ai_mcp.py` | 993 | test evidence | X; 12 tests failed because the Chromium builds Playwright 1.62.0 and Patchright 1.64.1 expect (chromium-1234, chromium-1248) are not installed; unverified for those 12 |
| `tests/cli/__init__.py` | 0 | test evidence | X |
| `tests/cli/test_cli.py` | 338 | test evidence | X |
| `tests/cli/test_shell_functionality.py` | 198 | test evidence | X |
| `tests/core/__init__.py` | 0 | test evidence | X |
| `tests/core/test_shell_core.py` | 243 | test evidence | X |
| `tests/core/test_storage_core.py` | 282 | test evidence | X |
| `tests/fetchers/__init__.py` | 1 | test evidence | X |
| `tests/fetchers/async/__init__.py` | 0 | test evidence | X |
| `tests/fetchers/async/test_dynamic.py` | 90 | test evidence | not run (browser launch); deselected by name; unverified |
| `tests/fetchers/async/test_dynamic_session.py` | 139 | test evidence | not run (browser launch); deselected by name; unverified |
| `tests/fetchers/async/test_requests.py` | 167 | test evidence | X |
| `tests/fetchers/async/test_requests_session.py` | 87 | test evidence | X |
| `tests/fetchers/async/test_stealth.py` | 79 | test evidence | not run (browser launch); deselected by name; unverified |
| `tests/fetchers/async/test_stealth_session.py` | 140 | test evidence | not run (browser launch); deselected by name; unverified |
| `tests/fetchers/sync/__init__.py` | 0 | test evidence | X |
| `tests/fetchers/sync/test_dynamic.py` | 85 | test evidence | not run (browser launch); deselected by name; unverified |
| `tests/fetchers/sync/test_requests.py` | 158 | test evidence | X |
| `tests/fetchers/sync/test_requests_session.py` | 107 | test evidence | X |
| `tests/fetchers/sync/test_stealth_session.py` | 100 | test evidence | not run (browser launch); deselected by name; unverified |
| `tests/fetchers/test_base.py` | 84 | test evidence | X |
| `tests/fetchers/test_cloudflare_solver.py` | 164 | test evidence | X |
| `tests/fetchers/test_constants.py` | 23 | test evidence | X |
| `tests/fetchers/test_impersonate_list.py` | 153 | test evidence | X |
| `tests/fetchers/test_merge_request_args.py` | 44 | test evidence | X |
| `tests/fetchers/test_page_reuse.py` | 129 | test evidence | X |
| `tests/fetchers/test_pages.py` | 131 | test evidence | X |
| `tests/fetchers/test_proxy_rotation.py` | 303 | test evidence | X |
| `tests/fetchers/test_response_handling.py` | 208 | test evidence | X |
| `tests/fetchers/test_response_markdown.py` | 65 | test evidence | X |
| `tests/fetchers/test_utils.py` | 578 | test evidence | X |
| `tests/fetchers/test_validator.py` | 105 | test evidence | X |
| `tests/integrations/__init__.py` | 0 | test evidence | X |
| `tests/integrations/test_scrapy.py` | 182 | test evidence | X |
| `tests/parser/__init__.py` | 0 | test evidence | X |
| `tests/parser/test_adaptive.py` | 137 | test evidence | X |
| `tests/parser/test_ancestor_navigation.py` | 66 | test evidence | X |
| `tests/parser/test_attributes_handler.py` | 336 | test evidence | X |
| `tests/parser/test_find_similar_advanced.py` | 103 | test evidence | X |
| `tests/parser/test_general.py` | 410 | test evidence | X |
| `tests/parser/test_parser_advanced.py` | 412 | test evidence | X |
| `tests/parser/test_selectors_filter.py` | 64 | test evidence | X |
| `tests/requirements.txt` | 9 | test evidence | SV |
| `tests/spiders/__init__.py` | 0 | test evidence | X |
| `tests/spiders/test_cache.py` | 350 | test evidence | X |
| `tests/spiders/test_checkpoint.py` | 341 | test evidence | X |
| `tests/spiders/test_engine.py` | 1000 | test evidence | X |
| `tests/spiders/test_feed.py` | 266 | test evidence | X |
| `tests/spiders/test_force_stop_checkpoint.py` | 287 | test evidence | X |
| `tests/spiders/test_links.py` | 254 | test evidence | X |
| `tests/spiders/test_request.py` | 413 | test evidence | X |
| `tests/spiders/test_result.py` | 502 | test evidence | X |
| `tests/spiders/test_robotstxt.py` | 506 | test evidence | X |
| `tests/spiders/test_scheduler.py` | 465 | test evidence | X |
| `tests/spiders/test_session.py` | 409 | test evidence | X |
| `tests/spiders/test_shopify.py` | 212 | test evidence | X |
| `tests/spiders/test_site_to_markdown.py` | 146 | test evidence | X |
| `tests/spiders/test_sitemap.py` | 245 | test evidence | X |
| `tests/spiders/test_spider.py` | 574 | test evidence | X |
| `tests/spiders/test_templates.py` | 230 | test evidence | X |
| `tests/spiders/test_throttle.py` | 392 | test evidence | X |
| `tox.ini` | 29 | test configuration | RF |
| `zensical.toml` | 242 | no target (documentation site configuration) | NR; keyword sweep only |
