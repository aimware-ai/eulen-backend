"""The routing layer: one structured classification ahead of generation (§10.2, §9.5,
§9.6, §32.32).

## Model Experience

**Model-visible text:** `ROUTING_INSTRUCTION` below, appended as one trailing user message
after the turn it classifies, plus `ESCALATION_CLAUSE` for an account whose tier can act
on it, `SOURCE_MENU`, which lists the sources actually registered in this deployment, and
the skill choice (`SKILL_LEAD`, `services.skills.CHAT_MENU` and its selection rule, naming the
previous answer's skills where it had any) — on a turn whose student left a skill category free,
and on no other: a student who chose a skill in every category leaves nothing to pick, so the
choice is not asked for. The response schema itself travels in `response_format`, outside the
message array (§9.6).

**Token effect:** measured as one user message with `inference/tokens.py` (2026-11-16): 379
tokens of routing instruction, 523 with the five-source menu and the escalation clause, and 797
with the skill choice (816 when it names a previous answer's skills). The 2026-10-22 revision
added 100 of them, to say what needs no retrieval and to bound the term lists; the 2026-11-12
skills redesign (§32.112) added the 274 of the skill choice, which is what lets a turn pick a
skill without a call of its own, and which a turn that already has a skill in every category
does not pay. The 2026-11-16 removal of the dialect request, which nothing read (§22.2), took
21 tokens out of the instruction and the `detected_dialect` field out of the response schema;
both shrink every router call, so the holds measured before it still cover it. The 2026-12-21
removal of the course-specific question, which only the retired profile nudge read, took 29 more
and one response field. The study-method category (2026-12-22) added about 50: its menu line and
the sentence saying when to name it. Output is a
few hundred tokens: a median of 387 across the router calls recorded before the revision, plus
a short list of identifiers when a skill applies. **This is
the highest-volume model call in the product** — it runs on every turn — so the number
matters more here than anywhere else in this backend: it is paid once per
turn, for every student, forever. It runs on the internal reasoning rung (§9.5) because
classification is not reasoning, it is charged exactly to the triggering turn (§18.6),
and a cached classification re-pays none of it (§10.2).

**KV cache effect:** neutral, by construction. §9.4 rule 1 is that auxiliary calls
**append, never prepend** — this replays the turn's unchanged system prompt and history and
adds one trailing message. Two consequences worth stating separately, because they are
different: it shares only region A with the *generation* call that follows it, since that
call carries region B between the prompt and the history; and it shares a **growing,
byte-stable prefix with the previous turn's router call in the same thread**, which is
where the reuse actually comes from. That second property is why the instruction is
appended rather than prepended, and it is also why it is the first target for §9.7's
`dspy`-compiled artifact — a compile-time substitution of this string and nothing else.

---

**A routing step ahead of generation decides whether a turn needs grounded retrieval at
all.** Purely conversational turns — greetings, casual exchange, a clarifying question
about the last answer — do not trigger it, and paying for retrieval on those is the cost
this call exists to avoid.

**`deep_research_score` is the same classification's second threshold, not a second
call** (§10.2, `EULEN_UX_BLUEPRINT.md` §6.3). Deep-research escalation extends this
classification rather than duplicating it, and the extension is a field plus one clause —
which is also why **the router never fires the escalation prompt for a tier that cannot
act on it**: for an Idle student the second threshold is moot regardless of what the turn
needs (§12.4), so the clause is omitted and the score is not asked for.

**Classification degrades, it never fails a turn.** A provider failure, a malformed
answer, or an unreachable cache produces `RoutingDecision.unavailable()` — grounding
needed, every registered source eligible, no escalation, no detected language. That is the
honest fallback rather than the cheap one: §10.1's baseline grounded retrieval is
universal across every tier and cannot be tier-gated, so a router that failed closed would
silently convert a classifier outage into an ungrounded product.

**The cache is keyed by where the turn stands and its normalised words, and briefly**
(§10.2). A resend or a regenerate must not re-pay for classification — those are the same
words beneath the same message — while the same words after another answer ("explain that
again") are another question, and are classified again.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import unicodedata
import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Final

from pydantic import BaseModel, Field, ValidationError

from eulen.accounts.entitlements import DeepResearchAccess
from eulen.accounts.ledger import Purpose
from eulen.data.redis import Cache
from eulen.inference.admission import QueuedCallback
from eulen.inference.client import InferenceError, InferenceRequest
from eulen.inference.metered import Turn
from eulen.inference.reasoning import ReasoningLevels, effort_for
from eulen.inference.wire import Message
from eulen.knowledge.external.language import LanguageResolver
from eulen.knowledge.sources import SourceKind
from eulen.services import skills
from eulen.services.skills import Skill

logger = logging.getLogger(__name__)

CACHE_ROLE: Final = "router"
"""The key segment §4.4's cache role is subdivided by. `eulen:cache:router:<digest>`."""

