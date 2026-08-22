"""The retrieval / knowledge layer.

§1 area 4 — §10. Established in Phase 7 (grounding, routing, silos, citation
enforcement), Phase 8 (external sources) and Phase 9 (book-library ingestion).

The book library, the academic source stack, Elicit, Firecrawl, web search, and the
citation guarantee.

Retrieval walks a ranked source hierarchy and falls through it (§10.1.1, §32.71), which
is what keeps an incomplete book library and an unsigned Elicit contract from being
load-bearing. Two rules travel with that and neither is negotiable: every source reports
one of §10.11's capability states, where **`error` is never presented as `empty`**; and a
non-academic source is never represented as an academic one (§22.4).

Every quoted span is verified to be a literal substring of its cited chunk before an
answer is finalised (§10.12). That is what makes the citation promise a guarantee rather
than a prompt.

No code yet: Phase 1 establishes the boundary, not the contents.
"""
