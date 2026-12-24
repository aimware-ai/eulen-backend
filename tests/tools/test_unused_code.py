"""The §8.9 dead-code rule (`tools/unused_code.py`).

The rule is the only thing in this repository that reports a definition no caller reaches —
`ruff`'s `F` covers unused imports and locals and stops there — so a rule that quietly stopped
detecting, or that kept passing on an allowance whose definition had gone, would read as
coverage of a standard nothing was checking. These cover both directions: a dead definition is
reported, an allowance that matches one is honoured, and an allowance that no longer matches
one is reported too — which is what makes the allow-list a set of live claims rather than a
list of exemptions that outlive their reasons. `tools/model_experience`'s suite exists for the
same reason and states it the same way.

**Every case is built in `tmp_path` rather than run against the real tree**, so the assertions
are about the rule and not about today's contents of `eulen/`: a test that pinned the
repository's own findings would fail the moment somebody added a definition, which is the
gate's job rather than the suite's, and would pass for the wrong reason if the rule broke and
the tree happened to be clean.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final

import pytest

from tools.unused_code import SCAN_ROOTS, Allowance, UnusedCodeToolError, Violation, check

DEAD: Final = "def orphaned() -> int:\n    return 1\n"
"""One module-level definition, and nothing in the project that references it."""


def _project(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, allowances: tuple[Allowance, ...]
) -> None:
    """A scan-root tree in `root` holding `DEAD`, with the rule's allow-list pinned.

    `ALLOWANCES` is the rule's own reading of this repository, so a case that needs one entry
    replaces it rather than appending to it: an allowance from the real list would be reported
    as stale here whatever the case was testing, and the assertions would be about the
    repository again.
    """
    for scanned in SCAN_ROOTS:
        (root / scanned).mkdir(parents=True, exist_ok=True)
    (root / SCAN_ROOTS[0] / "sample.py").write_text(DEAD, encoding="utf-8")
    monkeypatch.setattr("tools.unused_code.ALLOWANCES", allowances)


def test_a_dead_definition_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rule's whole purpose, in the smallest project it can be asked about."""
    _project(tmp_path, monkeypatch, allowances=())

    found = check(tmp_path)

    assert len(found) == 1, found
    assert "orphaned" in found[0].message
    assert found[0].line == 1, "the line is what lets an editor jump to the definition"


def test_a_definition_only_its_own_export_list_names_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listing a name in `__all__` calls nothing, and every module here lists its own."""
    _project(tmp_path, monkeypatch, allowances=())
    sample = tmp_path / SCAN_ROOTS[0] / "sample.py"
    sample.write_text(f'{DEAD}\n\n__all__ = ["orphaned"]\n', encoding="utf-8")

    [found] = check(tmp_path)

    assert "orphaned" in found.message


def test_an_allowance_that_matches_suppresses_its_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An allowed name is not reported — the half of the mechanism that keeps the gate green."""
    _project(
        tmp_path,
        monkeypatch,
        allowances=(
            Allowance(
                path=f"{SCAN_ROOTS[0]}/sample.py",
                name="orphaned",
                kind="function",
                reason="a reference vulture cannot see, as the real entries each name",
            ),
        ),
    )

    assert check(tmp_path) == []


def test_an_allowance_that_no_longer_matches_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exemption that outlived its reason, which is the failure mode of every allow-list.

    Both directions at once: the definition nothing references is still reported, and the
    entry claiming to cover a different name is reported as no longer being a claim about
    this code.
    """
    _project(
        tmp_path,
        monkeypatch,
        allowances=(
            Allowance(
                path=f"{SCAN_ROOTS[0]}/sample.py",
                name="something_this_project_does_not_define",
                kind="function",
                reason="a name that was deleted, leaving the entry behind",
            ),
        ),
    )

    found = check(tmp_path)

    assert any("no longer matches a finding" in violation.message for violation in found), found
    assert any("orphaned" in violation.message for violation in found), found


SHAPES: Final = '''\
import logging
from typing import Protocol

from missing_dep_xyz.thing import Widget


class Index:
    def lookup(self, key: str) -> str:
        return key

    def forgotten(self) -> int:
        return 0

    @property
    def size(self) -> int:
        return 0


class Other:
    """Shares `lookup` and `size` with `Index`; nothing reaches either on an `Other`."""

    def lookup(self, key: str) -> str:
        return key

    @property
    def size(self) -> int:
        return 1


class Base:
    def run(self) -> None: ...


class Sub(Base):
    def run(self) -> None: ...

    def helper(self) -> None: ...


class Child(Base):
    pass


class Speaks(Protocol):
    def speak(self) -> str: ...


class Dog:
    def speak(self) -> str:
        return "woof"


class Cat:
    def speak(self, loudly: bool) -> str:
        return "meow" if loudly else "mew"


class Handler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None: ...

    def stray(self) -> None: ...


class Dynamic:
    def by_string(self) -> int:
        return 1

    def via_untyped(self) -> int:
        return 2

    def via_payload(self) -> int:
        """Reached only from inside a dict literal's comprehension — two levels down."""
        return 3

    def never(self) -> int:
        return 4