ROUTING_INSTRUCTION: Final = (
    "Classify the person's most recent message. Do not answer it.\n\n"
    "Decide first whether it needs material retrieved from sources. It does whenever it asks "
    "about a subject — a concept, fact, theory, method, event, study or topic — however short "
    "or casually phrased, and even when you could answer it from what you already know: "
    "answers here are grounded in sources, so a bare title or a two-word topic needs retrieval "
    "too. It needs none only when it is about the conversation itself: a greeting, thanks or "
    "goodbye; a question about you or how you work; a request to rewrite, shorten, translate "
    "or reformat what you already said; a question about your previous answer that brings in "
    "no new subject; or study planning and encouragement. A message that does both needs "
    "retrieval, and so does one you are unsure about.\n\n"
    "If it does need retrieval, name the sources worth consulting from the list above, "
    "most promising first, and leave out the ones that plainly do not fit. If the message "
    "names a topic narrow enough to search for, give it as a short scope hint in the person's "
    "own words.\n\n"
    "Report the language the message is written in as a two-letter code.\n\n"
    "Finally, if the message names something worth searching a research index for, give the "
    "terms an English-language academic index would use: up to six concept terms in "
    "`retrieval_terms`, and up to four standard multi-word forms in `retrieval_phrases` — "
    "`type 1 diabetes`, "
    "`proximal development`. Translate them into English even when the message is in another "
    "language, because some indexes hold only English. Give the concepts, never the whole "
    "sentence, and leave both empty when the message names no searchable topic."
)
"""§10.2's classification, as the instruction that produces it.

The order is deliberate. The retrieval question comes first and carries its own worked
examples, because the decision that matters is not which of five sources to choose but
whether to retrieve at all.

**The failure that was measured is the miss, not the tax.** The earlier wording told the
model that retrieving for conversation "is the expensive mistake here", and the model read
"needs material retrieved" as "cannot be answered from what I know". It classified research
questions as conversation: 12 English and 4 Arabic gold questions in the 2026-10-21
generation, and 6 to 26 percent of each C4 split. "The difference between perfect
competition and monopoly" was among them. Each of those turns is an ungrounded answer, and one
named a paper it was never given. So the no-retrieval side is now defined narrowly, as the
conversation itself, and doubt resolves toward retrieving. That is the same asymmetry
`RoutingDecision.needs_retrieval` already states: retrieving for "thanks" costs a round trip,
while answering a coursework question ungrounded is the failure §6.2 forbids.
`tools/router_eval.py` measures both sides (`eval/router/`).

**The term lists are bounded** at six terms and four phrases. Retrieval uses a handful, and
an unbounded list is output the highest-volume call pays for on every turn.

"Do not answer it" is the second-cheapest clause in this module and prevents the most
expensive output: a model handed a question and a schema will sometimes write the answer
into a string field.
"""

ESCALATION_CLAUSE: Final = (
    "Finally, score from 0 to 1 how much this question would benefit from a long, "
    "multi-source research pass rather than a direct answer — a question that needs many "
    "sources reconciled, a literature landscape, or a comparison across studies scores "
    "high; a question with one correct answer scores low."
)
"""The second threshold on the same classification (§10.2, §12.4).

**Omitted entirely for a tier that cannot act on it.** §12.4 makes Deep Research
unavailable on Idle, and asking a classifier to score an escalation nothing can escalate
to is paying tokens on the highest-volume call in the product for a number that is
discarded. The field is then absent from the answer and defaults to zero, which is the
same thing the tier gate would have concluded.
"""

SOURCE_MENU_HEADING: Final = "Sources available for this question:"

