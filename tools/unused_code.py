"""The dead-code lint rule (§8.9).

`AGENTS.md` §8.9 forbids dead or unused code repository-wide — "unused imports, variables,
functions, classes, and modules; unreachable branches; commented-out blocks; superseded or
orphaned files; and anything else nothing references or executes" — and adds the part that
makes it a rule rather than a preference: *"pre-existing" is not a resolution, and "it's
harmless" is not a resolution either.* Until this rule existed, only half of that was
mechanical. `ruff` (`E`/`W`/`F`/`I`/`N`/`UP`/`B`/`A`/`C4`/`T20`/`SIM`/`TID`/`PTH`/`RUF`)
reports an unused **import** and an unused **local**, and nothing at all reports an
unreferenced *definition*: a function, a method, a property or a class no caller reaches
passed lint, passed `mypy --strict` (which checks that a signature is well-typed, never
that anyone calls it) and stayed. §8.9 is therefore enforced here, on `vulture` (MIT,
`vulture>=2.16` in the `dev` group), which is the analyser built for exactly that job.

**What the rule reports, and what it deliberately leaves alone.** Findings are restricted to
the four kinds §8.9 names as code: `class`, `function`, `method` and `property`. Vulture's
`variable` and `attribute` findings are not reported, and that is a measurement rather than
a preference. Over this repository's four production roots at 60% confidence it reports 261
variables and 49 attributes, and the reasons are structural:

- **A variable** is a name assigned and not read in the scope it was assigned in, which is
  `ruff`'s `F841` and already fails the build. Vulture's own `variable` class also carries
  every field of every settings model and dataclass, read by `pydantic-settings` or by the
  generated `__init__` and by nothing visible as an assignment.
- **An attribute** is an instance store vulture never sees read again, and in this codebase
  that is almost always a write whose reader is outside the source: an ORM column
  (`request.closed_at`, `attachment.ingested_at`, `publication.decision_note` — declared
  `Mapped[...]` in `models.py` and read back by SQL or by a response model), a `docling`
  pipeline option (`options.do_ocr`), a `python-docx`/`openpyxl`/`python-pptx` property that
  is serialised into the output file, a `zipfile` entry's compression, a `socketserver`
  flag, or an `x.attr += 1` counter read back through a JSON key
  (`record.queued_events` → `turn.get("queued_events")`).

  Each of those 49 sites was read while this rule was written. 48 are writes of exactly the
  kinds above; the one that was not — `ResearchBudget.refused_this_round`, written in three
  refusal branches, reset every round, and read only by its own test — was deleted under
  §8.9 rather than listed here. So the class is excluded from the gate *and* the exclusion is
  checked rather than assumed: everything vulture reports as a variable or an attribute is
  either a defect `ruff` already fails on or a name a library reads.

**The allow-list is data, and it is narrow.** `ALLOWANCES` names the things vulture cannot
see: framework hooks and names reached by a string. Every entry fixes one path, one name and
one kind, with the reason the name is reached without a static reference, and a comment
stating the evidence. It is deliberately not a pattern list — a glob would let a whole
family of names through on the strength of one argument — so a new hook in a new file fails
the build and is added by hand, which is the moment the reviewer reads it. `DEFERRALS` is a
separate structure and carries findings that are *not* excuses: definitions this rule
reports as dead whose only removal path runs through a file another workstream owns. They
are printed on every run rather than suppressed, and an entry that stops matching a finding
fails the build so it cannot outlive the code it describes.

**A name is not a reach, and vulture cannot tell them apart.** Vulture counts every occurrence
of a spelling as a use of every definition spelled that way, so a local variable, a parameter or
a dict named `document_of` anywhere in the scanned roots keeps a dead `GoldSet.document_of`
alive. A method or a property is reached only as `obj.name` (or by `getattr(obj, "name")`), so
for those two kinds the rule also asks the question vulture does not: is the name ever accessed
as an attribute? A definition nothing accesses is reported even though vulture passed it.
Measured the first time this ran, that was seventeen definitions: four with no reference at all,
and thirteen reached by nothing but their own tests or a framework's dispatch — among them
`GoldSet.document_of`, hidden by a local variable of that name in `tools/stop_pilot_report.py`.
It is still a check by name: two classes that share a method name cover for each other
(`TriageScore.recall` is reached because other classes have a `recall`), and closing that needs
the type information `mypy` has, not an AST walk. What it removes is the far commoner cover, a
bare variable, which is not even the same kind of name.

Two failure modes that a bare invocation of vulture would leave open are closed here, in the
same shape `tools/model_experience` closes its own:

1. **A missing analyser fails, it does not skip.** `tests/eulen/knowledge/ingestion/conftest.py`'s
   `require_module` skips locally and fails in CI, and that is right for a *test*: a test that
   cannot run is a skip in a developer's shell and a defect on the build that gates a merge.
   This is not a test. It is a lint rule, its whole output is its findings, and a rule that
   exits 0 because its analyser is absent is a rule that has quietly stopped enforcing
   anything — the exact failure §8.9 and `require_module`'s own docstring name. So a
   `vulture` that cannot be imported is a failure with the command to fix it, in CI and on a
   developer's machine alike.
2. **A stale allowance fails.** An entry that no longer suppresses a finding is a claim
   about the code that has stopped being true — the reference it describes has moved, been
   deleted or been renamed — and leaving it would mean the allow-list can only grow. The
   same reasoning `tools/model_experience` records for a glob that matches nothing.

**Why the analyser is imported lazily.** `vulture` ships no `py.typed` marker, and the
convention for that in this repository is a narrowed `[[tool.mypy.overrides]]` entry. This
module instead resolves it through `importlib` at call time, for a reason that is about the
rule rather than about typing: a module-level `import vulture` fails with a traceback before
the rule can say *what* is missing or how to get it, and it would make the missing-analyser
path below unreachable. The lazy import is what lets the rule report the one condition it is
built to report.

Migrations are excluded — `eulen/data/migrations/versions/**` — because Alembic reaches
`upgrade`/`downgrade` by name and every module there is a false positive by construction.

Run it directly (`uv run python -m tools.unused_code`) or through `pre-commit`; CI runs it
in the lint job beside `tools/model_experience`.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from fnmatch import fnmatch
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from types import ModuleType
from typing import Final

SCAN_ROOTS: Final[tuple[str, ...]] = ("config", "eulen", "tools", "vendors")
"""What is scanned: the four roots `[tool.mypy] files` checks, less `tests`.

