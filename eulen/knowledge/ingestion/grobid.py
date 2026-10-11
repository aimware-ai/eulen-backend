"""Grobid: the academic-reference lane, and nothing else (§16.4, §27, §32.13).

**One job, deliberately narrow.** `EULEN_UX_BLUEPRINT.md` §13.1 commits to BibTeX/RIS export
and reference-manager round-tripping, and nothing else in the stack turns a paper's reference
list into structured records. Grobid is purpose-built for exactly that at ~0.87–0.90 F1 on
independent reference sets, it emits PDF coordinates so its output composes with §10.4, and
§32.13 rules out both alternatives: a general parser doing double duty (no candidate handles
reference parsing at this quality) and an LLM extraction pass (per-document inference cost for
a task a deterministic tool solves).

**Scholarly-article input only, never textbooks** (§32.13's stated scope). That is enforced
structurally rather than by a comment: `batch.py` — the book-library pipeline — contains no
call to this module, so a textbook cannot reach Grobid by any path. What reaches it is an
uploaded PDF (a chat attachment or a Library item), and only one that is at most
`upload.GROBID_MAXIMUM_PAGES` long and carries a reference-section heading
(`has_reference_section`, English or Arabic), so a handout costs no call. It is sent the
sanitised bytes, never the raw upload, and what it returns is stored and exported as BibTeX or
RIS rather than discarded.

**A separate JVM service, not a Python dependency** (§27: *"Grobid runs as a separate service,
not a Python dependency"*). It is reached over HTTP on the shared `httpx2` client, so it costs
this image no memory and no JVM, and an unconfigured or unreachable Grobid is a reference list
that was not extracted rather than an ingestion that failed. That is §32.44 applied to a
service whose absence removes an export affordance and nothing else.

**Never on the request path, and never blocking.** Reference extraction is CPU on somebody
else's machine and takes seconds per paper; it runs inside the ingestion job, after the
document is already chunked and citable, and a failure is logged rather than raised. A student
whose upload is ready to answer questions does not wait on a bibliography.

**TEI is parsed, not regexed.** Grobid answers in TEI XML, and the same argument
`external/sanitize.py` records for `lxml` applies: a regex over markup is defeated by the
malformed markup that would break the parse anyway, and the fields here are addressed by
namespace rather than by proximity.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

import httpx2

logger = logging.getLogger(__name__)

TEI_NAMESPACE: Final = "http://www.tei-c.org/ns/1.0"
_TEI: Final = f"{{{TEI_NAMESPACE}}}"

PROCESS_REFERENCES: Final = "/api/processReferences"
"""The one endpoint this client calls.

Grobid also offers full-text and header processing; neither is used. §32.13 scopes it to the
reference lane, and a client that could reach the full-text endpoint would be a second
document parser sitting beside §32.12's, resolving nothing and diverging quietly.
"""

CONSOLIDATE_NONE: Final = "0"
"""Grobid's consolidation setting, off.

