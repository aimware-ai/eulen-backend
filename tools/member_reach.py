"""Which methods and properties does anything reach — by type, not by spelling.

`tools/unused_code.py` asks vulture which definitions are unused, and vulture answers by
spelling: every occurrence of `lookup` anywhere — a local variable, a parameter, a dict, a method
of some other class — counts as a use of every definition called `lookup`. For a module-level
function or a class that is close to right, since a bare name is how either is reached. For a
method or a property it is wrong in the way that matters: `index.lookup(key)` reaches
`Index.lookup`, and neither a variable nor `Other.lookup` does. A dead method that shares its name
with a live one, or with a variable, passes.

This module answers the question for those two kinds with the type information `mypy` computes.
It builds the scanned roots with `export_types`, and for every `obj.name` it takes the type of
`obj`: that is the class the access goes to. A definition `C.name` is reached when some access
`R.name` has `R` related to `C` by inheritance in either direction — `R` a subclass of `C` (the
access finds `C`'s definition by the method resolution order) or a base of it (the access is
dispatched to the override) — or `R` satisfies a `Protocol` it is called through. Nothing else
reaches it.

**The third party is followed, so a library's object is a type like any other.** The roots are
built with `follow_imports = silent`: every package this repository imports is checked far
enough to give its objects their real classes, quietly. `request.url`, `session.get(...)` and
`info.names` are then typed accesses on `httpx.Response`, on a SQLAlchemy session and on
`mypy.nodes.TypeInfo`, and they reach nothing here — which is what retired the name-based
reading of third-party values. This costs about five minutes per run and buys the rule's whole
claim to be about types. It is also why the run is not incremental: mypy's cache is per-module
and a cache-hit module is never rechecked, so `result.types` — the map this module reads — comes
back *empty* for every cached module (measured: a warm run returns in seconds with no types at
all). A silent analysis that quietly loses its evidence is worse than a slow one, so
`incremental` is off and the cache goes to `os.devnull`.

**Where the type is not known, the answer is "possibly reached" — and by name only there.** That
is the one direction that cannot produce a false report. A receiver counts as *reached by name*
in these cases, and only these:

- A receiver the checker gave `Any` for any reason other than an unfollowed import — an
  explicit `Any` (`CachedOcr.engine`), an untyped container, `getattr(obj, "name", None)`, a
  call into code the checker cannot see. A repo object can be inside one: a dependency's
  attribute slot holds whatever was stored in it (`app.state.database` is a `Database`), a
  factory returns whatever it was built to return, and `getattr` is the dynamic read the
  application's runtimes go through. Every name accessed on one is reached.
- A name looked up as `getattr(obj, "name")` (or `hasattr`, `setattr`, `delattr`).
- A receiver typed as a `Protocol`: the implementers are structural, so any class defining that
  name may be the one called.

**One narrow case sits between them: a value typed as a class whose sources cannot be analysed**
(`Any` of `TypeOfAny.from_unimported_type` — a dependency that ships no types at all, so the
checker has no class to give). The value is an object of that dependency's class *or of a
repository class that subclasses it*, and the subclass is exactly a class with an unresolved
base (`TypeInfo.fallback_to_any`) — `CalibratedAnswerRelevancy.ascore` overrides a `ragas` base
and is called through it. So an access on such a receiver reaches the same-named members of
those classes and nothing else: an override of the unanalyzable base is found, and an
identically named member of an unrelated class is not concealed.

**A method that overrides one defined outside the scanned roots is called by that framework**
(`logging.Handler.emit`, `HTMLParser.handle_starttag`, `BaseHTTPRequestHandler.do_POST`): nothing
here references it and nothing should. It is reached by definition, so those need no allowance.
A class whose base the checker could not resolve cannot be asked that question — its members are
covered by the narrow case above; see also `Member.unresolved`.

Only accesses written in the scanned roots are counted. A third-party package's own bodies are
checked for the types they give *our* expressions, but what they read of their own objects says
nothing about this repository, and counting it was the same name-matching error one level down.

What remains unreached after all of this is reported; what is reached only through a seam the
checker cannot see is named in `tools/unused_code.py`'s `ALLOWANCES`, one entry per seam, with
the reader that exists.
"""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Final