`vendors/` is here for the reason `pyproject.toml` gives for putting it in `mypy`'s file
list — it is Python this repository ships, and a dead definition in a third-party
integration is as costly as one in `eulen/`. `tests/` is not: a fixture or helper reached
by no test is a finding about the suite rather than about shipped code, and scanning it
would put every module-scoped test helper in front of the reviewer of a lint rule.
"""

EXCLUDED_PATHS: Final[tuple[str, ...]] = ("*/migrations/*",)
"""Alembic's `versions/` tree, excluded by vulture's own path glob.

Its modules define `upgrade` and `downgrade` and nothing calls either by name — the
migration runner resolves them through the revision graph — so every one of them is a
false positive, and the measured set was all false positives.
"""

MIN_CONFIDENCE: Final = 60
"""The confidence floor a finding must reach to fail the build.

Vulture's own default, and the level the evaluator measured: at 100 only four findings
remain, all of them parameters of a framework-called function, and at 80 the definition
count does not fall — the definitions it reports are reported at 60 and are reached by
nothing, which is what 60 means for a definition (a name defined and never read anywhere
vulture scanned). Below 60 the report fills with names whose only reader is a decorator or a
library, which is the noise the allow-list would have to absorb.
"""

REPORTED_KINDS: Final[frozenset[str]] = frozenset({"class", "function", "method", "property"})
"""The vulture item kinds this rule fails on. See the module docstring for why `variable`
and `attribute` are not among them."""

ATTRIBUTE_REACHED_KINDS: Final[frozenset[str]] = frozenset({"method", "property"})
"""The kinds only an attribute access can reach, so a bare name of the same spelling is no use.

