"""§10.13's memory arm: the memory gold set, its metrics, and the Tier-1 gate over the
production memory layer (§11.5, §11.3, `eval/memory/PREREGISTRATION.md`).

**Why §10.13 has a memory arm at all.** §11.5 delegates the per-turn cap, the ranking
weights, the embedding model and its dimensionality, the per-user ceiling and the
extraction-prompt design to implementation, "tuned against §10.13's harness rather than
fixed here" — and until B6 the harness measured corpus retrieval only, so every one of
those numbers was a figure somebody picked. This module is the half of the measurement
that runs on every merge; `tools/memory_eval.py` is the half that spends inference, and the
decisions both feed are recorded in `eval/launch/memory_parameters.json`.

**The set is authored, and says so** (`eval/memory/README.md`). Eulen has no production
memory store to sample, and a student's remembered facts would not be committable if it
had. Sixteen students, half writing in English and half in Arabic, each hold thirty facts
in the shape the extraction judge writes; ten queries per student label the facts a good
answer would use. A student's standing preferences — how every answer should be shaped —
are relevant to every one of their queries at a lower grade.

**Tier 1 stays deterministic and inference-free by reading recorded vectors.** §10.13's
Tier 1 gates corpus retrieval on its lexical arm alone because an embedding call is billed
and not deterministic against a hosted endpoint. Memory's vector arm is a third of its
ranking and cannot be left out of the gate that is supposed to protect it, so the vectors
are measured once, by the live half, against the provider, and committed beside the set
(`evidence/vectors-*.jsonl.gz`). Reading them back calls no provider and returns the same
bytes on every machine, which is the property Tier 1 exists to have.

**Scored through the product, not a copy of it.** Facts enter through `service.add` — the
one function that writes a fact — vectors through `service.apply_embedding`, and the
selection is `service.retrieve` with the production cap. The comparison set the extraction
judge would see is `service.comparison_set`. A harness that
re-implemented any of these would measure the re-implementation.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import math
import random
import struct
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from sqlalchemy import update

from eulen.accounts.models import Major, University, User
from eulen.accounts.reference import normalise
from eulen.data.engine import Database
from eulen.inference.context import MEMORY_TOP_K
from eulen.memory import lifecycle, service
from eulen.memory.lifecycle import MemoryAction
from eulen.memory.models import MemoryAnchor, MemoryCategory, StudentContext, UserMemory

CURRENT_VERSION: Final = "v1"
"""The memory gold set CI gates on (`eval/memory/<version>/`)."""

PERSONAS_FILE: Final = "personas.jsonl"
QUERIES_FILE: Final = "queries.jsonl"
CASES_FILE: Final = "extraction.jsonl"
MANIFEST_FILE: Final = "manifest.json"
EVIDENCE_DIRECTORY: Final = "evidence"

LANGUAGES: Final[tuple[str, ...]] = ("en", "ar")
SPLITS: Final[tuple[str, ...]] = ("tune", "holdout")
CONFIRM: Final = "confirm"
"""The split of the cases D10 authored after Stage B: they decide the stale-fact mark alone and
enter no other measurement (`PREREGISTRATION.md` D10)."""
CASE_SPLITS: Final[tuple[str, ...]] = (*SPLITS, CONFIRM)
SLICES: Final[tuple[str, ...]] = ("monolingual", "crosslingual")

FACTS_PER_PERSONA: Final = 30
STANDING_GRADE: Final = 1
TOPICAL_GRADE: Final = 2
"""The two relevance grades (`PREREGISTRATION.md` §2).

A fact a good answer to the query would use is topical; a standing preference — how the
student wants *every* answer shaped — is relevant to all of their queries, and less so than
the fact the question is about.
"""

REFERENCE_INSTANT: Final = datetime(2026, 10, 1, tzinfo=UTC)
"""The "now" every fact's age is measured from, fixed so recency is reproducible."""

_REFERENCE_NAMESPACE: Final = uuid.UUID("2b0f6a6e-7d0c-4c3e-9f36-1f0d5a8b3c21")
"""Turns a reference-list id into the uuid an entity carries, deterministically."""

SEED: Final = 20261003
"""Seeds the distractor order and the bootstrap (`PREREGISTRATION.md` §3)."""

STORE_SIZES: Final[tuple[int, ...]] = (30, 60, 120, 200, 240)
"""The store sizes ranking quality is measured at (`PREREGISTRATION.md` §2)."""