from mypy import build as mypy_build
from mypy.errors import CompileError
from mypy.main import process_options
from mypy.nodes import (
    CallExpr,
    Decorator,
    Expression,
    FuncDef,
    MemberExpr,
    NameExpr,
    Node,
    OverloadedFuncDef,
    StrExpr,
    TypeInfo,
)
from mypy.subtypes import is_subtype
from mypy.types import (
    AnyType,
    CallableType,
    Instance,
    LiteralType,
    NoneType,
    Overloaded,
    TupleType,
    Type,
    TypedDictType,
    TypeOfAny,
    TypeType,
    TypeVarType,
    UninhabitedType,
    UnionType,
    get_proper_type,
)
from mypy.typevars import fill_typevars

NAME_LOOKUPS: Final[frozenset[str]] = frozenset({"getattr", "hasattr", "setattr", "delattr"})
"""The builtins whose second argument, written as a string, reaches an attribute by name."""

CROSS_REFERENCES: Final[frozenset[str]] = frozenset({"info", "node", "mro", "analyzed"})
"""Node attributes that point at definitions rather than at syntax. See `_rooted_expressions`."""

ABSTRACT_DECORATORS: Final[frozenset[str]] = frozenset({"abstractmethod", "abc.abstractmethod"})
"""A declared-only method: its implementations are the definitions that matter."""

BY_NAME: Final = "by-name"
"""A name matched against every class that defines it: the receiver's type is not known."""

BY_UNTYPED_BASE: Final = "by-untyped-base"
"""A name matched only against classes with an unresolved base (see the module docstring)."""


class ReachAnalysisError(RuntimeError):
    """The roots could not be built, so no answer about them can be given."""


@dataclass(frozen=True, slots=True)
class Member:
    """A method or a property that nothing reaches."""

    path: Path
    line: int
    owner: str
    name: str
    kind: str
    """`method` or `property`."""

    unresolved: bool
    """The class has a base the checker could not resolve, so a framework may call this."""


def _classes_of(start: Type) -> tuple[set[TypeInfo], str]:
    """The classes an expression of this type can be, and how an access on it is matched.

    The second element is `""` when the type is known well enough to name classes, `BY_NAME`
    when it is not, and `BY_UNTYPED_BASE` when the value is a class the checker could not load
    (the narrow case in the module docstring). A mixture — a known class and an `Any` — is the
    broader of the two, since the `Any` can hold anything.
    """
    classes: set[TypeInfo] = set()
    matched = ""
    stack = [start]
    while stack:
        item = get_proper_type(stack.pop())
        if isinstance(item, Instance):
            classes.add(item.type)
        elif isinstance(item, CallableType | Overloaded):
            if item.is_type_obj():
                classes.add(item.type_object())
        elif isinstance(item, TypeType):
            stack.append(item.item)
        elif isinstance(item, UnionType):
            stack.extend(item.items)
        elif isinstance(item, TypeVarType):
            stack.append(item.upper_bound)
            stack.extend(item.values)
        elif isinstance(item, TupleType):
            stack.append(item.partial_fallback)
        elif isinstance(item, TypedDictType | LiteralType):
            stack.append(item.fallback)
        elif isinstance(item, AnyType):
            if item.type_of_any == TypeOfAny.from_unimported_type:
                matched = matched or BY_UNTYPED_BASE
            else:
                matched = BY_NAME
        elif isinstance(item, NoneType | UninhabitedType):
            continue
        else:
            matched = BY_NAME
    return classes, matched