A `function` or a `class` is reached by a bare name (or imported under it), so vulture's reading
is right for them; a `method` or a `property` is `obj.name`, and nothing else."""

NAME_LOOKUPS: Final[frozenset[str]] = frozenset({"getattr", "hasattr", "setattr", "delattr"})
"""The builtins whose second argument, written as a string, reaches an attribute by name."""

IGNORED_DECORATORS: Final[tuple[str, ...]] = (
    "@router.*",  # FastAPI: `@router.get(...)`, `@router.post(...)` — reached by the router.
    "@internal_router.*",  # FastAPI: the operator-only router, reached the same way.
    "@model_validator",  # Pydantic v2 calls it from the model's own construction path.
)
"""Decorator patterns whose functions vulture is told to leave out of its definitions.

Each entry is a decorator that *is* the reference. A FastAPI handler decorated
`@router.get(...)` is registered on the router object at import time and reached by the
framework's request dispatch, so no call site exists anywhere in this repository and never
will; the same is true of a Pydantic validator, which the model's generated `__init__`
calls by name. Patterns rather than exact names because the two routers are the two
`APIRouter` instances the application assembles and every HTTP verb is used on them — a
list of the verbs would be a list that goes stale the first time a route is added, which is
the opposite of what this file is for.

Deliberately absent: `@property`, `@staticmethod`, `@classmethod` and `@override`. These
*do* have a callable path vulture can follow — a property is read, a static method is
called on its class — so ignoring them would hide a genuinely unreachable definition of
exactly the kind §8.9 is about. Where one of them is reached only by a framework (a
Pydantic `classmethod` settings hook, say), it is named in `ALLOWANCES` instead: one hook,
one name, one reason, rather than a family of names let through on a decorator.
"""


@dataclass(frozen=True, slots=True)
class Violation:
    """One rule failure, rendered as a compiler-style line so an editor can jump to it."""

    path: Path
    message: str
    line: int = 0

    def render(self) -> str:
        location = f"{self.path.as_posix()}:{self.line}" if self.line else self.path.as_posix()
        return f"{location}: {self.message}"


@dataclass(frozen=True, slots=True)
class Allowance:
    """One name vulture cannot see the reference to: a framework hook or a dynamic dispatch.

    `path` is repository-relative and exact, `kind` is the vulture item kind it applies to,
    and `reason` says why the name is reached. Pinning all three is what keeps the list
    narrow: an allowance covers the definition it was written for and nothing else, so a
    new hook is a new entry rather than an inherited exemption.
    """

    path: str
    name: str
    kind: str
    reason: str


@dataclass(frozen=True, slots=True)
class Deferral:
    """A finding this rule reports and cannot remove, with the workstream that owns it.

    Not an allowance: nothing here is hidden from the rule. Each entry is a definition whose
    only removal path is a file another workstream holds, so it is printed on every run —
    the deferral is loud and temporary rather than silent — and it fails the build the moment
    it stops matching a finding, so it cannot survive the deletion it is waiting for.
    """

    path: str
    name: str
    kind: str
    owner: str
    reason: str


ALLOWANCES: Final[tuple[Allowance, ...]] = (
    # Pydantic Settings calls this hook by name from the class it is defined on; the method
    # name is the interface, and no call site exists to find (`config/base.py`'s own
    # docstring on it records the same thing).
    Allowance(
        path="config/base.py",
        name="settings_customise_sources",
        kind="method",
        reason="`pydantic-settings` invokes it by name to build the sources list",
    ),
    # Reached by uvicorn's import string, not by a call: `Procfile:53` and `railway.json:7`
    # both start `uvicorn eulen.main:create_app --factory`, and `eulen/main.py`'s docstring
    # states that the factory exists precisely so there is no module-level `app`.
    Allowance(
        path="eulen/main.py",
        name="create_app",
        kind="function",
        reason="the ASGI factory uvicorn imports by string (`eulen.main:create_app`)",
    ),
    # Pydantic v2 calls `model_post_init` from `__pydantic_post_init__` on every
    # construction of `ChartSpec`; the body is the cross-field validation, so the model is
    # the only caller and it is generated.
    Allowance(
        path="eulen/workspace/diagrams.py",
        name="model_post_init",
        kind="method",
        reason="Pydantic v2's model hook, called by the generated constructor",
    ),
    # `http.server` dispatches by method name (`do_<COMMAND>`), and `log_message` is its
    # own logging seam — both are only ever reached from `BaseHTTPRequestHandler.handle`.
    Allowance(
        path="tools/collector.py",
        name="do_POST",
        kind="method",
        reason="`BaseHTTPRequestHandler` dispatches the request to `do_<COMMAND>`",
    ),
    Allowance(
        path="tools/collector.py",
        name="log_message",
        kind="method",
        reason="`BaseHTTPRequestHandler`'s logging hook, overridden to stay quiet",
    ),
    # `HTMLParser.feed` calls these three by name as it walks the document; `parse_page`
    # constructs the parser and feeds it, which is the only entry point.
    Allowance(
        path="tools/identity_bakeoff/flows.py",
        name="handle_starttag",
        kind="method",
        reason="`HTMLParser.feed` dispatch",
    ),
    Allowance(
        path="tools/identity_bakeoff/flows.py",
        name="handle_endtag",
        kind="method",
        reason="`HTMLParser.feed` dispatch",
    ),
    Allowance(
        path="tools/identity_bakeoff/flows.py",
        name="handle_data",
        kind="method",
        reason="`HTMLParser.feed` dispatch",
    ),
    # The mock provider host: same `http.server` dispatch as the collector above.
    Allowance(
        path="tools/identity_bakeoff/mock_providers.py",
        name="do_GET",
        kind="method",
        reason="`BaseHTTPRequestHandler` dispatches the request to `do_<COMMAND>`",
    ),
    Allowance(
        path="tools/identity_bakeoff/mock_providers.py",
        name="do_POST",
        kind="method",
        reason="`BaseHTTPRequestHandler` dispatches the request to `do_<COMMAND>`",
    ),
    Allowance(
        path="tools/identity_bakeoff/mock_providers.py",
        name="log_message",
        kind="method",
        reason="`BaseHTTPRequestHandler`'s logging hook, overridden to stay quiet",
    ),
    # Dispatch by name: `MockProviders.handle` builds the method name from the host
    # (`getattr(self, f"_route_{provider}"`), and `PROVIDER_OF_HOST` is what supplies
    # `provider`. Each of the six values that mapping can produce is named here, so the
    # allowance covers the six routes and not "anything starting with `_route_`".
    Allowance(
        path="tools/identity_bakeoff/mock_providers.py",
        name="_route_google",
        kind="method",
        reason='`getattr(self, f"_route_{provider}")` in `handle`',
    ),
    Allowance(
        path="tools/identity_bakeoff/mock_providers.py",
        name="_route_apple",
        kind="method",
        reason='`getattr(self, f"_route_{provider}")` in `handle`',
    ),
    Allowance(
        path="tools/identity_bakeoff/mock_providers.py",
        name="_route_facebook",
        kind="method",
        reason='`getattr(self, f"_route_{provider}")` in `handle`',
    ),
    Allowance(
        path="tools/identity_bakeoff/mock_providers.py",
        name="_route_microsoft",
        kind="method",
        reason='`getattr(self, f"_route_{provider}")` in `handle`',
    ),
    Allowance(
        path="tools/identity_bakeoff/mock_providers.py",
        name="_route_x",
        kind="method",
        reason='`getattr(self, f"_route_{provider}")` in `handle`',
    ),
    Allowance(
        path="tools/identity_bakeoff/mock_providers.py",
        name="_route_turnstile",
        kind="method",
        reason='`getattr(self, f"_route_{provider}")` in `handle`',
    ),
    # The three below are the calibration's test-facing seams, and each is the *only*
    # reader of a committed artifact: `eval/economics/calibration.env` (the serving
    # configuration a record was measured under) and `eval/economics/holds/reconciled.json`
    # (the §25.2 reconciliation registry, whose entries each name a proof the suite runs).
    # Their docstrings state that the suite is the reader, `OPERATIONS.md:1153` names
    # `_model_facing_surface` as the thing that recomputes a reconciled module's surface,
    # and `eval/economics/holds/reconciled.json` names it again — so they are reached
    # without a caller *in the scanned set* rather than unused.
    Allowance(
        path="tools/economics_calibration.py",
        name="declared_configuration",
        kind="function",
        reason="reads `calibration.env` for the suite that checks a record against it",
    ),
    Allowance(
        path="tools/economics_calibration.py",
        name="reconciliations",
        kind="function",
        reason="reads `reconciled.json` for the suite that executes each entry's proof",
    ),
    Allowance(
        path="tools/economics_calibration.py",
        name="_model_facing_surface",
        kind="function",
        reason="recomputes a reconciled module's model-facing digest, for that proof",
    ),
    # The circuit breaker's state, read after `allow`/`record` have been exercised: the
    # tests assert that three rate-limited outcomes open the breaker for a provider, and
    # there is no other way to observe it (`allow` mutates the probing set as it answers).
    Allowance(
        path="tools/free_stack_trace.py",
        name="is_open",
        kind="method",
        reason="the only observation of the breaker's open state; `allow` mutates as it reads",
    ),
    # The same reading of a breaker, in the admission controller production runs:
    # `tests/eulen/inference/test_admission.py` (18 assertions), `test_metered.py` and
    # `test_reported.py` drive the breaker through open/half-open/closed and assert the
    # state it is in. No route reads it — a diagnostic accessor, which is why it is kept
    # rather than deleted, and why it is named here rather than passed over.
    Allowance(
        path="eulen/inference/admission.py",
        name="breaker_state",
        kind="method",
        reason="the only observation of the breaker's state; the tests assert transitions",
    ),
    # §10.7.2's metered cost line: the counter behind it is incremented once per billed
    # OpenAlex search and read by the suite that pins "one rung, one billed call". Nothing
    # in `eulen/` reads it today, and that is reported rather than papered over: deleting it
    # would remove the only record of a cost the architecture meters (§18.9 Group F), and
    # wiring it into a report is a feature this rule has no business inventing.
    Allowance(
        path="eulen/knowledge/external/providers/openalex.py",
        name="searches",
        kind="property",
        reason="the billed-search counter §10.7.2 records; read by the suite that pins it",
    ),
    # The five below are found by the attribute check, not by vulture: a variable or argument of
    # the same spelling kept vulture from reporting each, and nothing accesses any of them as an
    # attribute. Each is kept for a reason that is written down rather than assumed.
    #
    # The notification channel's replay, as a list. The live stream is `StreamHub.follow` over
    # `NotificationStream.key` (`GET /v1/events`, `Last-Event-ID`); this is how a suite reads
    # what a job published to a student without opening a stream, and nothing else observes it.
    Allowance(
        path="eulen/chat/streaming.py",
        name="since",
        kind="method",
        reason="the suite's reader of what was published to a student's channel",
    ),
    # What the application wiring registered with `/health/ready`. `evaluate` returns the same
    # names but runs every configured probe to do it, which is the thing the registration tests
    # are not about.
    Allowance(
        path="eulen/observability/health.py",
        name="names",
        kind="property",
        reason="the only observation of what the wiring registered, short of running the probes",
    ),
    # `LedgerLine`'s docstring states the audit property this serves: a line's `price_version`
    # is "resolvable with `PriceCatalog.by_version` forever, because the catalog is
    # append-only", so any historical charge can be recomputed. The suite proves the lookup;
    # nothing yet recomputes a charge, and deleting the lookup would leave the sentence false.
    Allowance(
        path="eulen/accounts/pricing/catalog.py",
        name="by_version",
        kind="method",
        reason="the audit lookup `LedgerLine` promises; the suite is its reader",
    ),
    # §10.3.3's published ratio is a pair, and `quality.score_triage` is the obligation that
    # publishes it (`OPERATIONS.md` names it): a labelled sample does not exist in production,
    # so the suite is the caller until one does. `recall` is its other half.
    Allowance(
        path="eulen/knowledge/ingestion/quality.py",
        name="precision",
        kind="property",
        reason="half of §10.3.3's published triage ratio; `score_triage` is the stated obligation",
    ),
    # The `logging` module calls `emit` on every record a handler is attached to.
    Allowance(
        path="tools/free_stack_rank.py",
        name="emit",
        kind="method",
        reason="`logging.Handler` dispatch, called by the logging module for each record",
    ),
)

DEFERRALS: Final[tuple[Deferral, ...]] = ()
"""Findings owned by another workstream, printed on every run and never suppressed.

