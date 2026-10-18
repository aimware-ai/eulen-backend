"""Which methods and properties does anything reach — by type, not by spelling.

`tools/unused_code.py` asks vulture which definitions are unused, and vulture answers by
spelling: every occurrence of `lookup` anywhere — a local variable, a parameter, a dict, a method
of some other class — counts as a use of every definition called `lookup`. For a module-level
function or a class that is close to right, since a bare name is how either is reached. For a
method or a property it is wrong in the way that matters: `index.lookup(key)` reaches
`Index.lookup`, and neither a variable nor `Other.lookup` does. A dead method that shares its name
with a live one, or with a variable, passes.

This module answers the question for those two kinds with the type information `mypy` already
computes. It builds the scanned roots once with `export_types`, and for every `obj.name` it takes
the type of `obj`: that is the class the access goes to. A definition `C.name` is reached when
some access `R.name` has `R` related to `C` by inheritance in either direction — `R` a subclass
of `C` (the access finds `C`'s definition by the method resolution order) or a base of it (the
access is dispatched to the override). Nothing else reaches it.

**Where the type is not known, the answer is "possibly reached", and it is by name.** That is the
only direction that cannot produce a false report, and it is bounded to the cases below:

- A receiver typed `Any` by the checker — an untyped value, an explicit `Any`, a value out of a
  container nobody annotated. A repo object can be inside it, so every name accessed on one is
  treated as reached.
- A receiver typed as a `Protocol`: the implementers are structural, so any class defining that
  name may be the one called.
- A name looked up as `getattr(obj, "name")` (or `hasattr`, `setattr`, `delattr`).

Not on that list: a receiver the checker gave `Any` because it comes from a library whose
sources are not followed (`TypeOfAny.from_unimported_type`). A library's object is not an
instance of a class defined here, so what is accessed on it says nothing about this repository.

**The limit that remains is the first rule's.** An attribute of an unfollowed library's object is
`Any` of a different kind, one the checker cannot tell from an untyped repo value, so a name
accessed on either is treated as reached. The cost is a definition whose name is also read off
such a value: `DependencyRegistry.names` is unreached by anything in production and still not
reported, because this module's own `info.names` and `tree.names` read mypy's objects. It is
narrower than a name-only check, which let any occurrence of a spelling anywhere conceal it, and
a definition of that kind is kept honest the other way, by saying in its docstring who reads it.

**A method that overrides one defined outside the scanned roots is called by that framework**
(`logging.Handler.emit`, `HTMLParser.handle_starttag`, `BaseHTTPRequestHandler.do_POST`): nothing
here references it and nothing should. It is reached by definition, so those need no allowance.
A class whose base the checker could not resolve cannot be asked that question; see
`Member.unresolved`.

The roots are built with `follow_imports = skip`, which is what keeps this at seconds: following
every import into the third-party packages is 13,266 modules and about five minutes. It costs
precision only for third-party receivers, which the rules above already treat as outside the
question.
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

ABSTRACT_DECORATORS: Final[frozenset[str]] = frozenset({"abstractmethod", "abc.abstractmethod"})
"""A declared-only method: its implementations are the definitions that matter."""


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


def _classes_of(start: Type) -> tuple[set[TypeInfo], bool]:
    """The classes an expression of this type can be, and whether it may be something else.

    A `Protocol` is returned as a class like any other; `reached` is what knows to ask which
    classes implement it.
    """
    classes: set[TypeInfo] = set()
    dynamic = False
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
            dynamic = dynamic or item.type_of_any != TypeOfAny.from_unimported_type
        elif isinstance(item, NoneType | UninhabitedType):
            continue
        else:
            dynamic = True
    return classes, dynamic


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
    options.follow_imports = "skip"
    options.follow_imports_for_stubs = False
    options.ignore_missing_imports = True
    options.mypy_path = [str(base)]
    try:
        result = mypy_build.build(sources, options)
    except CompileError as error:
        raise ReachAnalysisError(
            "mypy could not parse the scanned roots: " + "; ".join(error.messages[:3])
        ) from error

    patterns = tuple(ignored_decorators)
    receivers: dict[str, set[TypeInfo]] = defaultdict(set)
    dynamic: set[str] = set()
    for expression, _ in result.types.items():
        if isinstance(expression, MemberExpr):
            receiver = result.types.get(expression.expr)
            if receiver is None:  # a module attribute: never a method
                continue
            classes, unknown = _classes_of(receiver)
            receivers[expression.name].update(classes)
            if unknown:
                dynamic.add(expression.name)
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