Consolidation resolves each parsed reference against Crossref from inside Grobid. Eulen
already talks to Crossref itself — with its own polite-pool contact address (§21.4) and its
own retraction exclusion (§32.40) — and letting a second service query it under a different
identity would double the traffic and put the credibility answer in two places.
"""


_REFERENCE_HEADING: Final = re.compile(
    r"^\s*(?:\d+[.)]?\s*)?(?:references?|bibliography|works\s+cited|literature\s+cited|"
    r"المراجع|المصادر|قائمة\s+المراجع|المصادر\s+والمراجع)\s*:?\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def has_reference_section(chunks: Sequence[object]) -> bool:
    """Whether a document's text carries a reference-list heading — the mark of a paper.

    The test that keeps the reference lane to scholarly articles (§32.13): a PDF of lecture
    slides or scanned handwritten notes has no such heading, and a JVM service has nothing to
    read in it. Matched on a line of its own, in either language, so a sentence that merely
    mentions "references" does not qualify."""
    return any(_REFERENCE_HEADING.search(getattr(chunk, "text", "")) for chunk in chunks)


@dataclass(frozen=True, slots=True)
class Reference:
    """One entry from a paper's reference list.

    The fields BibTeX and RIS both carry (§16.4), and no others: what is not exportable is
    not worth extracting, and a field nothing renders is a field nobody notices is wrong.
    """

    title: str = ""
    authors: tuple[str, ...] = ()
    year: str = ""
    journal: str = ""
    doi: str = ""
    raw: str = ""
    """The reference as it appears in the paper, verbatim.

    Kept because §10.12's discipline applies here too: an entry Grobid parsed imperfectly is
    still quotable against what the document actually says, and an export that could only
    offer the parsed fields would silently lose everything the parse missed.
    """


class GrobidClient:
    """The reference lane's client (§32.13).

    Holds the shared `httpx2` client rather than building its own, for the reason every other
    outbound caller in this codebase does: one connection pool per process (§27).
    """

    def __init__(
        self, base_url: str | None, client: httpx2.AsyncClient, *, timeout_seconds: float
    ) -> None:
        self._base_url = base_url.rstrip("/") if base_url else None
        self._client = client
        self._timeout = timeout_seconds

    def available(self) -> bool:
        """Whether a Grobid service is configured (§32.44).

        Configuration, not reachability — the honest distinction §10.11 draws everywhere
        else. Whether the service answers is discovered by asking it, and a failure there is
        a missing reference list rather than a failed ingestion.
        """
        return self._base_url is not None

    async def references(self, data: bytes) -> tuple[Reference, ...]:
        """The reference list of one scholarly PDF (§16.4).

        Returns an empty tuple for every failure mode — unconfigured, unreachable, a
        non-refusing status, unparseable TEI — because all four mean the same thing to the
        caller: this document has no extracted bibliography. Nothing downstream distinguishes
        them, and raising would make an optional export affordance able to fail an ingestion.
        """
        if self._base_url is None:
            return ()
        try:
            response = await self._client.post(
                f"{self._base_url}{PROCESS_REFERENCES}",
                files={"input": ("document.pdf", data, "application/pdf")},
                data={"consolidateCitations": CONSOLIDATE_NONE},
                timeout=self._timeout,
            )
        except httpx2.HTTPError:
            logger.warning("The reference service could not be reached", exc_info=True)
            return ()

        if response.status_code != httpx2.codes.OK:
            logger.warning(
                "The reference service refused the document",
                extra={"grobid_status": response.status_code},
            )
            return ()
        return parse_tei(response.text)


def _text(element: object) -> str:
    value = getattr(element, "text", None)
    return " ".join(str(value).split()) if value else ""


def parse_tei(document: str) -> tuple[Reference, ...]:
    """Grobid's TEI answer as `Reference` records.

    Standalone rather than a method, so the parse is testable against a recorded TEI response
    without a service — which is what §29.3 means by exercising a dependency against fixtures
    in CI and a live instance in staging.
    """
    from lxml import etree

    try:
        root = etree.fromstring(
            document.encode("utf-8"),
            # A TEI answer is data from another service, and the same posture §21.4 takes to
            # fetched HTML applies: no external entity resolution, no network access during
            # a parse, no DTD.
            parser=etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False),
        )
    except etree.XMLSyntaxError:
        logger.warning("The reference service returned unparseable TEI", exc_info=True)
        return ()

    references: list[Reference] = []
    for entry in root.iter(f"{_TEI}biblStruct"):
        titles = [
            _text(node)
            for node in entry.iter(f"{_TEI}title")
            if node.get("level") in ("a", "m") and _text(node)
        ]
        journals = [_text(node) for node in entry.iter(f"{_TEI}title") if node.get("level") == "j"]
        authors: list[str] = []
        for person in entry.iter(f"{_TEI}author"):
            parts = [
                _text(node)
                for node in person.iter(f"{_TEI}forename", f"{_TEI}surname")
                if _text(node)
            ]
            if parts:
                authors.append(" ".join(parts))
        dates = [node.get("when", "") for node in entry.iter(f"{_TEI}date")]
        dois = [
            _text(node)
            for node in entry.iter(f"{_TEI}idno")
            if (node.get("type") or "").upper() == "DOI"
        ]
        raw = [_text(node) for node in entry.iter(f"{_TEI}note") if node.get("type") == "raw"]

        reference = Reference(
            title=titles[0] if titles else "",
            authors=tuple(authors),
            year=(dates[0][:4] if dates and dates[0] else ""),
            journal=journals[0] if journals else "",
            doi=dois[0] if dois else "",
            raw=raw[0] if raw else "",
        )
        # A record with nothing identifying in it is a parse that found a `biblStruct` and no
        # reference. Keeping it would put an empty row in a student's exported bibliography.
        if reference.title or reference.doi or reference.raw:
            references.append(reference)
    return tuple(references)


__all__ = [
    "CONSOLIDATE_NONE",
    "PROCESS_REFERENCES",
    "TEI_NAMESPACE",
    "GrobidClient",
    "Reference",
    "has_reference_section",
    "parse_tei",
]
