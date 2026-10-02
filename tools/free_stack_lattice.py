"""The language-agnostic decision's sources, configurations and pages (C4 close-out).

`eval/papers/FREE_STACK_LANGUAGE_AGNOSTIC_PREREGISTRATION.md` §4 defines everything here; this
module is that section as code, and changing it is a deviation.

**A source is a provider asked in one language.** The held-out round asked OpenAlex and DOAJ an
Arabic question in Arabic and the other four providers in the router's English terms; the
`english` arm (`tools.free_stack_v2.ask_english`) asks OpenAlex and DOAJ in English too. So an
Arabic question has up to eight recorded lists — `openalex-ar`, `doaj-ar`, and the six `-en` ones
— and an English question has the six `-en` lists, each provider asked as the student wrote.
Naming them apart is what lets one replay fuse `openalex-ar` beside `openalex-en`, which a plan
that consults a provider once cannot say.

**A configuration is which sources are fused, with a fallback.** Its page for a query is the
fusion of its primary sources that were measured for that query, or — where none was, because the
router supplied no English terms and so no `-en` list exists — of its fallback sources. Every
configuration in a family shares one fallback, so a query without an English representation cannot
separate them.

**Replay, not re-asking.** Every page here is `Replay.order` over lists that were recorded once,
which is what makes 129 configurations affordable: the providers are asked eight times per query,
not 129 times. The replay is the production ordering (`tests/tools/test_free_stack_replay.py`
proves it against the real ranking stage on Postgres).
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from tools import free_stack_data as data
from tools.free_stack_data import Cell, QueryRecord, Replay
from tools.free_stack_trace import MEASURED

EN_SOURCES: Final[tuple[str, ...]] = (
    "openalex-en",
    "doaj-en",
    "crossref-en",
    "pubmed-en",
    "springer-en",
    "arxiv-en",
)
"""The six providers asked in English: for an English question as written, for an Arabic one in the
router's English terms."""

AR_SOURCES: Final[tuple[str, ...]] = ("openalex-ar", "doaj-ar")
"""The two providers that can be asked in Arabic — the Arabic-native surfaces of §10.7.1."""

ADDED_SOURCES: Final[tuple[str, ...]] = (
    "core-en",
    "core-ar",
    "semanticscholar-en",
    "semanticscholar-ar",
)
"""CORE and Semantic Scholar, each asked in English and in Arabic
(`FREE_STACK_CORE_S2_PREREGISTRATION.md` §4). Kept apart from `EN_SOURCES` and `AR_SOURCES` because
the C4 lattice is defined over the original six providers and its decision is reproduced from that
definition; the larger family is
`tools.free_stack_explore`'s."""

SOURCES: Final[tuple[str, ...]] = (*AR_SOURCES, *EN_SOURCES, *ADDED_SOURCES)

WEIGHTS: Final[Mapping[str, float]] = dict.fromkeys(SOURCES, 1.0)
"""Equal weights, as shipped: under rank decay a lower weight is a silent removal (`plans.py`)."""

FALLBACKS: Final[tuple[frozenset[str], ...]] = (
    frozenset({"openalex-ar", "doaj-ar"}),
    frozenset({"openalex-ar"}),
)
"""The two fallbacks the lattice crosses: what is asked of a question with no English terms."""


@dataclass(frozen=True, slots=True)
class Config:
    """One retrieval configuration: the sources fused, and what stands in when none answered."""

    name: str
    primary: frozenset[str]
    fallback: frozenset[str] = frozenset()
    gated: bool = False
    """Whether the language check production ran until C4 is applied (`Replay.order`'s
    `language_gate`). Only A0 — the plan as shipped when the held-out round was measured."""

    @property
    def sources(self) -> frozenset[str]:
        """Every source this configuration can ask of some question."""
        return self.primary | self.fallback

    @property
    def size(self) -> int:
        """How many distinct providers it consults, the quantity §6's simplicity rule minimises."""
        return len({source.rsplit("-", 1)[0] for source in self.primary})