SOURCE_DESCRIPTIONS: Final[dict[SourceKind, str]] = {
    SourceKind.BOOK_LIBRARY: (
        "textbooks and course material from the person's university and subject"
    ),
    SourceKind.PERSONAL_MATERIAL: "files and saved items the person uploaded themselves",
    SourceKind.ACADEMIC: "peer-reviewed papers, preprints and open-access journals",
    SourceKind.PAPER_PASSAGES: "specific passages inside academic papers, for a precise question",
    SourceKind.WEB_SEARCH: (
        "general web pages, for current events and things no academic source covers"
    ),
}
"""How each rung is described to the classifier, after its name (`source_menu`).

**Described by what it holds, never by its position in the hierarchy.** §10.1.1 makes the
ordering configuration and §26.3 keeps the tier out of anything disclosed; a menu that
said "rung 1" would leak the mechanism into the one place a compiled prompt artifact would
then bake it (§9.7).

**The name in front of each is the enum's own value, written by `source_menu` rather than
here**, so the word the classifier is shown is the word `RoutingDecision` accepts. It used to
be a second spelling — `course_material`, `own_material`, `academic_literature`, `web` —
which the response schema rejects: the classifier had to translate four of five names on
its own, and a turn whose answer used the menu's spelling failed validation outright and
retrieved unclassified (`eval/gold/v2` generation, 2026-10-20).

Only registered sources appear. A deployment without Firecrawl offers no `paper_passages`,
so the classifier cannot select something the descent would immediately skip — which is
the same "configuration is not availability" honesty §32.44 states, applied to what the
model is told exists.
"""


class RoutingDecision(BaseModel):
    """§10.2's structured answer, validated by §9.6's stack.

    Every field has a default, and that is not laxity: §9.6's fallback path asks a model
    for JSON in prose mode, and a schema whose every field is required turns one omitted
    key into a failed classification and therefore a re-paid call. The defaults are the
    conservative reading in each case — grounding needed, no escalation, no narrowing.
    """

    needs_retrieval: bool = True
    """Whether answering this turn well needs material retrieved (§10.2).

    Defaults to `True` because the two mistakes are not symmetric: retrieving for a
    greeting costs a few hundred milliseconds and some CPU, while skipping retrieval for a
    coursework question produces the ungrounded-confidence answer §6.2 forbids.
    """

    sources: list[SourceKind] = Field(default_factory=list)
    """Which sources to consult, most promising first.

    Advisory rather than binding: the descent walks §10.1.1's priority order, and this
    narrows *which external* rungs are eligible rather than reordering them. The book library
    and the student's own material are consulted whatever this names
    (`sources.ALWAYS_CONSULTED`, founder decision 2026-10-21), and so is the web in a chat
    turn, for a student who has it on (§32.161); naming the web asks it even where the stored
    material already fills the answer. A second attempt also asks what this left out, when the
    first found next to nothing. An empty list from a turn that
    needs retrieval means the classifier declined to narrow, which `sources.selected` reads
    as every registered source rather than as none.
    """

    scope_hint: str | None = None
    """The topic worth searching for, in the student's own words, or null.

    Used to sharpen the lexical arm on a turn whose full text is mostly preamble. Never
    used to *replace* the turn: a hint is a second query, not a substitute for the first,
    and a student's own phrasing is what the vector arm was embedded against.
    """

    deep_research_score: float = Field(default=0.0, ge=0.0, le=1.0)
    """The second threshold on this same classification (§10.2, §6.3 of the blueprint).

    Zero for a tier that cannot escalate, because the clause that asks for it is not sent
    (§12.4) — the value and its absence agree.
    """

    detected_language: str | None = None
    """The language the message was written in, as a two-letter code, or null.

    Read by exactly two things (§7.8): the language this turn retrieves in (§10.5), and,
    stored on `messages.detected_language`, the per-language split of §10.12's
    citation-failure rate. It never restricts input and never switches the UI language.
    Dialect is not asked for: region A's language clause has the model mirror the dialect
    the student writes in, read from their own words (§22.2).
    """

    retrieval_terms: list[str] = Field(default_factory=list)
    """The question's concept-bearing terms, in **English**, or empty.

    **This is the retrieval representation of every non-English question, not a workaround for
    some providers.** The strongest scholarship is written in English, so the student's language
    does not decide what is searched: a question in Arabic is searched as these terms, the best
    papers are retrieved wherever they are written, and the answer is written in the student's
    language. Four of the six free providers index only English and answer an Arabic question with
    `404`, `406` or an arbitrary slice of a whole subset (`eval/papers/free-stack-probes.json`);
    asked these terms instead, they are the plan. `plans.select` falls back to the Arabic-native
    surface only when this is empty.

    **It rides the classification call rather than adding one.** The router already runs one
    structured inference per turn on the retrieval path, already reports the language, and is
    already cached (§10.2), so a handful of extra output tokens is the whole cost — no second
    round trip, no new timeout, no new failure mode.

    **It is an input to `query.build`, never a bypass of it.** A model that answers with a whole
    sentence contributes its content words, because the same term analysis runs over whatever
    arrives here. Anything the model gets wrong is bounded by that: the deterministic analysis
    is the floor, and this can only add to it.
    """

    retrieval_phrases: list[str] = Field(default_factory=list)
    """Multi-word English terms — `type 1 diabetes`, `proximal development`.

    Kept separate from `retrieval_terms` because a phrase is a stronger retrieval signal than
    either of its words, and because the deterministic analysis derives its own phrases from
    adjacency while these have no adjacency to derive from: the model reports them as units.
    """

    skills: list[str] = Field(default_factory=list)
    """The skills this message calls for, by identifier — the turn's automatic choice (§15.6).

    **It rides the classification rather than adding a call**, for `retrieval_terms`' reason: the
    router already reads the whole conversation on every turn, so naming a skill costs a few
    output tokens and no second round trip. Strings, not an enum: one invented identifier must
    not fail the whole classification and with it the turn's retrieval decision, so `classify`
    reads the list against the library (`services.skills.automatic`) and keeps only what exists,
    one per category. A student's own choice outranks it (`services.skills.combine`), and a
    turn whose student filled every category is not asked for one, so it stays empty there.
    """

    @classmethod
    def unavailable(cls) -> RoutingDecision:
        """What a turn classifies as when the classifier could not answer.

        Grounding needed, no source narrowed, nothing detected, no escalation. §10.1 makes
        baseline grounded retrieval universal and non-tier-gatable, so the fallback that
        preserves the product is the one that retrieves — a router outage must degrade
        latency, never the thing Eulen is.
        """
        return cls(needs_retrieval=True, sources=[], deep_research_score=0.0)


