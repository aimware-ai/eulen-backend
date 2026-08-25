"""The `## Model Experience` lint rule (§9.8, §32.36).

The rule exists so a token or prefix-cache cost surfaces in the pull request that
introduces it, before production pays for it. A checker with a hole in it is worse than
no checker, because it reads as coverage — so these cover the two ways it could quietly
stop enforcing anything: a glob that no longer matches, and a block that looks present
but says nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import REPOSITORY_ROOT
from tools.model_experience import (
    HEADING,
    REQUIRED_LABELS,
    ModelExperienceConfigError,
    check,
    iter_python_files,
    load_declared_globs,
    main,
)

WELL_FORMED = f'''"""Assembles the user-specific prompt.

{HEADING}

**Model-visible text:** the student's role, university and major, when present.
**Token effect:** approximately 40 tokens per request.
**KV cache effect:** none -- it sits in the stable prefix and changes only on profile edit.
"""
'''


def _project(tmp_path: Path, *, paths: list[str], modules: dict[str, str]) -> Path:
    quoted = ", ".join(f'"{path}"' for path in paths)
    (tmp_path / "pyproject.toml").write_text(
        f"[tool.eulen.model_experience]\npaths = [{quoted}]\n", encoding="utf-8"
    )
    for name, source in modules.items():
        module = tmp_path / name
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text(source, encoding="utf-8")
    return tmp_path


# ------------------------------------------------------------------- configuration ---


def test_the_declared_globs_are_read_from_pyproject(tmp_path: Path) -> None:
    base = _project(tmp_path, paths=["eulen/inference/*.py"], modules={})

    assert load_declared_globs(base / "pyproject.toml") == ("eulen/inference/*.py",)


def test_a_missing_section_is_an_error_not_a_pass(tmp_path: Path) -> None:
    """Deleting the rule must be an explicit act, not an omission."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")

    with pytest.raises(ModelExperienceConfigError):
        load_declared_globs(tmp_path / "pyproject.toml")


def test_a_malformed_paths_value_is_an_error(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.eulen.model_experience]\npaths = 'eulen/**'\n", encoding="utf-8"
    )

    with pytest.raises(ModelExperienceConfigError):
        load_declared_globs(tmp_path / "pyproject.toml")


# ------------------------------------------------------------- declared modules ---


def test_a_well_formed_block_passes(tmp_path: Path) -> None:
    base = _project(tmp_path, paths=["eulen/prompt.py"], modules={"eulen/prompt.py": WELL_FORMED})

    assert check(base, scan_roots=("eulen",)) == []


def test_a_declared_module_without_the_block_fails(tmp_path: Path) -> None:
    base = _project(
        tmp_path,
        paths=["eulen/prompt.py"],
        modules={"eulen/prompt.py": '"""Assembles the prompt."""\n'},
    )

    violations = check(base, scan_roots=("eulen",))

    assert len(violations) == 1
    assert "no" in violations[0].message and HEADING in violations[0].message


def test_a_declared_module_with_no_docstring_fails(tmp_path: Path) -> None:
    base = _project(tmp_path, paths=["eulen/prompt.py"], modules={"eulen/prompt.py": "x = 1\n"})

    violations = check(base, scan_roots=("eulen",))

    assert len(violations) == 1
    assert "no docstring" in violations[0].message


@pytest.mark.parametrize("omitted", REQUIRED_LABELS)
def test_each_required_statement_is_required(tmp_path: Path, omitted: str) -> None:
    source = "\n".join(line for line in WELL_FORMED.splitlines() if not line.startswith(omitted))
    base = _project(tmp_path, paths=["eulen/prompt.py"], modules={"eulen/prompt.py": source})

    violations = check(base, scan_roots=("eulen",))

    assert [v.message for v in violations] == [f"{HEADING} block is missing {omitted!r}"]


def test_a_statement_with_nothing_after_it_fails(tmp_path: Path) -> None:
    """A label answering nothing reads to a reviewer as if the cost question was answered."""
    source = WELL_FORMED.replace(
        "**Token effect:** approximately 40 tokens per request.", "**Token effect:**"
    )
    base = _project(tmp_path, paths=["eulen/prompt.py"], modules={"eulen/prompt.py": source})

    violations = check(base, scan_roots=("eulen",))

    assert [v.message for v in violations] == [
        f"{HEADING} block states '**Token effect:**' but says nothing"
    ]


