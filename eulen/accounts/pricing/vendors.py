"""The vendors that bill in something other than tokens, and the unit each one bills in
(§18.9 Groups C and F, §25.2, §32.72).

**Why this exists.** §25.2's ledger was built around one cost shape: a model call, priced
from a `usage` block by `TokenRates`. Every other paid thing Eulen does — a page read by
Azure Document Intelligence, a Firecrawl scrape, a Brave or Tavily search, an OpenAlex
query — bills per *call* or per *page*, and none of them produces a token count. The ledger
could not represent them at all, so §18.9's register reported them as zero: not "this cost
nothing", but "this was never recorded", displayed as though it were the first.

That is the one direction §18.9's register cannot afford to be wrong in. Group C names
book-library OCR "the largest single item on the platform-cost register" and it is billed
per page; Group F's marginal components are billed per call. A register that sums only
tokens understates the product's real cost by exactly the items its own text calls largest.

**The unit is a property of the vendor, not of the call site.** `unit_for` states it
once, the cost row reads it, and no caller passes it — so a page can never be recorded as a
request by a call site that was written in a hurry. **Every row stores the unit it was filed
in** (`vendor_unit`) and every aggregate groups by it, so a vendor whose unit is corrected
leaves its earlier rows meaning what they meant: Firecrawl's and Tavily's evaluation rows
filed as `request` before 2026-09-27 stay requests, and later rows are the credits both
vendors actually bill.

**Why this enum may grow where `Activity` and `Purpose` may not.** Those two are closed
because a value added later leaves *every earlier row* unclassifiable — a `purpose` that did
not exist when a row was written cannot be recovered from the row. A vendor is different: a
row names the vendor that billed it, and adding another vendor reclassifies nothing. What
is fixed here is the *wire value* of each member, for the same reason §26.3's error codes
are fixed.

**Wire values match `eulen.knowledge.external.pacing.POLICIES` wherever both know a
vendor.** The pacing table is keyed by the same identity, and a vendor that was `firecrawl`
to the pacer and `Firecrawl` to the ledger would be two vendors in any join anybody ever
writes. The two sets are deliberately not equal — pacing covers paced *content* APIs, so it
has no row for an OCR service and no row for an evaluation-only vendor — but where they
overlap the string is the same, and a test holds them to it.
"""

from __future__ import annotations

from enum import StrEnum
from typing import assert_never


class VendorUnit(StrEnum):
    """What a vendor counts when it bills.

    One member per billing dimension a contract Eulen holds actually uses — a call, a page,
    a vendor's own credit, a minute of hosted browser time. Stated as a dimension rather
    than folded into the price, because "4,000" means nothing without it and a reader of
    the datasource should not have to know each vendor's contract to read a row.
    """

    REQUEST = "request"
    """One billed call to the vendor's API, whatever it returned.

    Whatever it returned is the point: a search that matched nothing is billed exactly like
    one that matched ten, so the unit is the request and never the result count.
    """

    PAGE = "page"
    """One page read. Azure Document Intelligence's billing unit, and §18.9 Group C's."""

    CREDIT = "credit"
    """One of the vendor's own credits — what Firecrawl and Tavily meter, and not a call:
    a Firecrawl scrape of a PDF costs a credit per page, a Tavily advanced search costs
    two. Recorded as the vendor reports it, so the charge follows the invoice's own unit."""

    MINUTE = "minute"
    """One minute of hosted browser time, per session, rounded up — the hosted browser's
    billing unit, with its one-minute minimum per session (§18.9 Group F)."""