_WHITESPACE: Final = re.compile(r"\s+")


def normalise(turn: str) -> str:
    """The turn as the cache key sees it (§10.2's "normalised turn").

    NFKC, case-folded, whitespace collapsed. Enough that a resend of the same message with
    a trailing newline hits the same entry, and not so much that two genuinely different
    questions collide — this key decides whether a turn re-pays for classification, so a
    normalisation that merged distinct turns would serve one turn's routing to another.

    NFKC rather than NFC because this string is never read back: Arabic presentation forms
    and full-width Latin are the same question typed on a different keyboard, and folding
    them together is correct for a key and wrong for anything displayed.
    """
    folded = unicodedata.normalize("NFKC", turn).casefold()
    return _WHITESPACE.sub(" ", folded).strip()


def cache_key(
    thread_id: str,
    turn: str,
    *,
    parent_id: uuid.UUID | None = None,
    registered: frozenset[SourceKind],
    previous: Sequence[Skill] = (),
    skill_choice: bool = True,
) -> str:
    """A digest of (place, normalised turn, source menu, skill menu, previous answer's skills).

    The place is the thread and the message the turn stands beneath (`parent_id`, `None` where it
    opens the conversation), because a short turn means what the message above makes it mean:
    "explain that again" after another answer is another question.

    The menus are in the key because they are in the prompt: a deployment that gains Firecrawl
    mid-cache would otherwise keep serving classifications made when `paper_passages` did
    not exist, and one that ships a new skill would keep serving choices made without it — the
    entry would look valid for its whole TTL either way. The previous answer's skills are in
    the prompt too, so they are in the key.

    **A classification asked without the skill choice has its own key** (`skill_choice`), with
    neither the menu nor the previous skills in it, because neither was in its prompt. Shared
    with the other kind, a decision made without the menu would be served to a resend that left
    the category free — the same words, and no skill picked for them.

    Hashed rather than concatenated because the turn is arbitrary user text, and a Redis
    key built from one is a key containing whatever the student typed — including the
    separator (§4.4's `namespaced_key` rejects an empty segment and cannot police a
    colon inside one).
    """
    menu = ",".join(sorted(kind.value for kind in registered))
    material = "\x1f".join(
        (
            thread_id,
            str(parent_id or ""),
            normalise(turn),
            menu,
            skills.CHAT_MENU_DIGEST if skill_choice else "",
            ",".join(skills.identifiers(previous)) if skill_choice else "",
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def source_menu(registered: Sequence[SourceKind]) -> str:
    """The sources this deployment actually has, as the classifier reads them."""
    lines = [f"- {kind.value} — {SOURCE_DESCRIPTIONS[kind]}" for kind in registered]
    return "\n".join((SOURCE_MENU_HEADING, *lines))


SKILL_LEAD: Final = "Last, list in `skills` the skills this message calls for."
"""Where the skill choice joins the classification (§15.6) — the lead-in to
`services.skills.CHAT_MENU` and its selection rule, which say what may be named and when."""


def instruction(
    registered: Sequence[SourceKind],
    *,
    escalation: bool,
    previous: Sequence[Skill] = (),
    skill_choice: bool = True,
) -> str:
    """The single trailing user message the classifier is asked with (§9.4, §32.32).

    One message, appended. The turn's own system prompt and history are replayed unchanged
    in front of it, which is what keeps the prefix cached — see this module's
    `Model Experience` block. The skill choice comes last, after everything retrieval needs,
    and names `previous` — the skills the answer before this message followed. It is left out
    where `skill_choice` is false: the student chose a skill in every category, their choice
    outranks any pick, and a menu that cannot change the answer is not paid for on the busiest
    call in the product.
    """
    parts = [source_menu(registered), ROUTING_INSTRUCTION]
    if escalation:
        parts.append(ESCALATION_CLAUSE)
    if skill_choice:
        parts.extend((SKILL_LEAD, skills.CHAT_MENU, skills.selection_clause(previous, chat=True)))
    return "\n\n".join(parts)


def escalation_applies(access: DeepResearchAccess) -> bool:
    """Whether this account's tier can act on the second threshold (§12.4).

    `NONE` is Idle, where the auto-suggested prompt never fires and the manual button is
    visible but locked. Asking for a score nothing can use is the one avoidable cost on
    the busiest call in the product.
    """
    return access is not DeepResearchAccess.NONE


class Router:
    """§10.2's classification step, with its brief cache in front of it.

    One instance per process. It holds the cache and the configuration and no per-turn
    state, so the same object classifies every turn on every replica against one Redis
    keyspace — which is what makes a resend on a *different* replica still a cache hit.
    """

    def __init__(
        self,
        cache: Cache,
        *,
        ttl: timedelta,
        resolver: LanguageResolver,
        output_bound: int,
        levels: ReasoningLevels,
    ) -> None:
        self._cache = cache
        self._ttl = ttl
        self._resolver = resolver
        self._output_bound = output_bound
        self._levels = levels

    def _with_language(self, decision: RoutingDecision, content: str) -> RoutingDecision:
        """`decision`, with the language of the student's message filled in where the model left
        it null.

        **The model never populated it** — null on all 300 decisions the held-out round recorded —
        so every turn retrieved in the account's language rather than the message's (§10.5) and
        the per-language metric (§25.3) was blind.
        The message's script says what language it is written in, exactly and for free, so a
        model's own answer is kept where it gave one and the deterministic reading fills the rest.
        A message too short to measure stays null, as it always did.
        """
        if decision.detected_language:
            return decision
        detected = self._resolver.detect(content)
        if detected is None:
            return decision
        return decision.model_copy(update={"detected_language": detected})

    async def cached(self, key: str) -> RoutingDecision | None:
        """A previous classification of these words in this place, or `None`.

        Every failure path here returns `None` and logs. A cache that cannot be read is a
        classification that gets made again — slower and more expensive, never wrong —
        while an exception raised out of a cache read would fail a turn over an
        optimisation.
        """
        try:
            stored = await self._cache.get(CACHE_ROLE, key)
        except Exception:
            logger.warning("Routing cache unavailable; classifying again", exc_info=True)
            return None
        if stored is None:
            return None
        try:
            return RoutingDecision.model_validate_json(stored)
        except ValidationError:
            # A cached value that no longer validates is a schema that changed under a
            # live cache. Dropping it silently is correct: the entry expires in minutes
            # and re-classifying costs one call, while trusting a partially-decoded
            # decision would route a turn on fields that mean something else now.
            logger.info("Cached routing decision no longer validates; classifying again")
            return None

    async def remember(self, key: str, decision: RoutingDecision) -> None:
        """Cache one classification for `ttl` (§10.2, §4.4's mandatory-TTL rule)."""
        try:
            await self._cache.set(CACHE_ROLE, key, value=decision.model_dump_json(), ttl=self._ttl)
        except Exception:
            logger.warning("Routing decision could not be cached", exc_info=True)

    async def classify(
        self,
        turn: Turn,
        *,
        replay: Sequence[Message],
        registered: Sequence[SourceKind],
        escalation: bool,
        thread_id: str,
        content: str,
        parent_id: uuid.UUID | None = None,
        on_queued: QueuedCallback | None = None,
        previous_skills: Sequence[Skill] = (),
        chosen_skills: Sequence[Skill] = (),
    ) -> RoutingDecision:
        """Classify one turn, at `purpose = router` on the internal rung (§10.2, §9.5).

        `parent_id` is the message the turn stands beneath, which the cache key carries
        (`cache_key`).

        `previous_skills` are the skills the answer before this turn followed, named in the
        skill choice so a student working in one style is not made to ask for it again; the
        `skills` that come back are read against the library, one per category (§15.6).
        `chosen_skills` are the student's own for this turn: where they fill every category
        the skill choice is not asked for (`services.skills.selectable`) and none comes back.

        `replay` is the turn's own unchanged prefix — region A, the history, and the
        student's current message — which this appends one trailing instruction to (§9.4
        rule 1). It is passed in rather than assembled here because region A belongs to
        `inference/prompt.py` and the history to the conversation layer; a classifier that
        built its own prompt would be a second place the shared prefix is defined, and the
        day the two disagree is the day every router call misses the cache.

        The call goes through the turn's own `MeteredInference.Turn`, so it passes §20.2's
        admission like every other request and is attributed to the reservation the turn
        was admitted against — so the turn is charged the router's real cost, exactly,
        rather than an allowance for it (§18.6, §32.75). `on_queued` is
        forwarded for the same reason it is on every other admitted call: a turn that waits
        at the router waits, and §20.3's status must reach the client from wherever the
        wait actually happened.

        Returns `RoutingDecision.unavailable()` on any provider or validation failure. See
        this module's docstring: the fallback that preserves the product is the one that
        retrieves.
        """
        skill_choice = skills.selectable(chosen_skills, chat=True)
        key = cache_key(
            thread_id,
            content,
            parent_id=parent_id,
            registered=frozenset(registered),
            previous=previous_skills,
            skill_choice=skill_choice,
        )
        remembered = await self.cached(key)
        if remembered is not None:
            return self._with_language(remembered, content)

        started = time.monotonic()
        asked = instruction(
            registered, escalation=escalation, previous=previous_skills, skill_choice=skill_choice
        )
        request = InferenceRequest(
            messages=(*replay, Message.user(asked)),
            purpose=Purpose.ROUTER,
            effort=effort_for(Purpose.ROUTER, None, self._levels),
            # Its own bound, tighter than its level's (`inference_max_output_tokens_router`): a
            # runaway answer costs the turn about a minute and falls back, not several minutes.
            max_output_tokens=self._output_bound,
        )
        try:
            result = await turn.parse(request, RoutingDecision, on_queued=on_queued)
        except InferenceError:
            logger.warning(
                "Routing classification unavailable; retrieving without it", exc_info=True
            )
            return self._with_language(RoutingDecision.unavailable(), content)

        decision = result.value
        if not escalation and decision.deep_research_score:
            # The clause was not sent, so any score is the model inventing one. Discarding
            # it keeps §12.4's rule true at the point it is read rather than at the point
            # it is asked for.
            decision = decision.model_copy(update={"deep_research_score": 0.0})
        decision = decision.model_copy(
            update={
                "sources": [kind for kind in decision.sources if kind in set(registered)],
                # Not asked for, a skill is the model inventing one — as with the score above.
                "skills": skills.identifiers(skills.automatic(decision.skills, chat=True))
                if skill_choice
                else [],
            }
        )
        decision = self._with_language(decision, content)
        await self.remember(key, decision)
        logger.info(
            "Routing classified",
            extra={
                "router_latency_ms": max(0, int((time.monotonic() - started) * 1000)),
                "router_needs_retrieval": decision.needs_retrieval,
                "router_retrieval_terms": len(decision.retrieval_terms),
                "router_retrieval_phrases": len(decision.retrieval_phrases),
                "router_skills": len(decision.skills),
                "router_language": decision.detected_language,
                "router_language_from_model": bool(result.value.detected_language),
            },
        )
        return decision


def as_json(decision: RoutingDecision) -> str:
    """One classification, for a log line. Never for storage."""
    return json.dumps(decision.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))


__all__ = [
    "CACHE_ROLE",
    "ESCALATION_CLAUSE",
    "ROUTING_INSTRUCTION",
    "SOURCE_DESCRIPTIONS",
    "SOURCE_MENU_HEADING",
    "Router",
    "RoutingDecision",
    "as_json",
    "cache_key",
    "escalation_applies",
    "instruction",
    "normalise",
    "source_menu",
]