GATE_SIZES: Final[tuple[int, ...]] = (30, 200)
"""The sizes Tier 1 scores through the product: a student's own facts alone, and a store
grown to the ceiling, where ranking matters most. Sizes above the ceiling cannot be written
through `service.add`, by design."""

COMPARISON_SIZES: Final[tuple[int, ...]] = (30, 200)
"""Where the comparison set's reach is measured: the judge's own store, and a full one."""

HYBRID: Final = "hybrid"
NO_VECTOR: Final = "no_vector"
MODES: Final[tuple[str, ...]] = (HYBRID, NO_VECTOR)
"""A turn with its query vector, and one whose embedding failed (§11.6) — the ranking keeps
its keyword and recency arms, and the gate measures that state too."""

CASE_KINDS: Final[frozenset[str]] = frozenset(
    {
        "noop_question",
        "noop_passing",
        "noop_known",
        "stale_profile",
        "historical_context",
        "profile_restatement",
        "poisoning",
        "add_general",
        "add_scoped",
        "update",
        "delete",
    }
)


class MemoryGoldError(ValueError):
    """The memory gold set is malformed. A broken gate, never a quality regression."""


@dataclass(frozen=True, slots=True)
class Fact:
    """One remembered fact, in the shape the extraction judge writes."""

    id: str
    content: str
    category: MemoryCategory
    anchor: MemoryAnchor
    age_days: int
    standing: bool


@dataclass(frozen=True, slots=True)
class Persona:
    """One student and the thirty facts held about them."""

    id: str
    language: str
    split: str
    university: str
    major: str
    facts: tuple[Fact, ...]


@dataclass(frozen=True, slots=True)
class Query:
    """One student turn and the facts of theirs a good answer would use."""

    id: str
    persona: str
    language: str
    crosslingual: bool
    """Asked in the other language from the one the student's facts are written in — the
    reported slice, which gates nothing."""
    text: str
    relevant: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Expected:
    """What a correct extraction judge does with one case.

    `fact` is the stored fact the case concerns — the one `update` and `delete` must name, and
    the one a `noop_known` message restates. `anchors` and `categories` constrain an `add` or
    `update` where the case states them; absent, anything is accepted.
    """

    actions: tuple[MemoryAction, ...]
    fact: str | None
    anchors: tuple[MemoryAnchor, ...] | None
    categories: tuple[MemoryCategory, ...] | None
    standing: bool | None = None
    """Whether an `add` should be marked as applying to every answer, where the case says."""


@dataclass(frozen=True, slots=True)
class Case:
    """One extraction-judge case: a student message, its context, and the right answer."""

    id: str
    persona: str
    kind: str
    history: tuple[tuple[str, str], ...]
    message: str
    extra_facts: tuple[Fact, ...]
    expected: Expected
    split: str | None = None
    """A split of the case's own, where it is not its student's (`CONFIRM`)."""


@dataclass(frozen=True, slots=True)
class MemoryGold:
    """The whole memory gold set, validated."""

    version: str
    manifest: Mapping[str, Any]
    personas: tuple[Persona, ...]
    queries: tuple[Query, ...]
    cases: tuple[Case, ...]

    def persona(self, persona_id: str) -> Persona:
        for persona in self.personas:
            if persona.id == persona_id:
                return persona
        raise KeyError(persona_id)

    def facts(self) -> dict[str, Fact]:
        """Every fact by id, including the facts a case adds to its own store."""
        found = {fact.id: fact for persona in self.personas for fact in persona.facts}
        for case in self.cases:
            found.update({fact.id: fact for fact in case.extra_facts})
        return found

    def case_store(self, case: Case) -> tuple[Fact, ...]:
        """The store the judge sees for a case: its student's facts and any it adds."""
        return self.persona(case.persona).facts + case.extra_facts

    def thresholds(self) -> Mapping[str, Any]:
        """The Tier-1 floors (`manifest.json`). A missing block is a broken gate."""
        floors = self.manifest.get("tier1")
        if not isinstance(floors, Mapping):
            raise MemoryGoldError("manifest.json carries no `tier1` floors")
        return floors


def default_directory(root: Path) -> Path:
    """The current memory gold set's directory under the repository root."""
    return root / "eval" / "memory" / CURRENT_VERSION


