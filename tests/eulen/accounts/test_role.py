"""Two fields that must never acquire power, held against the source tree (§5.1, §5.5).

`users.role` **affects tone and explanatory framing only** — no permission difference, no
admin visibility, no quota difference. It appears in no authorization check and nowhere in
the metering path. `users.institutional_email_detected` is **purely informational** — it
unlocks nothing, changes no tier, grants no status, and is never surfaced.

Both are the kind of rule that erodes one convenient edit at a time: the first time
somebody needs a quick admin view, or the first time a growth idea reaches for a
verified-student discount that §4.9.5 already ruled out. Asserting them against a
serialized response or a single endpoint would miss that — the failure is a *reference*
appearing somewhere it should not — so these read the source tree.

The checks are deliberately literal. A cleverer one that inferred intent would be one
nobody trusts when it fires.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from eulen.accounts.models import Role
from tests.conftest import REPOSITORY_ROOT

EULEN = REPOSITORY_ROOT / "eulen"

AUTHORIZATION_MODULES = (
    EULEN / "accounts" / "dependencies.py",
    EULEN / "security" / "abuse.py",
    EULEN / "security" / "ratelimit.py",
    EULEN / "security" / "turnstile.py",
)
"""Every module that decides what a request may do at this phase.

Listed explicitly rather than globbed, so that a new authorization module is a
deliberate addition here — the same reasoning `PUBLIC_PATHS` follows. Phase 4 adds the
metering and entitlement modules to this list when it adds them to the codebase.
"""

POWERLESS_FIELDS = ("role", "institutional_email_detected")


def _identifiers(path: Path) -> set[str]:
    """Every name mentioned in a module, however it is mentioned.

    Attribute access, plain names and keyword arguments all count: `user.role`,
    `role=...` and a bare `role` are the same reference for this purpose, and a check
    that only caught one of the three would be a check somebody routes around by
    accident.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.keyword) and node.arg is not None:
            names.add(node.arg)
    return names


def test_the_authorization_modules_all_exist() -> None:
    """A guard on the sweep: a renamed module would silently stop being checked."""
    for path in AUTHORIZATION_MODULES:
        assert path.exists(), path


@pytest.mark.parametrize("path", AUTHORIZATION_MODULES, ids=lambda path: path.name)
@pytest.mark.parametrize("field", POWERLESS_FIELDS)
def test_no_authorization_decision_reads_a_powerless_field(path: Path, field: str) -> None:
    """§5.5 and §5.1, as a property of the code rather than of a review.

    A student, a lecturer and a researcher are the same principal. An institutional address grants
    nothing — there is no student-verification discount and no verified-student tier
    (§4.9.5), and pricing is flat across Idle, Plus and Pro regardless of email
    status.
    """
    assert field not in _identifiers(path), (
        f"{path.name} references {field!r}; §5.5 and §5.1 keep both fields out of every "
        "authorization and metering decision"
    )


def test_the_role_enum_carries_only_the_three_decided_values() -> None:
    """§5.5's three, and no fourth that would be an admin tier by another name."""
    assert {member.value for member in Role} == {"student", "lecturer", "researcher"}


def test_the_institutional_flag_reaches_exactly_one_destination() -> None:
    """§5.1: the column exists *solely* because Track A's `user.registered` event carries
    it (§23.2).

    Read from the whole application tree, so the assertion is about where the field is
    used at all rather than about one module: the classification that sets it, the model
    that stores it, and the account creation that puts it in the event. A fourth
    reference is a use nobody decided on.
    """
    referencing = sorted(
        path.relative_to(REPOSITORY_ROOT).as_posix()
        for path in EULEN.rglob("*.py")
        if "institutional_email_detected" in _identifiers(path)
    )

    assert referencing == [
        "eulen/accounts/models.py",
        "eulen/accounts/service.py",
    ]


def test_the_api_schemas_expose_neither_field_as_a_status() -> None:
    """§5.1: never surfaced as a badge or a gate.

    `role` *is* exposed, deliberately — a student who set it must be able to see and
    change it (§9.5's Settings taxonomy). The institutional flag is not, and the schema
    module is where an accidental exposure would be written.
    """
    schemas = _identifiers(EULEN / "accounts" / "schemas.py")

    assert "role" in schemas
    assert "institutional_email_detected" not in schemas