def _dotted(expression: Expression) -> str:
    """A decorator as it is written: `router.get(...)` is `router.get`."""
    if isinstance(expression, NameExpr):
        return expression.name
    if isinstance(expression, MemberExpr):
        return f"{_dotted(expression.expr)}.{expression.name}"
    if isinstance(expression, CallExpr):
        return _dotted(expression.callee)
    return ""


def _in_roots(module: str, roots: Collection[str]) -> bool:
    return module.split(".")[0] in roots


def _rooted_expressions(result: mypy_build.BuildResult, roots: Collection[str]) -> set[int]:
    """The identities of the expressions written in the scanned roots.

    Only these count as reaches: a third-party package is followed for the types it gives our
    expressions, not so that its own `obj.attr` reads can reach across into this repository.

    The walk is over `Node`s from each root module's tree, flattening lists, tuples and dicts of
    them at any depth — a report payload built as a dict literal hides its accesses inside
    `list[tuple[...]]`, and a comprehension hides them one level deeper still. It does not follow
    `info`, `node`, `mro` or `analyzed`: those are references to *definitions* rather than to
    syntax — `NameExpr.node` is the function a name refers to, possibly in a followed package —
    and following them would label another module's bodies as this repository's.
    """
    rooted: set[int] = set()
    seen: set[int] = set()
    keepalive: list[object] = []  # ids stay valid only while their nodes stay alive

    def walk(node: object, root_module: bool) -> None:
        if node is None or id(node) in seen:
            return
        seen.add(id(node))
        keepalive.append(node)
        if root_module:
            rooted.add(id(node))
        for attribute in dir(node):
            if attribute.startswith("_") or attribute in CROSS_REFERENCES:
                continue
            try:
                value = getattr(node, attribute)
            except Exception:  # a node property that refuses to answer before its time
                continue
            visit(value, root_module)

    def visit(value: object, root_module: bool) -> None:
        if isinstance(value, Node):
            walk(value, root_module)
        elif isinstance(value, dict):
            for item in value.values():
                visit(item, root_module)
        elif isinstance(value, list | tuple | set):
            for item in value:
                visit(item, root_module)

    for module, state in result.graph.items():
        if state.tree is None or state.path is None:
            continue
        walk(state.tree, _in_roots(module, roots))
    return rooted


