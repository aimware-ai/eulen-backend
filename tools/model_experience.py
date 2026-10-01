"""The `## Model Experience` lint rule (§9.8, §32.36).

Every backend module that contributes model-visible content declares, in its module
docstring, exactly what text it puts in front of the model, what that costs per request,
and whether it invalidates prefix-cache reuse.

**This is not a documentation convention with a checker bolted on; the checker is the
point.** The founders' economic framing — better results at equal or fewer tokens, and
more tokens only where the gain is justified — is otherwise unenforceable, because a
cost increase enters through a pull request nobody can evaluate for token impact. The
declaration makes it reviewable *before* production pays for it (§2.16 of the research
synthesis, where 222 of 276 packages in the surveyed reference implementation carried
exactly this section).

**How a module is classified as model-visible.** No static analysis can tell whether a
string will reach a model, so classification is declared: `[tool.eulen.model_experience]
paths` in `pyproject.toml` lists globs, and every module matching one must carry the
block. Adding a model-visible module is therefore a deliberate two-line change to that
list, reviewed alongside the code — which is the behaviour the rule wants.

Two failure modes that a declared list alone would leave open are closed here:

1. **A glob that matches nothing fails.** Otherwise renaming or moving a module silently
   disarms the rule for it, and the check keeps passing while covering less.
2. **A malformed block fails wherever it appears**, declared or not. A module that
   half-writes the section — the heading with one of the three parts missing, or a label
   with nothing after it — is worse than one with no section at all, because it reads to
   a reviewer as if the cost question has been answered.

Run it directly (`uv run python -m tools.model_experience`) or through `pre-commit`; CI
runs it in the lint job.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

HEADING: Final = "## Model Experience"

REQUIRED_LABELS: Final[tuple[str, ...]] = (
    "**Model-visible text:**",
    "**Token effect:**",
    "**KV cache effect:**",
)
"""The three statements §9.8 requires, in the order a reader needs them: what text, what
it costs, and what it does to the prefix cache."""

DEFAULT_SCAN_ROOTS: Final[tuple[str, ...]] = ("config", "eulen", "tools")
"""Where the malformed-block check looks. Not the same thing as the declared globs: this
is every module that *could* carry a block, so a typo in an undeclared one is caught."""

_LABEL_PATTERN: Final = re.compile(
    r"^[ \t]*(\*\*[^*\n]+:\*\*)[ \t]*(.*)$",
    re.MULTILINE,
)
"""Matches one `**Label:**` and whatever follows it *on the same line*.

The horizontal-whitespace classes are load-bearing: `\\s` spans newlines, so a label
with nothing after it would otherwise absorb the next line and be scored as answered --
while the label it absorbed would be scored as missing. That is the exact failure this
rule exists to catch, reproduced inside the rule.
"""

_HEADING_PATTERN: Final = re.compile(rf"^{re.escape(HEADING)}[ \t]*$", re.MULTILINE)
"""The heading counts only as a Markdown heading -- alone on its own line.

