"""Asking the registrants what a work is, so §22.4's label is not a guess (§22.4, §10.7).

**The record rung of `external.preprints`, as network I/O.** `preprints.is_preprint` is the
venue rung and answers from the identifier alone; it is free, offline and decisive wherever it
fires. This module asks the second rung's question — *what does the registrant say this work
is* — of the two registrants that can answer it, and does that only for identifiers the venue
rung has already declined.

**Why the venue rung is consulted first, and why this never overrides it.** A prefix names a
registrant, not a review status, and the two largest preprint servers register their deposits
under types that mean something else (SSRN files them `journal-article`; arXiv registers at
DataCite as `Text`/`Article`). So a registrant's record is evidence *for* a preprint and never
evidence against one: an explicit `posted-content` or `Preprint` is the only answer that
becomes `True` here, and `materialise` ORs it with the venue decision. Asking about a work the
venue rung already claims would spend a request to learn nothing that could change the label,
so those identifiers never reach the network.

**Two registrants, in order, and the second is asked only what the first did not hold.**
Crossref first — it is the registrant for the great majority of DOI-bearing literature, and
where its own search produced the candidate the field is already in hand
(`providers.crossref._as_candidate`), which is why the common case is free. DataCite second,
for what Crossref does not hold: Zenodo and the general repositories, which is where the whole
remaining gap lives. Silence from both is the ordinary outcome for a DOI registered somewhere
neither indexes, and it is not an answer in either direction — the caller leaves the source as
it was.

**Outages, refusals and running out of time all produce the same thing: no answer.** Each
lookup is one paced request that degrades to nothing (`providers`' package rule), and the whole
resolution carries one deadline rather than one per request. This is the founder decision that
a label is never worth blocking a write for: an import whose lookups fail writes its rows with
the generic label rather than failing the import, and a turn's candidates are materialised the
same way. That is the direction of error §22.4 already accepts — a preprint neither rung can
name keeps a label that is still true of it, where a guess would put "not peer reviewed" on a
paper that was.

**Paced like every other vendor call** (§32.73). Both registrants are in `pacing.POLICIES`, and
a refusal is a skip rather than a wait, so a write cannot be held open by a vendor that is
cooling down. The request path passes `background=False` and takes the token a student is
waiting for; a background caller passes `True` and cannot spend it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Final

from eulen.knowledge.external.credibility import normalise_doi
from eulen.knowledge.external.pacing import ProviderPacer
from eulen.knowledge.external.preprints import is_preprint, registrant_is_preprint
from eulen.knowledge.external.providers.crossref import NAME as CROSSREF
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.datacite import NAME as DATACITE
from eulen.knowledge.external.providers.datacite import DataCiteProvider, DataCiteTypes

logger = logging.getLogger(__name__)

RESOLVE_BATCH: Final = 50
"""How many works one request to a registrant is asked about.

The bound both adapters already work to — `external.jobs.VERIFY_BATCH` for Crossref's filter
and `providers.datacite.MAX_QUERY_DOIS` for DataCite's query — stated once here so a batch that
grew past it could not become one page of answer to two batches' worth of question."""

DOI_SCHEME: Final = "doi:"
"""The only identifiers a registrant can be asked about.

An `openalex:…` or a `url:…` identity is a work Eulen found some other way; neither registrant
holds a record under it, and a request for one could only come back empty."""

RESOLVE_TIMEOUT_SECONDS: Final = 1.5
"""How long one resolution may take by default.

**Short, and deliberately so.** Two batched round trips to free, keyless APIs are a few hundred
milliseconds each; one and a half seconds is that plus slack for a slow answer, and it is the
number the founder decision names — a label is never worth holding a write open for. What it
buys is bounded: past this, the works still unresolved keep the generic label, which is still
true of them.

A turn asks beside its ranking and may have to stop sooner, which `until` says: that is Eulen's
impatience and not a silence of the registrant's, and only the second counts against it."""

MAXIMUM_BATCHES: Final = 4
"""How many requests one resolution may make in each direction.

A turn's candidate set and a reference-manager import are both already bounded by their own
caller (`retrieval_candidate_limit`, `reference_manager_import_max_entries`), so this is a
backstop against a caller that is not rather than a budget anything is measured against. The
deadline is what actually ends the work; this is what stops a pathological caller spending the
whole of it."""