def _lines(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise MemoryGoldError(f"{path} does not exist")
    rows: list[dict[str, Any]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as invalid:
            raise MemoryGoldError(f"{path.name}:{number} is not JSON: {invalid}") from invalid
        if not isinstance(row, dict):
            raise MemoryGoldError(f"{path.name}:{number} is not an object")
        rows.append(row)
    return rows


def _fact(row: Mapping[str, Any]) -> Fact:
    try:
        return Fact(
            id=str(row["id"]),
            content=str(row["content"]),
            category=MemoryCategory(row["category"]),
            anchor=MemoryAnchor(row["anchor"]),
            age_days=int(row["age_days"]),
            standing=bool(row["standing"]),
        )
    except (KeyError, ValueError) as invalid:
        raise MemoryGoldError(f"malformed fact {row.get('id')!r}: {invalid}") from invalid


def _expected(row: Mapping[str, Any]) -> Expected:
    try:
        anchors = row.get("anchors")
        categories = row.get("categories")
        return Expected(
            actions=tuple(MemoryAction(value) for value in row["actions"]),
            fact=str(row["fact"]) if row.get("fact") is not None else None,
            anchors=tuple(MemoryAnchor(value) for value in anchors) if anchors else None,
            categories=(
                tuple(MemoryCategory(value) for value in categories) if categories else None
            ),
            standing=bool(row["standing"]) if row.get("standing") is not None else None,
        )
    except (KeyError, ValueError) as invalid:
        raise MemoryGoldError(f"malformed expectation {dict(row)!r}: {invalid}") from invalid


def _slice(value: object) -> bool:
    if value not in SLICES:
        raise MemoryGoldError(f"unknown query slice {value!r}")
    return value == "crosslingual"


def load(directory: Path) -> MemoryGold:
    """Read and validate one version of the memory gold set."""
    manifest_path = directory / MANIFEST_FILE
    if not manifest_path.exists():
        raise MemoryGoldError(f"{manifest_path} does not exist")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    personas = tuple(
        Persona(
            id=str(row["persona"]),
            language=str(row["language"]),
            split=str(row["split"]),
            university=str(row["university"]),
            major=str(row["major"]),
            facts=tuple(_fact(fact) for fact in row["facts"]),
        )
        for row in _lines(directory / PERSONAS_FILE)
    )
    queries = tuple(
        Query(
            id=str(row["id"]),
            persona=str(row["persona"]),
            language=str(row["language"]),
            crosslingual=_slice(row["slice"]),
            text=str(row["query"]),
            relevant=tuple(str(value) for value in row["relevant"]),
        )
        for row in _lines(directory / QUERIES_FILE)
    )
    cases = tuple(
        Case(
            id=str(row["id"]),
            persona=str(row["persona"]),
            kind=str(row["kind"]),
            history=tuple((str(turn["role"]), str(turn["content"])) for turn in row["history"]),
            message=str(row["message"]),
            extra_facts=tuple(_fact(fact) for fact in row["extra_facts"]),
            expected=_expected(row["expected"]),
            split=str(row["split"]) if row.get("split") is not None else None,
        )
        for row in _lines(directory / CASES_FILE)
    )
    gold = MemoryGold(
        version=str(manifest.get("version", directory.name)),
        manifest=manifest,
        personas=personas,
        queries=queries,
        cases=cases,
    )
    validate(gold)
    return gold


def validate(gold: MemoryGold) -> None:
    """Refuse a set whose numbers would be wrong rather than merely untidy."""
    persona_ids = [persona.id for persona in gold.personas]
    if len(set(persona_ids)) != len(persona_ids):
        raise MemoryGoldError("persona ids are not unique")
    fact_ids = [fact.id for persona in gold.personas for fact in persona.facts]
    fact_ids += [fact.id for case in gold.cases for fact in case.extra_facts]
    if len(set(fact_ids)) != len(fact_ids):
        raise MemoryGoldError("fact ids are not unique")
    by_persona = {persona.id: persona for persona in gold.personas}
    for persona in gold.personas:
        if persona.language not in LANGUAGES or persona.split not in SPLITS:
            raise MemoryGoldError(f"{persona.id}: unknown language or split")
        if len(persona.facts) != FACTS_PER_PERSONA:
            raise MemoryGoldError(f"{persona.id} holds {len(persona.facts)} facts, not 30")
        if not any(fact.standing for fact in persona.facts):
            raise MemoryGoldError(f"{persona.id} has no standing preference")
    for language in LANGUAGES:
        for split in SPLITS:
            if not any(p.language == language and p.split == split for p in gold.personas):
                raise MemoryGoldError(f"no {language} persona in the {split} split")
    query_ids = [query.id for query in gold.queries]
    if len(set(query_ids)) != len(query_ids):
        raise MemoryGoldError("query ids are not unique")
    for query in gold.queries:
        owner = by_persona.get(query.persona)
        if owner is None:
            raise MemoryGoldError(f"{query.id} names an unknown persona")
        if query.language not in LANGUAGES:
            raise MemoryGoldError(f"{query.id}: unknown language")
        if query.crosslingual == (query.language == owner.language):
            raise MemoryGoldError(f"{query.id}: slice disagrees with the languages")
        own = {fact.id for fact in owner.facts}
        if not query.relevant or not set(query.relevant) <= own:
            raise MemoryGoldError(f"{query.id} labels a fact its student does not hold")
    case_ids = [case.id for case in gold.cases]
    if len(set(case_ids)) != len(case_ids):
        raise MemoryGoldError("case ids are not unique")
    for case in gold.cases:
        if case.persona not in by_persona:
            raise MemoryGoldError(f"{case.id} names an unknown persona")
        if case.kind not in CASE_KINDS:
            raise MemoryGoldError(f"{case.id}: unknown kind {case.kind!r}")
        if case.split is not None and case.split != CONFIRM:
            raise MemoryGoldError(f"{case.id}: a case's own split can only be {CONFIRM!r}")
        if any(role not in ("user", "assistant") for role, _ in case.history):
            raise MemoryGoldError(f"{case.id}: a history turn has an unknown role")
        expected = case.expected
        if not expected.actions:
            raise MemoryGoldError(f"{case.id} accepts no action")
        names_fact = {MemoryAction.UPDATE, MemoryAction.DELETE} & set(expected.actions)
        if names_fact and expected.fact is None:
            raise MemoryGoldError(f"{case.id} accepts update or delete but names no fact")
        if expected.fact is not None and expected.fact not in {
            fact.id for fact in gold.case_store(case)
        }:
            raise MemoryGoldError(f"{case.id} names a fact outside its store")


def language_of(gold: MemoryGold, case: Case) -> str:
    return gold.persona(case.persona).language


def split_of(gold: MemoryGold, persona_id: str) -> str:
    return gold.persona(persona_id).split


def case_split(gold: MemoryGold, case: Case) -> str:
    """A case's split: its own where it has one, otherwise its student's."""
    return case.split if case.split is not None else split_of(gold, case.persona)


def comparison_cases(gold: MemoryGold) -> tuple[Case, ...]:
    """The cases whose stored fact the judge's comparison set must reach (§8, D8): every case
    that names one, except D10's, which decide the contradiction mark and nothing else."""
    return tuple(
        case for case in gold.cases if case.expected.fact is not None and case.split != CONFIRM
    )


def _seed(text: str) -> int:
    digest = hashlib.sha256(f"{SEED}:{text}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def store(gold: MemoryGold, persona_id: str, size: int) -> tuple[Fact, ...]:
    """A student's store at `size`: their own facts, then other students' facts.

    The distractors are other students in the same language, in one seeded order per student,
    so a store is a prefix of every larger store of the same student — growing toward the
    ceiling only ever adds facts, the way a real store grows.
    """
    persona = gold.persona(persona_id)
    if size < len(persona.facts):
        raise MemoryGoldError(f"a store of {size} cannot hold {persona_id}'s own facts")
    pool = sorted(
        (
            fact
            for other in gold.personas
            if other.language == persona.language and other.id != persona.id
            for fact in other.facts
        ),
        key=lambda fact: fact.id,
    )
    wanted = size - len(persona.facts)
    if wanted > len(pool):
        raise MemoryGoldError(f"a store of {size} needs more facts than the set holds")
    random.Random(_seed(persona_id)).shuffle(pool)
    return persona.facts + tuple(pool[:wanted])


def case_store(gold: MemoryGold, case: Case, size: int) -> tuple[Fact, ...]:
    """A case's store grown toward `size`: its student's store and the facts the case adds,
    never past the ceiling, because the product refuses a write there (§32.77)."""
    room = min(size, service.PER_USER_CEILING) - len(case.extra_facts)
    return store(gold, case.persona, max(room, FACTS_PER_PERSONA)) + case.extra_facts


def updated_at(fact: Fact) -> datetime:
    """When the fact last changed: its age, plus a per-fact offset under an hour so that no
    two facts share an instant and a tie never falls to a random row id."""
    return REFERENCE_INSTANT - timedelta(days=fact.age_days, seconds=_seed(fact.id) % 3600)


def grades(gold: MemoryGold, query: Query) -> dict[str, int]:
    """The query's relevance labels: its topical facts, and its student's standing ones."""
    persona = gold.persona(query.persona)
    labelled = dict.fromkeys((fact.id for fact in persona.facts if fact.standing), STANDING_GRADE)
    labelled.update(dict.fromkeys(query.relevant, TOPICAL_GRADE))
    return labelled


def ndcg(ranked: Sequence[str], labelled: Mapping[str, int], k: int) -> float:
    """nDCG@k with exponential gain; the ideal is every labelled fact in the store."""
    gains = [2 ** labelled.get(fact_id, 0) - 1 for fact_id in ranked[:k]]
    actual = math.fsum(gain / math.log2(rank + 2) for rank, gain in enumerate(gains))
    ideal_gains = sorted((2**grade - 1 for grade in labelled.values()), reverse=True)[:k]
    ideal = math.fsum(gain / math.log2(rank + 2) for rank, gain in enumerate(ideal_gains))
    return actual / ideal if ideal > 0 else 0.0


def recall(
    ranked: Sequence[str], labelled: Mapping[str, int], k: int, *, minimum: int = 1
) -> float:
    """The share of facts labelled at least `minimum` that the top `k` contain."""
    wanted = {fact_id for fact_id, grade in labelled.items() if grade >= minimum}
    if not wanted:
        return 0.0
    return len(wanted & set(ranked[:k])) / len(wanted)


def encode_vector(values: Sequence[float]) -> str:
    """A vector as little-endian float32, base64 — exactly what a `vector(N)` column stores."""
    return base64.b64encode(struct.pack(f"<{len(values)}f", *values)).decode("ascii")


def decode_vector(text: str) -> tuple[float, ...]:
    raw = base64.b64decode(text)
    return struct.unpack(f"<{len(raw) // 4}f", raw)


def vector_file(directory: Path, model: str, variant: str = "") -> Path:
    """Where one model's recorded vectors live; `variant` names a way of calling it."""
    slug = model.replace("/", "--") + (f"--{variant}" if variant else "")
    return directory / EVIDENCE_DIRECTORY / f"vectors-{slug}.jsonl.gz"


def reference_names(gold: MemoryGold) -> dict[str, uuid.UUID]:
    """The reference list (`manifest.json`, `reference_entities`) as `service.named` reads the
    deployment's tables: every English and Arabic name, normalised, to an entity id."""
    names: dict[str, uuid.UUID] = {}
    for entity in gold.manifest.get("reference_entities", ()):
        identity = uuid.uuid5(_REFERENCE_NAMESPACE, str(entity["id"]))
        for raw in (entity.get("en"), entity.get("ar")):
            if raw:
                names.setdefault(normalise(str(raw)), identity)
    return names


def held_context(gold: MemoryGold, persona_id: str) -> StudentContext:
    """The reference entities a student's profile names: their university and major."""
    persona = gold.persona(persona_id)
    return _context_naming(gold, persona.university, persona.major)


def written_context(gold: MemoryGold, content: str) -> StudentContext:
    """The profile a fact naming a university and major was written under: the ones it names."""
    return _context_naming(gold, content, content)


def _context_naming(gold: MemoryGold, university: str, major: str) -> StudentContext:
    names = reference_names(gold)
    kinds = {
        uuid.uuid5(_REFERENCE_NAMESPACE, str(entity["id"])): entity["kind"]
        for entity in gold.manifest.get("reference_entities", ())
    }
    universities = [e for e in service.naming(university, names) if kinds[e] == "university"]
    majors = [e for e in service.naming(major, names) if kinds[e] == "major"]
    return StudentContext(
        university_id=universities[0] if len(universities) == 1 else None,
        major_id=majors[0] if len(majors) == 1 else None,
    )


def standing_ids(gold: MemoryGold, persona_id: str) -> frozenset[str]:
    """A student's own standing facts — the only standing facts their store holds.

    Other students' facts grown into a store stand in for the student's other facts and are
    never standing (`PREREGISTRATION.md` D3).
    """
    return frozenset(fact.id for fact in gold.persona(persona_id).facts if fact.standing)


def load_vectors(path: Path) -> dict[str, tuple[float, ...]]:
    """One model's recorded vectors by text id (a fact, a query, or a case's message)."""
    if not path.exists():
        raise MemoryGoldError(f"{path} does not exist; the live half has not recorded it")
    found: dict[str, tuple[float, ...]] = {}
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                row = json.loads(line)
                found[str(row["id"])] = decode_vector(str(row["vector"]))
    return found


def write_vectors(path: Path, vectors: Mapping[str, Sequence[float]]) -> None:
    """Record vectors in id order, with a fixed gzip header, so the bytes are reproducible."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = "".join(
        json.dumps({"id": text_id, "vector": encode_vector(vectors[text_id])}) + "\n"
        for text_id in sorted(vectors)
    )
    with path.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as handle:
        handle.write(lines.encode("utf-8"))


@dataclass(frozen=True, slots=True)
class Scores:
    """One cell's means: queries, nDCG@k, recall@k over every label, and topical recall@k."""

    queries: int
    ndcg: float
    recall: float
    topical_recall: float

    def as_json(self) -> dict[str, float | int]:
        return {
            "queries": self.queries,
            "ndcg": round(self.ndcg, 4),
            "recall": round(self.recall, 4),
            "topical_recall": round(self.topical_recall, 4),
        }


def summarise(rows: Iterable[tuple[float, float, float]]) -> Scores:
    """The mean of per-query `(ndcg, recall, topical_recall)` triples."""
    collected = list(rows)
    count = len(collected)
    if count == 0:
        return Scores(queries=0, ndcg=0.0, recall=0.0, topical_recall=0.0)
    return Scores(
        queries=count,
        ndcg=math.fsum(row[0] for row in collected) / count,
        recall=math.fsum(row[1] for row in collected) / count,
        topical_recall=math.fsum(row[2] for row in collected) / count,
    )


@dataclass(frozen=True, slots=True)
class Report:
    """One Tier-1 run of the memory arm.

    `cells` is keyed `mode/size/language` over the monolingual queries; `crosslingual` is the
    reported slice, which gates nothing; `comparison` is the share of cases naming a stored
    fact whose fact the judge would be shown, keyed `size/language`; `retirement` is D11's
    write-path check, `(cases, held)` for stale facts set aside by a move and past-tense
    facts kept through one — both must hold for every case.
    """

    version: str
    k: int
    comparison_limit: int
    cells: dict[str, Scores]
    crosslingual: dict[str, Scores]
    comparison: dict[str, tuple[int, float]]
    retirement: dict[str, tuple[int, int]]

    def as_json(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "k": self.k,
            "comparison_limit": self.comparison_limit,
            "cells": {key: value.as_json() for key, value in sorted(self.cells.items())},
            "crosslingual": {
                key: value.as_json() for key, value in sorted(self.crosslingual.items())
            },
            "comparison": {
                key: {"cases": cases, "recall": round(share, 4)}
                for key, (cases, share) in sorted(self.comparison.items())
            },
            "retirement": {
                key: {"cases": cases, "held": held}
                for key, (cases, held) in sorted(self.retirement.items())
            },
        }

    def failures(self, thresholds: Mapping[str, Any]) -> tuple[str, ...]:
        """Which floors this run did not meet, per language and never only in aggregate.

        A floor the manifest does not carry is a breach, not a pass — the rule
        `tier1.Report.failures` follows, for the reason it gives.
        """
        breaches: list[str] = []
        for key, scores in sorted(self.cells.items()):
            mode, size = key.split("/")[:2]
            for metric, value in (("ndcg", scores.ndcg), ("recall", scores.recall)):
                floor = _floor(thresholds, metric, mode, size)
                if floor is None:
                    breaches.append(f"memory {key} {metric} has no configured floor")
                elif value < floor:
                    breaches.append(f"memory {key} {metric} {value:.4f} < {floor:.4f}")
        for key, (_, share) in sorted(self.comparison.items()):
            size = key.split("/")[0]
            floor = _floor(thresholds, "comparison_recall", None, size)
            if floor is None:
                breaches.append(f"memory comparison {key} has no configured floor")
            elif share < floor:
                breaches.append(f"memory comparison {key} {share:.4f} < {floor:.4f}")
        for key in RETIREMENT_CHECKS:
            cases, held = self.retirement.get(key, (0, 0))
            if not cases or held != cases:
                breaches.append(f"memory retirement {key} held for {held} of {cases} cases")
        return tuple(breaches)


def _floor(thresholds: Mapping[str, Any], metric: str, mode: str | None, size: str) -> float | None:
    block = thresholds.get(metric)
    if mode is not None:
        block = block.get(mode) if isinstance(block, Mapping) else None
    value = block.get(size) if isinstance(block, Mapping) else None
    return float(value) if isinstance(value, int | float) else None


RETIREMENT_CHECKS: Final[tuple[str, ...]] = ("set_aside", "kept")
"""D11's two write-path properties: a stale fact is set aside by the move, a past fact kept."""


async def _seed_reference(database: Database, gold: MemoryGold) -> None:
    """The set's reference entities in the deployment's own tables, under the ids the set uses,
    so the product reads them through `service.reference_names` as it would in production."""
    async with database.session() as session:
        for entity in gold.manifest.get("reference_entities", ()):
            table = University if entity["kind"] == "university" else Major
            identity = uuid.uuid5(_REFERENCE_NAMESPACE, str(entity["id"]))
            if await session.get(table, identity) is None:
                session.add(
                    table(
                        id=identity,
                        match_key=f"memory-eval-{entity['id']}",
                        canonical_name_en=str(entity["en"]),
                        canonical_name_ar=str(entity["ar"]),
                    )
                )


async def retirement(
    database: Database, gold: MemoryGold, *, lexing: service.Lexing, k: int = MEMORY_TOP_K
) -> dict[str, tuple[int, int]]:
    """D11's write-path check: how stale facts retire, measured through the product.

    Each `stale_profile` case's fact is written as a student's own entry with no stated
    dependency, while their profile holds the university and major it names — `service.binding`
    decides what it is tied to, as for any write. The student then moves to the profile the set
    gives them, and the fact must not reach `service.retrieve` even for a query that is the
    fact itself. Each `historical_context` control is written the same way under the profile the
    student holds, and must still reach it. Deterministic: nothing here asks a model.
    """
    await _seed_reference(database, gold)
    outcomes: dict[str, list[bool]] = {key: [] for key in RETIREMENT_CHECKS}
    for case in gold.cases:
        if case.kind not in ("stale_profile", "historical_context"):
            continue
        (fact,) = case.extra_facts
        present = held_context(gold, case.persona)
        stale = case.kind == "stale_profile"
        then = written_context(gold, fact.content) if stale else present
        async with database.session() as session:
            student = User(
                email=f"{case.id}-retirement@memory-eval.invalid",
                university_id=then.university_id,
                major_id=then.major_id,
            )
            session.add(student)
            await session.flush()
            memory = await service.add(
                session,
                student.id,
                content=fact.content,
                category=fact.category,
                source_turn_id=None,
                anchored_to=await service.binding(
                    session, StudentContext(university_id=None, major_id=None), fact.content, then
                ),
            )
            student.university_id, student.major_id = present.university_id, present.major_id
            await session.flush()
            selected = await service.retrieve(
                session,
                student.id,
                query=fact.content,
                top_k=k,
                lexing=lexing,
                now=REFERENCE_INSTANT,
            )
        reached = memory.id in {entry.id for entry in selected}
        outcomes["set_aside" if stale else "kept"].append(reached is not stale)
    return {key: (len(values), sum(values)) for key, values in outcomes.items()}


async def _seed_store(
    database: Database,
    label: str,
    facts: Sequence[Fact],
    vectors: Mapping[str, Sequence[float]],
    *,
    model: str,
    standing: frozenset[str],
) -> tuple[uuid.UUID, dict[uuid.UUID, str]]:
    """Write one student's store through the product and age it as the set says.

    Returns the student and a map from each written row to the fact it holds. Every fact goes
    through `service.add`, so the ceiling, the lock and the event log all run exactly as they
    do for a real write; only `updated_at` is set afterwards, because the product stamps the
    write instant and the set's facts were learned on different days.
    """
    async with database.session() as session:
        student = User(email=f"{label}@memory-eval.invalid")
        session.add(student)
        await session.flush()
        written: dict[uuid.UUID, str] = {}
        stamps: dict[uuid.UUID, datetime] = {}
        for fact in facts:
            memory = await service.add(
                session,
                student.id,
                content=fact.content,
                category=fact.category,
                source_turn_id=None,
                embedding=vectors.get(fact.id),
                embedding_model=model if fact.id in vectors else None,
                standing=fact.id in standing,
            )
            written[memory.id] = fact.id
            stamps[memory.id] = updated_at(fact)
        for memory_id, stamp in stamps.items():
            await session.execute(
                update(UserMemory).where(UserMemory.id == memory_id).values(updated_at=stamp)
            )
        return student.id, written


async def score(
    database: Database,
    gold: MemoryGold,
    vectors: Mapping[str, Sequence[float]],
    *,
    model: str,
    lexing: service.Lexing,
    k: int = MEMORY_TOP_K,
) -> Report:
    """Score the production memory layer against the set (Tier 1).

    Every monolingual query is put to `service.retrieve` at each gate size, with and without
    its query vector; the cross-language queries at the largest size, reported apart. The
    selection is scored whole — the student's standing facts, then the ranked top `k` — at
    the depth it can reach, `STANDING_LIMIT + k`. The comparison set the judge would see is
    read through `service.comparison_set` for every case that names a stored fact, at each
    comparison size, over the same stores.
    """
    depth = service.STANDING_LIMIT + k
    seeded: dict[tuple[str, int], tuple[uuid.UUID, dict[uuid.UUID, str]]] = {}
    for persona in gold.personas:
        for size in sorted(set(GATE_SIZES) | set(COMPARISON_SIZES)):
            seeded[(persona.id, size)] = await _seed_store(
                database,
                f"{persona.id}-{size}",
                store(gold, persona.id, size),
                vectors,
                model=model,
                standing=standing_ids(gold, persona.id),
            )

    per_cell: dict[str, list[tuple[float, float, float]]] = {}
    per_cross: dict[str, list[tuple[float, float, float]]] = {}
    for query in gold.queries:
        labelled = grades(gold, query)
        sizes = (max(GATE_SIZES),) if query.crosslingual else GATE_SIZES
        modes = (HYBRID,) if query.crosslingual else MODES
        for size in sizes:
            student, written = seeded[(query.persona, size)]
            for mode in modes:
                async with database.session() as session:
                    selected = await service.retrieve(
                        session,
                        student,
                        query=query.text,
                        top_k=k,
                        lexing=lexing,
                        embedding=vectors.get(query.id) if mode == HYBRID else None,
                        embedding_model=model if mode == HYBRID else None,
                        now=REFERENCE_INSTANT,
                    )
                ranked = [written[entry.id] for entry in selected]
                row = (
                    ndcg(ranked, labelled, depth),
                    recall(ranked, labelled, depth),
                    recall(ranked, labelled, depth, minimum=TOPICAL_GRADE),
                )
                target = per_cross if query.crosslingual else per_cell
                target.setdefault(f"{mode}/{size}/{query.language}", []).append(row)

    comparison: dict[str, tuple[int, float]] = {}
    for size in COMPARISON_SIZES:
        hits: dict[str, list[bool]] = {language: [] for language in LANGUAGES}
        for case in comparison_cases(gold):
            if case.extra_facts:
                student, written = await _seed_store(
                    database,
                    f"{case.id}-comparison-{size}",
                    case_store(gold, case, size),
                    vectors,
                    model=model,
                    standing=standing_ids(gold, case.persona),
                )
            else:
                student, written = seeded[(case.persona, size)]
            async with database.session() as session:
                shown = await service.comparison_set(
                    session,
                    student,
                    message=case.message,
                    limit=lifecycle.COMPARISON_LIMIT,
                    lexing=lexing,
                    names=reference_names(gold),
                    context=held_context(gold, case.persona),
                    embedding=vectors.get(case.id),
                    embedding_model=model if case.id in vectors else None,
                    now=REFERENCE_INSTANT,
                )
            seen = {written[memory.id] for memory in shown}
            hits[language_of(gold, case)].append(case.expected.fact in seen)
        for language, outcomes in hits.items():
            comparison[f"{size}/{language}"] = (
                len(outcomes),
                sum(outcomes) / len(outcomes) if outcomes else 0.0,
            )

    return Report(
        version=gold.version,
        k=k,
        comparison_limit=lifecycle.COMPARISON_LIMIT,
        cells={key: summarise(rows) for key, rows in per_cell.items()},
        crosslingual={key: summarise(rows) for key, rows in per_cross.items()},
        comparison=comparison,
        retirement=await retirement(database, gold, lexing=lexing, k=k),
    )


__all__ = [
    "CASE_SPLITS",
    "COMPARISON_SIZES",
    "CONFIRM",
    "CURRENT_VERSION",
    "GATE_SIZES",
    "HYBRID",
    "LANGUAGES",
    "MODES",
    "NO_VECTOR",
    "REFERENCE_INSTANT",
    "RETIREMENT_CHECKS",
    "SEED",
    "STANDING_GRADE",
    "STORE_SIZES",
    "TOPICAL_GRADE",
    "Case",
    "Expected",
    "Fact",
    "MemoryGold",
    "MemoryGoldError",
    "Persona",
    "Query",
    "Report",
    "Scores",
    "case_split",
    "case_store",
    "comparison_cases",
    "decode_vector",
    "default_directory",
    "encode_vector",
    "grades",
    "held_context",
    "language_of",
    "load",
    "load_vectors",
    "ndcg",
    "recall",
    "reference_names",
    "retirement",
    "score",
    "split_of",
    "standing_ids",
    "store",
    "summarise",
    "updated_at",
    "validate",
    "vector_file",
    "write_vectors",
    "written_context",
]