Prose that names the convention in passing (`` `## Model Experience` ``, as several
package docstrings and this module's own do) is a mention, not a declaration, and must
not be checked as one.
"""


@dataclass(frozen=True, slots=True)
class Violation:
    """One rule failure, rendered as a compiler-style line so an editor can jump to it."""

    path: Path
    message: str

    def render(self) -> str:
        return f"{self.path.as_posix()}: {self.message}"


class ModelExperienceConfigError(ValueError):
    """`[tool.eulen.model_experience]` is missing or malformed in `pyproject.toml`."""


def load_declared_globs(pyproject: Path) -> tuple[str, ...]:
    """Read the declared model-visible module globs from `pyproject.toml`."""
    with pyproject.open("rb") as handle:
        document = tomllib.load(handle)
    try:
        section = document["tool"]["eulen"]["model_experience"]
    except KeyError as exc:
        raise ModelExperienceConfigError(
            f"{pyproject.as_posix()} has no [tool.eulen.model_experience] section. "
            "The section is required even when it declares no paths, so that removing "
            "the rule is an explicit act rather than an omission."
        ) from exc
    paths = section.get("paths")
    if not isinstance(paths, list) or not all(isinstance(item, str) for item in paths):
        raise ModelExperienceConfigError(
            "[tool.eulen.model_experience] paths must be a list of glob strings."
        )
    return tuple(paths)


def module_docstring(path: Path) -> str | None:
    """Return a module's docstring, or `None` if it has none.

    A file that does not parse is reported by `ruff` and `mypy` with a far better
    message than this rule could produce, so it is passed over rather than duplicated.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError:
        return None
    return ast.get_docstring(tree)


def _block(docstring: str) -> str | None:
    """Extract the text of the `## Model Experience` section, if the heading is present."""
    match = _HEADING_PATTERN.search(docstring)
    if match is None:
        return None
    remainder = docstring[match.end() :]
    next_heading = remainder.find("\n## ")
    return remainder if next_heading == -1 else remainder[:next_heading]


def check_block(path: Path, docstring: str | None) -> list[Violation]:
    """Validate the block in `docstring`, assuming it is required to be present."""
    if docstring is None:
        return [Violation(path, f"module has no docstring, so it cannot carry a {HEADING} block")]
    block = _block(docstring)
    if block is None:
        return [
            Violation(
                path,
                f"is declared model-visible but its docstring has no {HEADING!r} block",
            )
        ]
    return _check_labels(path, block)


def _check_labels(path: Path, block: str) -> list[Violation]:
    """Require all three labels, each followed by something."""
    stated = {label: value.strip() for label, value in _LABEL_PATTERN.findall(block)}
    violations: list[Violation] = []
    for label in REQUIRED_LABELS:
        if label not in stated:
            violations.append(Violation(path, f"{HEADING} block is missing {label!r}"))
        elif not stated[label]:
            violations.append(Violation(path, f"{HEADING} block states {label!r} but says nothing"))
    return violations


def iter_python_files(roots: Iterable[Path]) -> list[Path]:
    """Every `.py` file under `roots`, sorted, so output order is stable."""
    found: set[Path] = set()
    for root in roots:
        if root.is_file() and root.suffix == ".py":
            found.add(root)
        elif root.is_dir():
            found.update(root.rglob("*.py"))
    return sorted(found)


def declared_modules(base: Path) -> tuple[Path, ...]:
    """Every module the registry declares model-visible, sorted and absolute.

    The one reader of `[tool.eulen.model_experience]` outside this rule's own check, kept
    here rather than copied: `tools.economics_calibration` hashes exactly this set into a
    calibration record, so a module added to the registry enters the calibration fingerprint
    in the same commit that requires it to declare its token cost — the two cannot drift.
    """
    found: set[Path] = set()
    for pattern in load_declared_globs(base / "pyproject.toml"):
        found.update(path for path in base.glob(pattern) if path.suffix == ".py")
    return tuple(sorted(found))


def check(base: Path, scan_roots: Sequence[str] = DEFAULT_SCAN_ROOTS) -> list[Violation]:
    """Run both checks against the project rooted at `base`."""
    violations: list[Violation] = []
    declared_globs = load_declared_globs(base / "pyproject.toml")

    declared: set[Path] = set()
    for pattern in declared_globs:
        matches = [path for path in base.glob(pattern) if path.suffix == ".py"]
        if not matches:
            violations.append(
                Violation(
                    base / "pyproject.toml",
                    f"[tool.eulen.model_experience] path {pattern!r} matches no module. "
                    "A glob that matches nothing silently disarms the rule for whatever "
                    "it used to cover.",
                )
            )
        declared.update(matches)

    for path in sorted(declared):
        violations.extend(check_block(path, module_docstring(path)))

    for path in iter_python_files(base / root for root in scan_roots):
        if path in declared:
            continue
        docstring = module_docstring(path)
        if docstring is None:
            continue
        block = _block(docstring)
        if block is not None:
            violations.extend(_check_labels(path, block))

    return violations


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. Any positional argument is treated as the project root."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    base = Path(arguments[0]) if arguments else Path.cwd()
    violations = check(base)
    for violation in violations:
        # A lint rule's findings are its output, not diagnostics, so they go to stderr
        # as plain lines rather than through the structured logger (§25.1 governs the
        # application's log stream, not a developer tool's console).
        print(violation.render(), file=sys.stderr)  # noqa: T201
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