def unreached_members(
    base: Path,
    *,
    roots: Collection[str],
    excluded: Iterable[str],
    ignored_decorators: Iterable[str],
) -> list[Member]:
    """Every method and property in `roots` that no access in `roots` reaches.

    `excluded` is a list of path globs (Alembic's `versions/`), and `ignored_decorators` a list of
    `@pattern` globs whose functions a framework registers and calls (`@router.*`).
    """
    # A root with no Python in it makes mypy's argument parser exit the process, so only the
    # roots that have some are handed over; the rule has already failed a root that is missing.
    populated = [root for root in roots if any((base / root).rglob("*.py"))]
    if not populated:
        return []
    try:
        sources, options = process_options(
            ["--config-file", "", *(str(base / root) for root in populated)]
        )
    except SystemExit as error:
        raise ReachAnalysisError("mypy refused the scanned roots as arguments.") from error
    options.incremental = False
    options.cache_dir = os.devnull
    options.export_types = True
    options.preserve_asts = True
    options.follow_imports = "silent"
    options.follow_imports_for_stubs = False
    options.ignore_missing_imports = True
    options.mypy_path = [str(base)]
    try:
        result = mypy_build.build(sources, options)
    except CompileError as error:
        raise ReachAnalysisError(
            "mypy could not parse the scanned roots: " + "; ".join(error.messages[:3])
        ) from error

    rooted = _rooted_expressions(result, roots)
    patterns = tuple(ignored_decorators)
    receivers: dict[str, set[TypeInfo]] = defaultdict(set)
    dynamic: set[str] = set()
    untyped_base: set[str] = set()
    for expression, _ in result.types.items():
        if id(expression) not in rooted:
            continue
        if isinstance(expression, MemberExpr):
            receiver = result.types.get(expression.expr)
            if receiver is None:  # a module attribute: never a method
                continue
            classes, matched = _classes_of(receiver)
            receivers[expression.name].update(classes)
            if matched == BY_NAME:
                dynamic.add(expression.name)
            elif matched == BY_UNTYPED_BASE:
                untyped_base.add(expression.name)
        elif (
            isinstance(expression, CallExpr)
            and isinstance(expression.callee, NameExpr)
            and expression.callee.name in NAME_LOOKUPS
            and len(expression.args) >= 2
            and isinstance(expression.args[1], StrExpr)
        ):
            dynamic.add(expression.args[1].value)

    ancestry: dict[str, frozenset[str]] = {}

    def ancestors(info: TypeInfo) -> frozenset[str]:
        if info.fullname not in ancestry:
            ancestry[info.fullname] = frozenset(base_info.fullname for base_info in info.mro)
        return ancestry[info.fullname]

    implementations: dict[tuple[str, str], bool] = {}

    def implements(info: TypeInfo, protocol: TypeInfo) -> bool:
        """Whether instances of `info` satisfy `protocol` structurally."""
        key = (info.fullname, protocol.fullname)
        if key not in implementations:
            target = Instance(
                protocol, [AnyType(TypeOfAny.special_form)] * len(protocol.defn.type_vars)
            )
            implementations[key] = is_subtype(fill_typevars(info), target)
        return implementations[key]

    def reached(info: TypeInfo, name: str) -> bool:
        if name in dynamic:
            return True
        if name in untyped_base and info.fallback_to_any:
            return True
        own = ancestors(info)
        return any(
            receiver.fullname in own
            or info.fullname in ancestors(receiver)
            # `isinstance(x, SomeProtocol)` types `x` as a class the checker synthesises from
            # its declared type and the protocol, so the protocol is among the receiver's
            # bases rather than the receiver itself.
            or any(parent.is_protocol and implements(info, parent) for parent in receiver.mro)
            for receiver in receivers.get(name, ())
        )

    found: list[Member] = []
    for module, state in result.graph.items():
        if not _in_roots(module, roots) or state.tree is None or state.path is None:
            continue
        path = Path(state.path)
        if any(fnmatch(path.as_posix(), pattern) for pattern in excluded):
            continue
        pending = [
            symbol.node
            for symbol in state.tree.names.values()
            if isinstance(symbol.node, TypeInfo) and symbol.node.module_name == module
        ]
        while pending:
            info = pending.pop()
            if info.is_protocol:
                continue
            for name, symbol in info.names.items():
                node = symbol.node
                if isinstance(node, TypeInfo):
                    pending.append(node)
                    continue
                if symbol.plugin_generated or (name.startswith("__") and name.endswith("__")):
                    continue
                if isinstance(node, Decorator):
                    decorators, is_property = node.decorators, node.var.is_property
                elif isinstance(node, OverloadedFuncDef):
                    head = node.items[0] if node.items else None
                    decorators = head.decorators if isinstance(head, Decorator) else []
                    is_property = node.is_property
                elif isinstance(node, FuncDef):
                    decorators, is_property = [], False
                else:
                    continue
                written = [_dotted(decorator) for decorator in decorators]
                if any(item in ABSTRACT_DECORATORS for item in written) or any(
                    fnmatch(f"@{item}", pattern) for item in written for pattern in patterns
                ):
                    continue
                if reached(info, name):
                    continue
                overrides_external = any(
                    not _in_roots(parent.module_name, roots) and name in parent.names
                    for parent in info.mro[1:]
                )
                if overrides_external:
                    continue
                found.append(
                    Member(
                        path=path,
                        line=node.line,
                        owner=info.name,
                        name=name,
                        kind="property" if is_property else "method",
                        unresolved=info.fallback_to_any,
                    )
                )
    return sorted(found, key=lambda member: (member.path.as_posix(), member.line))