class Registry:
    """Shares `manager` with no reachable access: the one below is on a library's object."""

    @property
    def manager(self) -> str:
        return ""


class Plugin(Widget):
    """An override of a base the checker cannot resolve, called through base-typed values."""

    def hook(self) -> int:
        return 1

    def chain_hook(self) -> int:
        return 2


class Plain:
    """Shares `hook` and `chain_hook` with `Plugin`; only `chain_hook` is read anywhere."""

    def hook(self) -> int:
        return 3

    def chain_hook(self) -> int:
        return 4
'''
"""Every case the rule has to tell apart, in one project: see `EXPECTED_UNREACHED`."""

USES: Final = """\
import logging
from typing import Any

from missing_dep_xyz.thing import Widget

from config.shapes import (
    Base,
    Cat,
    Child,
    Dog,
    Dynamic,
    Handler,
    Index,
    Other,
    Plain,
    Plugin,
    Registry,
    Speaks,
    Sub,
)


def use(untyped: Any) -> None:
    index = Index()
    print(index.lookup("a"), index.size)
    forgotten = 1  # a variable of that name reaches no method
    print(forgotten)
    base: Base = Sub()
    base.run()
    Child().run()
    animal: Speaks = Dog()
    animal.speak()
    getattr(Dynamic(), "by_string")
    untyped.via_untyped()
    rows = [{"p": [Dynamic().via_payload() for _ in range(1)]}]  # buried in the payload shape
    print(rows)
    print(Other(), Cat(), Handler(), Plugin(), Plain(), Registry())


def by_dependency(value: Widget) -> None:
    value.hook()  # the subclass of the unanalyzable base is called through it


def by_dependency_chain() -> None:
    made = Widget()
    made.attr.chain_hook()  # a dependency's slot can hold our object: matched by name


def by_library_value(logger: logging.Logger) -> None:
    logger.manager  # a library's object is no instance of anything defined here


use(None)
by_dependency(Widget())
by_dependency_chain()
by_library_value(logging.getLogger())
"""

EXPECTED_UNREACHED: Final = {
    ("Index", "forgotten"),  # a variable called `forgotten` is not a call of the method
    ("Other", "lookup"),  # `lookup` is reached on an `Index`, which is not an `Other`
    ("Other", "size"),
    ("Sub", "helper"),
    ("Cat", "speak"),  # its signature does not satisfy `Speaks`, so a `Speaks` call is not its
    ("Handler", "stray"),
    ("Dynamic", "never"),
    ("Registry", "manager"),  # read only on a library's object, which is no instance of it
    ("Plain", "hook"),  # `hook` is reached through an unanalyzable base, which `Plain` lacks
}


def _unreached(violations: list[Violation]) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for violation in violations:
        match = re.search(r"(?:method|property) (\w+)\.(\w+) is never accessed", violation.message)
        if match is not None:
            found.add((match.group(1), match.group(2)))
    return found


def _shapes_project(root: Path) -> Path:
    for scanned in SCAN_ROOTS:
        (root / scanned).mkdir(parents=True, exist_ok=True)
        (root / scanned / "__init__.py").write_text("", encoding="utf-8")
    (root / "config" / "shapes.py").write_text(SHAPES, encoding="utf-8")
    (root / "eulen" / "uses.py").write_text(USES, encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def shapes(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _shapes_project(tmp_path_factory.mktemp("shapes"))


@pytest.fixture(scope="module")
def findings(shapes: Path) -> list[Violation]:
    """The rule run once over `SHAPES` and `USES` with an empty allow-list."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("tools.unused_code.ALLOWANCES", ())
        return check(shapes)


def test_a_method_is_reached_by_the_type_of_its_receiver_and_by_nothing_else(
    findings: list[Violation],
) -> None:
    """The whole contract in one assertion: exactly the nine definitions below, and none of
    the thirteen that are reached (`Index.lookup`, `Index.size`, `Base.run`, `Sub.run`, `Child`
    inheriting `Base.run`, `Dog.speak`, `Handler.emit`, `Dynamic.by_string`,
    `Dynamic.via_untyped`, `Dynamic.via_payload`, `Plugin.hook`, `Plugin.chain_hook` and
    `Plain.chain_hook`)."""
    assert _unreached(findings) == EXPECTED_UNREACHED, findings
    assert len(findings) == len(EXPECTED_UNREACHED), "nothing else is reported either"


def test_a_same_named_method_of_another_class_does_not_conceal_an_unused_one(
    findings: list[Violation],
) -> None:
    """The blind spot a name-based check has: `Index.lookup` is called, so a check that asks only
    whether the name `lookup` appears calls `Other.lookup` alive too. A property is hidden the
    same way."""
    found = _unreached(findings)

    assert ("Other", "lookup") in found and ("Index", "lookup") not in found
    assert ("Other", "size") in found and ("Index", "size") not in found


def test_a_variable_of_the_same_name_reaches_no_method(findings: list[Violation]) -> None:
    assert ("Index", "forgotten") in _unreached(findings)


def test_a_call_through_a_base_reaches_the_override_and_the_inherited_definition(
    findings: list[Violation],
) -> None:
    found = _unreached(findings)

    assert ("Sub", "run") not in found  # called as a `Base`
    assert ("Base", "run") not in found  # called as a `Child`, which inherits it
    assert ("Sub", "helper") in found


def test_a_call_through_a_protocol_reaches_exactly_the_classes_that_satisfy_it(
    findings: list[Violation],
) -> None:
    found = _unreached(findings)

    assert ("Dog", "speak") not in found
    assert ("Cat", "speak") in found


def test_an_override_of_a_method_defined_outside_the_roots_is_called_by_its_framework(
    findings: list[Violation],
) -> None:
    """`logging.Handler.emit` is called by the logging module, which nothing here references, so
    the override needs no allowance — and a method beside it that overrides nothing does."""
    found = _unreached(findings)

    assert ("Handler", "emit") not in found
    assert ("Handler", "stray") in found


def test_a_getattr_string_and_an_untyped_receiver_are_both_possible_reaches(
    findings: list[Violation],
) -> None:
    """Where the type is not known the answer is "possibly reached": the only direction that
    cannot report a live method as dead."""
    found = _unreached(findings)

    assert ("Dynamic", "by_string") not in found
    assert ("Dynamic", "via_untyped") not in found
    assert ("Dynamic", "never") in found


def test_an_access_buried_in_a_payload_dict_is_still_an_access(findings: list[Violation]) -> None:
    """A dict literal's items are `list[tuple[...]]` and a comprehension adds another level
    below that. An access there is live — `free_stack_v2.py` calls `attempt.as_dict()` in
    exactly this shape — and the walk must find it."""
    assert ("Dynamic", "via_payload") not in _unreached(findings)


def test_a_library_object_reaches_nothing_defined_here(findings: list[Violation]) -> None:
    """A typed third-party value is not an instance of any class here, so what is read off it
    says nothing about these definitions. Before this, `logger.manager`-shaped reads were
    matched by name like untyped ones, and `mypy`'s own `info.names` read that way concealed
    `DependencyRegistry.names`."""
    assert ("Registry", "manager") in _unreached(findings)


def test_an_override_of_an_unanalyzable_base_is_called_through_that_base(
    findings: list[Violation],
) -> None:
    """A dependency that ships no types leaves its class unresolved, and a repository subclass
    of it is called through base-typed values — so an access there reaches the subclass's member
    and not an identically named member of a class without that base."""
    found = _unreached(findings)

    assert ("Plugin", "hook") not in found
    assert ("Plain", "hook") in found


def test_a_dependency_slot_read_can_hold_our_object_and_stays_matched_by_name(
    findings: list[Violation],
) -> None:
    """`made.attr.chain_hook` reads a dependency object's slot, and that is where the
    application keeps its own runtimes (`app.state.database` is a `Database`). Both same-named
    members stay reached: the one conservatism the rules refuse to give up."""
    found = _unreached(findings)

    assert ("Plugin", "chain_hook") not in found
    assert ("Plain", "chain_hook") not in found


def test_an_allowance_naming_a_class_silences_that_class_and_no_other(shapes: Path) -> None:
    allowance = Allowance(
        path="config/shapes.py",
        name="lookup",
        kind="method",
        reason="a written reason",
        class_name="Other",
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("tools.unused_code.ALLOWANCES", (allowance,))
        found = _unreached(check(shapes))

    assert found == EXPECTED_UNREACHED - {("Other", "lookup")}


def test_an_allowance_for_a_class_that_does_not_have_the_finding_is_stale(shapes: Path) -> None:
    """`Index.lookup` is reached, so an entry saying it is not is a claim about the code that is
    not true; and it does not silence `Other.lookup`, which a name-only entry would have."""
    allowance = Allowance(
        path="config/shapes.py",
        name="lookup",
        kind="method",
        reason="a written reason",
        class_name="Index",
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("tools.unused_code.ALLOWANCES", (allowance,))
        found = check(shapes)

    assert ("Other", "lookup") in _unreached(found)
    assert any("allowance for Index.'lookup'" in violation.message for violation in found), found


def test_a_root_that_cannot_be_parsed_is_a_failure_and_not_a_pass(tmp_path: Path) -> None:
    """A rule that exits 0 because its analysis could not run has stopped enforcing anything."""
    _shapes_project(tmp_path)
    (tmp_path / "eulen" / "broken.py").write_text("def broken(:\n", encoding="utf-8")

    with pytest.raises(UnusedCodeToolError):
        check(tmp_path)


def test_a_scan_root_that_moved_is_reported(tmp_path: Path) -> None:
    """A root that no longer exists would silently shrink what the rule covers.

    The same hole `tools/model_experience` closes for a declared glob that matches nothing: a
    rule enforcing less while still passing is worse than one that fails, because it reads as
    coverage. Asserted on an empty tree, where every declared root is missing — which is also
    the case that must not need the analyser installed to answer.
    """
    found = check(tmp_path)

    assert len(found) == len(SCAN_ROOTS), found
    assert all("scan root does not exist" in violation.message for violation in found), found