def _named(
    name: str, primary: Iterable[str], *, gated: bool = False, fallback: bool = True
) -> Config:
    return Config(
        name=name,
        primary=frozenset(primary),
        fallback=FALLBACKS[0] if fallback else frozenset(),
        gated=gated,
    )


NAMED: Final[Mapping[str, Config]] = {
    config.name: config
    for config in (
        # The plan as shipped when the held-out round was measured, under the language check it had.
        _named("A0", ("openalex-ar", "doaj-ar", "crossref-en"), gated=True, fallback=False),
        # The same three providers with the check off: isolates what the check cost.
        _named("A5", ("openalex-ar", "doaj-ar", "crossref-en"), fallback=False),
        # The English representation, one provider and then more.
        _named("A1", ("openalex-en",)),
        _named("A2", ("openalex-en", "crossref-en")),
        _named("A3", ("openalex-en", "doaj-en", "crossref-en", "arxiv-en", "springer-en")),
        # English first plus the Arabic-native OpenAlex as a side channel.
        _named("A4", ("openalex-en", "crossref-en", "openalex-ar")),
    )
}
"""The five contrasts' configurations (§4). A1–A4 fall back to the two Arabic-native sources."""

CONFIRMATORY: Final[tuple[str, ...]] = ("A5", "A1", "A2", "A3", "A4")
"""Each is contrasted with A0."""


def subsets(sources: Sequence[str]) -> Iterable[tuple[str, ...]]:
    """Every non-empty subset, in a stable order."""
    for size in range(1, len(sources) + 1):
        yield from itertools.combinations(sources, size)


def lattice() -> tuple[Config, ...]:
    """Every primary subset of the six `-en` sources crossed with the two fallbacks: 126 pages."""
    configs: list[Config] = []
    for index, fallback in enumerate(FALLBACKS):
        for subset in subsets(EN_SOURCES):
            configs.append(
                Config(
                    name=f"L{index}:{'+'.join(source.removesuffix('-en') for source in subset)}",
                    primary=frozenset(subset),
                    fallback=fallback,
                )
            )
    return tuple(configs)


EXTENSIONS: Final[Mapping[str, Config]] = {
    f"A4+{source}": Config(
        name=f"A4+{source}",
        primary=NAMED["A4"].primary | {source},
        fallback=FALLBACKS[0],
    )
    for source in ("doaj-en", "doaj-ar", "arxiv-en", "springer-en", "pubmed-en")
}
"""The winning hybrid with one more source each (pre-registration deviation L10).

Added after the reranked results showed DOAJ positive beside OpenAlex and Crossref on the reranked
page while the hybrid, which has no DOAJ, was best: a provider parked on the strength of a result in
another configuration is parked on nothing. Each is the chosen configuration plus one source, scored
by the same rule, so a provider stays parked only if adding it to the plan that ships does not
help."""


def everything() -> tuple[Config, ...]:
    """The lattice, the named configurations and the extensions: every page a query is scored on."""
    return (*NAMED.values(), *EXTENSIONS.values(), *lattice())


def source_cells(record: QueryRecord) -> dict[str, Cell]:
    """A query's recorded lists, named by source.

    An Arabic question's `after` arm asked OpenAlex and DOAJ in Arabic and the rest in English; its
    `english` arm asked OpenAlex and DOAJ in English. An English question's `after` arm asked all
    six as written. A list that was not asked (no English terms, no credential) is absent, and a
    list that was asked but not answered is present and `measured` is false — the two are different
    facts and `page` treats them alike only where production does.
    """
    after = record.cells("after")
    english = record.cells("english")
    cells: dict[str, Cell] = {}
    for arm, suffix in (("added-en", "en"), ("added-ar", "ar")):
        for provider, cell in record.cells(arm).items():
            cells[f"{provider}-{suffix}"] = cell
    if record.language == "ar":
        for provider in ("openalex", "doaj"):
            if provider in after:
                cells[f"{provider}-ar"] = after[provider]
            if provider in english:
                cells[f"{provider}-en"] = english[provider]
        for provider in ("crossref", "pubmed", "springer", "arxiv"):
            if provider in after:
                cells[f"{provider}-en"] = after[provider]
    else:
        for provider in data.PROVIDERS:
            if provider in after:
                cells[f"{provider}-en"] = after[provider]
    return cells