**Empty, and it has done its work once.** Its first and only entries were three definitions
in `eulen/chat/service.py` — `generation_for`, `count_turns` and `latest_of` — reported here
rather than deleted, because that module was held by another workstream when this rule was
written. That workstream resolved all three: none had a caller anywhere in the repository,
and the two `tests/eulen/chat/test_dag.py` reached were production code kept alive by the
assertions of their own tests. `generation_for` is the instructive one — its docstring calls
itself "the reattachment route's whole check", and the route in fact authorizes through
`_generation_in_view`, which is deliberately more permissive because §7.9 lets anyone who can
read a shared thread follow a member's answer.

The mechanism stays empty rather than removed: a finding owned by another workstream is a
real state this rule meets, and reporting it — never suppressing it — is what the next one
will need.
"""


class UnusedCodeToolError(RuntimeError):
    """The analyser is not installed, so the rule cannot be applied at all."""


def _analyser() -> ModuleType:
    """The `vulture` module, or a failure naming how to obtain it.

    Imported here rather than at the top of the file so that a missing analyser is a
    reported failure with an instruction instead of an `ImportError` traceback, and because
    `vulture` ships no `py.typed` marker — see the module docstring.
    """
    if find_spec("vulture") is None:
        raise UnusedCodeToolError(
            "vulture is not installed, so the §8.9 dead-code rule cannot run. "
            "It is a `dev` dependency (`pyproject.toml`'s `[dependency-groups]`): "
            "`uv sync --all-groups`, or `uv run --frozen python -m tools.unused_code` "
            "from a synchronised environment."
        )
    return import_module("vulture")


def _relative(path: Path, base: Path) -> str:
    """`path` as a repository-relative POSIX string, which is how the allow-list is keyed."""
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        # Outside the project root: keep the finding, report it where it actually is.
        return path.as_posix()


def _attribute_names(base: Path) -> set[str]:
    """Every name the scanned roots reach as `obj.name`, or look up as `getattr(obj, "name")`.

    The question vulture cannot answer for a method or a property. A string constant on its own
    is not a lookup — a dict key spelled like a method reaches nothing — so only the second
    argument of `getattr`, `hasattr`, `setattr` and `delattr` counts.
    """
    names: set[str] = set()
    for root in SCAN_ROOTS:
        for path in sorted((base / root).rglob("*.py")):
            if any(fnmatch(path.as_posix(), pattern) for pattern in EXCLUDED_PATHS):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path))):
                if isinstance(node, ast.Attribute):
                    names.add(node.attr)
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in NAME_LOOKUPS
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                ):
                    names.add(node.args[1].value)
    return names


def check(base: Path) -> list[Violation]:
    """Run the rule against the project rooted at `base`, and return every failure."""
    missing = [root for root in SCAN_ROOTS if not (base / root).is_dir()]
    if missing:
        # A scan root that has moved would silently shrink what the rule covers, and the
        # rule would keep passing while enforcing less. Same failure mode `tools/
        # model_experience` closes for a declared glob that matches nothing.
        return [
            Violation(
                base / root,
                "scan root does not exist. A root that moved silently disarms the rule for "
                "everything under it.",
            )
            for root in missing
        ]

    vulture = _analyser()
    scanner = vulture.Vulture(ignore_decorators=list(IGNORED_DECORATORS))
    scanner.scavenge(
        [str(base / root) for root in SCAN_ROOTS],
        exclude=list(EXCLUDED_PATHS),
    )

    allowances = {(item.path, item.name, item.kind): item for item in ALLOWANCES}
    deferrals = {(item.path, item.name, item.kind): item for item in DEFERRALS}
    violations: list[Violation] = []
    matched: set[tuple[str, str, str]] = set()

    unused = [
        item
        for item in scanner.get_unused_code(min_confidence=MIN_CONFIDENCE)
        if item.typ in REPORTED_KINDS
    ]
    listed = {(item.filename, item.first_lineno) for item in unused}
    reached = _attribute_names(base)
    # Vulture passed these because a bare name of the same spelling exists somewhere; nothing
    # accesses them as an attribute, which is the only way either kind is reached.
    hidden = [
        item
        for item in (*scanner.defined_methods, *scanner.defined_props)
        if item.typ in ATTRIBUTE_REACHED_KINDS
        and item.name not in reached
        and (item.filename, item.first_lineno) not in listed
    ]

    for item in (*unused, *hidden):
        key = (_relative(Path(item.filename), base), item.name, item.typ)
        allowance = allowances.get(key)
        if allowance is not None:
            matched.add(key)
            continue
        if key in deferrals:
            # Printed, not suppressed: the finding is real and its owner is named.
            matched.add(key)
        reason = (
            f"{item.typ} {item.name!r} is never accessed as an attribute (a variable or "
            "argument of the same spelling is what kept vulture from reporting it)"
            if item in hidden
            else f"{item.message} ({item.confidence}% confidence)"
        )
        violations.append(
            Violation(
                Path(item.filename),
                f"{reason}. Nothing in {', '.join(SCAN_ROOTS)} references it. Delete it, or add "
                "an allowance naming the reference vulture cannot see.",
                item.first_lineno,
            )
        )

    for key, allowance in allowances.items():
        if key not in matched:
            violations.append(
                Violation(
                    base / allowance.path,
                    f"allowance for {allowance.name!r} ({allowance.kind}) no longer matches a "
                    f"finding, so its reason — {allowance.reason} — is no longer a claim about "
                    "this code. Remove the entry.",
                )
            )
    for key, deferral in deferrals.items():
        if key not in matched:
            violations.append(
                Violation(
                    base / deferral.path,
                    f"deferral for {deferral.name!r} ({deferral.kind}) no longer matches a "
                    f"finding, so the {deferral.owner!r} workstream has removed it. Remove the "
                    "entry.",
                )
            )

    return violations


def main(argv: list[str] | None = None) -> int:
    """Entry point. Any positional argument is treated as the project root."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    base = Path(arguments[0]) if arguments else Path.cwd()
    try:
        violations = check(base)
    except UnusedCodeToolError as error:
        # A lint rule's findings are its output, not diagnostics, so they go to stderr as
        # plain lines rather than through the structured logger (§25.1 governs the
        # application's log stream, not a developer tool's console).
        print(error, file=sys.stderr)  # noqa: T201
        return 1
    for violation in violations:
        print(violation.render(), file=sys.stderr)  # noqa: T201
    for deferral in DEFERRALS:
        print(  # noqa: T201
            f"note: {deferral.path}: {deferral.name!r} ({deferral.kind}) is dead and is "
            f"deferred to the {deferral.owner!r} workstream, which owns that file: "
            f"{deferral.reason}",
            file=sys.stderr,
        )
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