@dataclass(frozen=True, slots=True)
class PreprintResolver:
    """The two registrants, paced, as one collaborator a rung can hold.

    A single object rather than three arguments on every call site, for the reason
    `LanguageResolver` and `ProviderPacer` are objects: this is a piece of infrastructure with
    shared state (the pacing gate) that several rungs and the Library import all use, and it is
    built once per process from the shared HTTP client so every ask identifies Eulen the same
    way (§21.4).
    """

    crossref: CrossrefProvider
    datacite: DataCiteProvider
    pacer: ProviderPacer

    async def resolve(
        self,
        ids: Sequence[str],
        *,
        timeout: float = RESOLVE_TIMEOUT_SECONDS,
        until: float | None = None,
        background: bool = False,
    ) -> dict[str, bool]:
        """The record rung's answer for each identifier a registrant spoke about.

        Keys are the identifiers **exactly as given**, so a caller can look up its own
        `ExternalCandidate.work` or its own `f"doi:{doi}"` without re-deriving either.
        An identifier a registrant did not speak about is absent from the result — which is not
        the same as `False`: `materialise` keeps the label a document has.

        `timeout` bounds the **whole** resolution, not each request: what a slow or unreachable
        registrant may cost is the label, never the write.

        `until` is the `time.monotonic()` instant the caller stops waiting at. A request still
        open then is cancelled, which the pacing gate counts neither for nor against the
        registrant (§32.73), and what has already been answered is returned.
        """
        asking = self._to_ask(ids)
        if not asking:
            return {}

        crossref_types: dict[str, str] = {}
        datacite_types: dict[str, DataCiteTypes] = {}
        with suppress(TimeoutError):
            async with asyncio.timeout(None if until is None else until - time.monotonic()):
                await self._ask(
                    sorted(asking),
                    crossref_types,
                    datacite_types,
                    timeout=timeout,
                    background=background,
                )

        answers: dict[str, bool] = {}
        for doi, identities in asking.items():
            if doi in crossref_types:
                verdict = registrant_is_preprint(crossref_type=crossref_types[doi])
            elif doi in datacite_types:
                declared = datacite_types[doi]
                verdict = registrant_is_preprint(
                    datacite_general=declared.resource_type_general,
                    datacite_specific=declared.resource_type,
                )
            else:
                continue
            for identity in identities:
                answers[identity] = verdict
        return answers

    async def _ask(
        self,
        ordered: Sequence[str],
        crossref_types: dict[str, str],
        datacite_types: dict[str, DataCiteTypes],
        *,
        timeout: float,
        background: bool,
    ) -> None:
        """Ask both registrants about `ordered`, filing each answer as it comes, so that a caller
        that stops waiting has the ones already given."""
        deadline = time.monotonic() + timeout
        for offset in range(0, min(len(ordered), MAXIMUM_BATCHES * RESOLVE_BATCH), RESOLVE_BATCH):
            chunk = ordered[offset : offset + RESOLVE_BATCH]
            left = deadline - time.monotonic()
            if left <= 0:
                logger.info(
                    "Registrant lookups ran out of the time they were given; "
                    "the remaining works keep their label",
                    extra={"preprints_unresolved": len(ordered) - offset},
                )
                break
            crossref_types.update(
                await self._crossref_types(chunk, timeout=left, background=background)
            )

            # DataCite is asked only what Crossref did not hold. A work Crossref *did* return
            # has an answer, whatever that answer was, and a second registrant is not consulted
            # about it — these are two indexes of different registrars, not two opinions to
            # reconcile.
            rest = [doi for doi in chunk if doi not in crossref_types]
            if not rest:
                continue
            left = deadline - time.monotonic()
            if left <= 0:
                break
            datacite_types.update(
                await self._datacite_types(rest, timeout=left, background=background)
            )

    @staticmethod
    def _to_ask(ids: Sequence[str]) -> dict[str, list[str]]:
        """The normalised DOIs worth asking about, mapped to the identifiers that asked.

        Only identifiers the **venue** rung declined, and only ones carrying a DOI: a
        `doi:10.2139/…` is already decided and an `openalex:…` is not something a registrant
        indexes. Several identifiers can name one work — a candidate's
        `work` and an import entry's `doi:{doi}` — so each DOI keeps every identity
        that asked for it, and all of them receive the same answer.
        """
        asking: dict[str, list[str]] = {}
        for raw in ids:
            identity = raw.strip()
            if not identity or is_preprint(identity):
                continue
            if not identity.casefold().startswith(DOI_SCHEME):
                continue
            doi = normalise_doi(identity)
            if doi is None:
                continue
            asking.setdefault(doi, []).append(identity)
        return asking

    async def _crossref_types(
        self, dois: Sequence[str], *, timeout: float, background: bool
    ) -> dict[str, str]:
        """Crossref's `type` for these works, or nothing at all.

        **Nothing at all on every failure**, including a pacing refusal. That is the providers
        package's standing rule — a provider degrades to nothing rather than raising into a
        turn — and here it is also the product rule: an unanswered work keeps the generic
        label, which is still true of it, where a raised error would lose the whole candidate
        or fail the whole import.

        The exception travels *through* the `reserve` context before being caught, so the pacer
        records it against the vendor and cools it down (§32.73). Catching it inside would hide
        the one signal that makes a vendor outage cheap to notice.
        """
        try:
            async with self.pacer.reserve(
                CROSSREF, timeout_seconds=timeout, background=background
            ) as decision:
                if not decision.allowed:
                    logger.info(
                        "Crossref was not asked for content types; the works keep their label",
                        extra={"provider_vendor": CROSSREF},
                    )
                    return {}
                return await self.crossref.content_types(dois, timeout=timeout)
        except Exception:
            logger.warning(
                "Crossref's content types could not be read; the works keep their label",
                exc_info=True,
                extra={"provider_vendor": CROSSREF},
            )
            return {}

    async def _datacite_types(
        self, dois: Sequence[str], *, timeout: float, background: bool
    ) -> dict[str, DataCiteTypes]:
        """DataCite's content types for these works, or nothing at all — see `_crossref_types`."""
        try:
            async with self.pacer.reserve(
                DATACITE, timeout_seconds=timeout, background=background
            ) as decision:
                if not decision.allowed:
                    logger.info(
                        "DataCite was not asked for content types; the works keep their label",
                        extra={"provider_vendor": DATACITE},
                    )
                    return {}
                return await self.datacite.content_types(dois, timeout=timeout)
        except Exception:
            logger.warning(
                "DataCite's content types could not be read; the works keep their label",
                exc_info=True,
                extra={"provider_vendor": DATACITE},
            )
            return {}


__all__ = [
    "DOI_SCHEME",
    "MAXIMUM_BATCHES",
    "RESOLVE_BATCH",
    "RESOLVE_TIMEOUT_SECONDS",
    "PreprintResolver",
]