class Vendor(StrEnum):
    """Who was billed. Wire values, stable in §26.3's sense."""

    AZURE_DOCUMENT_INTELLIGENCE = "azure_document_intelligence"
    """§10.3.4's adopted OCR engine, billed per page (§18.9 Group C).

    Not in `pacing.POLICIES`: that table paces outbound *content* APIs against published
    rate ceilings, and this one is reached through the Azure SDK's own poller on the
    ingestion path rather than through the retrieval boundary.
    """

    FIRECRAWL = "firecrawl"
    """§10.9's paper rung, the fetch ladder's second rung and §14.3's monitoring, billed in
    Firecrawl credits — one per page a scrape returns, more for stacked modifiers, none
    for a fetch that returned no document (§18.9 Group F)."""

    OPENALEX = "openalex"
    """§10.7.2's search, billed per request beyond the key's free daily allowance.

    **`lookup` is free and `search` is not**, which the provider module already keeps
    visible rather than averaging away. Only the billed call is recorded here; recording a
    free lookup would overstate the line §33.1 item 9 is settled on.
    """

    DEEPSEEK_OCR = "deepseek_ocr"
    """§10.3.4's OCR candidate on the chat provider's account, billed per page recognised.
    Not in `pacing.POLICIES`, for the reason Azure Document Intelligence is not: it is reached on
    the ingestion path, not through the retrieval boundary."""

    DEEPSEEK = "deepseek"
    """§32.11's first web-search provider, the chat provider's own Search API, billed per
    request that returns results. Its spend counts against the chat account's fuse, because it
    is the same account and the same prepaid balance."""

    BRAVE = "brave"
    """§32.11's first web-search fallback, billed per request."""

    TAVILY = "tavily"
    """§32.11's second web-search fallback, billed in Tavily credits — one per basic search,
    two per advanced."""

    EXA = "exa"
    """§33.1 item 6's paper-rung comparison arm, billed per request.

    Evaluation-only: §10.8's ruling excludes Exa's synthesis layer from the product, and the
    vendor is a candidate this backend measured rather than one it ships. It carries a
    member because the measurement cost real money and §18.9 Group D is the register that
    money belongs in.
    """

    HOSTED_BROWSER = "hosted_browser"
    """The Chromium the fetch ladder's third rung reaches over CDP (`BROWSER_CDP_URL`),
    billed per session minute. §16.4.1's diagram render is not this vendor: it runs on
    Eulen's own diagram browser (`DIAGRAM_RENDER_BROWSER_URL`), which bills nothing per use.

    Named for the capability rather than the host, because the configuration is too
    (§30.3): the catalog entry in force names whose price it is, and a different host is a
    new effective-dated entry rather than a new member.
    """


def unit_for(vendor: Vendor) -> VendorUnit:
    """What `vendor` bills in.

    **A `match` rather than a lookup table, because `mypy --strict` checks it.** A new
    vendor added without deciding what it bills for is a type error at the next static check
    — `assert_never` receives a value the narrowing could not eliminate — rather than a
    `KeyError` in a process that had already made the call, or, worse, a silent default of
    `request` that would file pages as calls and understate the largest line in §18.9 Group
    C by whatever a page costs. §32.2 adopts `mypy --strict` for exactly this class of
    omission, and this is the shape that lets it do the work.
    """
    match vendor:
        case Vendor.AZURE_DOCUMENT_INTELLIGENCE | Vendor.DEEPSEEK_OCR:
            return VendorUnit.PAGE
        case Vendor.FIRECRAWL | Vendor.TAVILY:
            return VendorUnit.CREDIT
        case Vendor.OPENALEX | Vendor.DEEPSEEK | Vendor.BRAVE | Vendor.EXA:
            return VendorUnit.REQUEST
        case Vendor.HOSTED_BROWSER:
            return VendorUnit.MINUTE
    assert_never(vendor)


def billed_as(provider_name: str) -> Vendor | None:
    """The vendor a provider name bills as, or `None` where it bills nothing.

    **`None` is "this provider is free", not "this provider is unknown".** Most of what the
    retrieval boundary calls costs nothing per request — arXiv, Crossref, DOAJ, PubMed and
    Springer are public APIs Eulen is merely polite to — so a recording path that raised on
    a name it could not price would refuse to run against the majority of the stack. The
    ones that *do* bill have members here, and the wire values are the pacing table's own
    names, so the lookup is the identity function rather than a second mapping to keep in
    step.

    An unrecognised name is therefore indistinguishable from a free one, which is the
    correct trade: the alternative is a recorder that can fail a student's turn over a
    provider string, and §32.44's posture on measurement is that it never gates the work.
    A vendor that starts charging is a member added here, and until then nothing is
    recorded for it — visible as an activity with no vendor rows rather than as a wrong
    number.
    """
    try:
        return Vendor(provider_name)
    except ValueError:
        return None


__all__ = ["Vendor", "VendorUnit", "billed_as", "unit_for"]