def test_a_glob_that_matches_nothing_fails(tmp_path: Path) -> None:
    """Renaming a module must not silently disarm the rule for what it used to cover."""
    base = _project(tmp_path, paths=["eulen/inference/*.py"], modules={})

    violations = check(base, scan_roots=("eulen",))

    assert len(violations) == 1
    assert "matches no module" in violations[0].message


def test_a_glob_matching_several_modules_checks_all_of_them(tmp_path: Path) -> None:
    base = _project(
        tmp_path,
        paths=["eulen/inference/*.py"],
        modules={
            "eulen/inference/good.py": WELL_FORMED,
            "eulen/inference/bad.py": '"""Assembles something."""\n',
        },
    )

    violations = check(base, scan_roots=("eulen",))

    assert len(violations) == 1
    assert violations[0].path.name == "bad.py"


# ---------------------------------------------------------- undeclared modules ---


def test_a_malformed_block_fails_even_when_undeclared(tmp_path: Path) -> None:
    """Half-writing the section is worse than omitting it, so it is caught anywhere."""
    source = "\n".join(
        line for line in WELL_FORMED.splitlines() if not line.startswith("**KV cache effect:**")
    )
    base = _project(tmp_path, paths=[], modules={"eulen/prompt.py": source})

    violations = check(base, scan_roots=("eulen",))

    assert [v.message for v in violations] == [f"{HEADING} block is missing '**KV cache effect:**'"]


def test_naming_the_convention_in_prose_is_not_a_declaration(tmp_path: Path) -> None:
    """Package docstrings mention the rule; a mention is not a block."""
    source = f'"""Explains that every model-visible module carries a `{HEADING}` block."""\n'
    base = _project(tmp_path, paths=[], modules={"eulen/notes.py": source})

    assert check(base, scan_roots=("eulen",)) == []


def test_a_module_with_no_docstring_and_no_declaration_passes(tmp_path: Path) -> None:
    base = _project(tmp_path, paths=[], modules={"eulen/plain.py": "x = 1\n"})

    assert check(base, scan_roots=("eulen",)) == []


def test_an_unparseable_module_is_left_to_the_type_checker(tmp_path: Path) -> None:
    base = _project(tmp_path, paths=[], modules={"eulen/broken.py": "def (\n"})

    assert check(base, scan_roots=("eulen",)) == []


# --------------------------------------------------------------- the repository ---


def test_the_repository_passes_its_own_rule() -> None:
    """Active from the first module that could violate it — including today's."""
    assert check(REPOSITORY_ROOT) == []


def test_every_declared_glob_matches_a_real_module() -> None:
    """The declaration is a reviewed list, and a glob that matches nothing disarms it.

    Phase 1 declared none — it contributes no model-visible content — and Phase 5
    populated it with the wire layer, the tool declarations and the structured-output
    retry. What must stay true through every later phase is not the list's contents but
    that adding to it is deliberate and that nothing in it is stale: `check` already
    fails an empty match, and this asserts the same property directly so a failure names
    the glob rather than the rule.
    """
    declared = load_declared_globs(REPOSITORY_ROOT / "pyproject.toml")

    for pattern in declared:
        matched = [path for path in REPOSITORY_ROOT.glob(pattern) if path.suffix == ".py"]
        assert matched, f"{pattern!r} matches no module"


def test_the_entry_point_reports_failure_by_exit_code(tmp_path: Path) -> None:
    base = _project(tmp_path, paths=["eulen/missing/*.py"], modules={})

    assert main([str(base)]) == 1


def test_the_entry_point_reports_success_by_exit_code(tmp_path: Path) -> None:
    base = _project(tmp_path, paths=[], modules={"eulen/plain.py": "x = 1\n"})

    assert main([str(base)]) == 0


def test_a_scan_root_may_be_a_single_module(tmp_path: Path) -> None:
    module = tmp_path / "prompt.py"
    module.write_text(WELL_FORMED, encoding="utf-8")

    assert iter_python_files([module]) == [module]


def test_a_scan_root_that_does_not_exist_contributes_nothing(tmp_path: Path) -> None:
    assert iter_python_files([tmp_path / "absent"]) == []