FAMILY_PREFIX: Final = "F:"
"""Names of configurations of the larger family (`tools.free_stack_explore`): `F:` and the sorted
sources, `F:crossref-en+openalex-ar+openalex-en`. A name that carries its own definition can be
passed to the ranking stage and read back from a ranked file without a registry."""


def family_config(sources: Iterable[str]) -> Config:
    """The configuration that fuses exactly `sources`, falling back to the Arabic-native OpenAlex.

    The fallback is shared by every configuration of the family, as in C4's (§5): a query with no
    English terms has no `-en` list, and giving every configuration the same stand-in means it
    cannot separate them except through an `-ar` source. English questions have no `openalex-ar`
    list, so for them the fallback is empty by itself.
    """
    chosen = frozenset(sources)
    unknown = chosen - set(SOURCES)
    if not chosen or unknown:
        raise ValueError(f"not a set of sources: {sorted(unknown) or 'empty'}")
    return Config(
        name=FAMILY_PREFIX + "+".join(sorted(chosen)),
        primary=chosen,
        fallback=frozenset({"openalex-ar"}),
    )


def lookup(name: str) -> Config:
    """A configuration by name: a named, extension or lattice one, or a family one by definition."""
    if name.startswith(FAMILY_PREFIX):
        return family_config(name.removeprefix(FAMILY_PREFIX).split("+"))
    known = {config.name: config for config in everything()}
    try:
        return known[name]
    except KeyError:
        raise ValueError(f"no such configuration: {name!r}") from None


def measured(cells: Mapping[str, Cell], names: Iterable[str]) -> tuple[str, ...]:
    """The named sources that were asked and answered, in `SOURCES`' order."""
    wanted = set(names)
    return tuple(
        name
        for name in SOURCES
        if name in wanted and name in cells and cells[name].outcome in MEASURED
    )


def page(
    config: Config, cells: Mapping[str, Cell], replay: Replay, *, depth: int = data.PAGE
) -> list[str] | None:
    """`config`'s page for one query, or `None` where it has no page at all.

    The primary sources that were measured, fused; where none was, the fallback's. A page can be
    empty and still be a page (a provider answered with nothing); `None` means nothing was asked
    that this configuration could use, which is a missing observation and not a zero.
    """
    chosen = measured(cells, config.primary) or measured(cells, config.fallback)
    if not chosen:
        return None
    ordered = replay.order(chosen, WEIGHTS, language_gate=config.gated)
    return [item.key for item in ordered][:depth]


def pages(
    record: QueryRecord,
    configs: Iterable[Config],
    *,
    now_year: int,
    depth: int = data.PAGE,
) -> dict[str, list[str] | None]:
    """Every configuration's page for one query, from one replay."""
    cells = source_cells(record)
    replay = Replay(cells, language=record.asked_language, now_year=now_year)
    return {config.name: page(config, cells, replay, depth=depth) for config in configs}


def keys_on_pages(
    record: QueryRecord, configs: Iterable[Config], *, now_year: int, depth: int = data.PAGE
) -> set[str]:
    """The works any of `configs` could put on this query's page: what has to be graded."""
    found: set[str] = set()
    for keys in pages(record, configs, now_year=now_year, depth=depth).values():
        if keys:
            found.update(keys)
    return found


__all__ = [
    "ADDED_SOURCES",
    "AR_SOURCES",
    "CONFIRMATORY",
    "EN_SOURCES",
    "EXTENSIONS",
    "FALLBACKS",
    "FAMILY_PREFIX",
    "NAMED",
    "SOURCES",
    "WEIGHTS",
    "Config",
    "everything",
    "family_config",
    "keys_on_pages",
    "lattice",
    "lookup",
    "measured",
    "page",
    "pages",
    "source_cells",
    "subsets",
]
