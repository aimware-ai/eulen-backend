"""The §28 licence gate (`tools/licences.py`).

The gate is the only thing that reads a dependency's licence, so a gate that quietly stopped
failing would read as coverage of a standard nothing was checking. These cover both directions
of each mechanism: a licence outside the allow-list is reported, an entry that admits it is
honoured, and an entry that no longer describes the package is reported too — which is what
makes the register a set of live claims rather than exemptions that outlive their reasons.

**Every case is built from `Evidence` rather than run against the installed environment**, so
the assertions are about the rule and not about today's lock: a test pinned to the real graph
would fail the moment a dependency moved, which is the gate's job and not the suite's.
`test_the_recorded_entries_are_consistent` is the one exception, and it reads the entries and
not the environment.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tools import licences
from tools.licences import (
    ACCEPTED,
    ALLOWED,
    VERIFIED,
    Accepted,
    Evidence,
    LicenceSyntaxError,
    UnresolvedError,
    Verified,
    check,
    forbidden,
    normalise,
    parse,
    render,
    resolve,
    satisfied,
)


def _package(
    name: str = "sample",
    *,
    expression: str | None = None,
    classifiers: tuple[str, ...] = (),
    field: str | None = None,
) -> Evidence:
    return Evidence(
        name=name, version="1.0", expression=expression, classifiers=classifiers, field=field
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("MIT", True),
        ("MIT AND Apache-2.0", True),
        ("MIT OR GPL-2.0-only", True),
        ("MIT AND GPL-2.0-only", False),
        ("GPL-2.0-only OR LGPL-2.1-or-later", False),
        ("MPL-2.0 AND (Apache-2.0 OR MIT)", False),
        ("(Apache-2.0 OR MIT) AND BSD-3-Clause", True),
        ("Apache-2.0 WITH LLVM-exception", True),
        ("mit or apache-2.0", True),
        # torch 2.15.0's own expression: Zlib asks for no more than notice preservation.
        (
            "Apache-2.0 AND BSD-2-Clause AND BSD-3-Clause AND BSL-1.0 AND ISC AND MIT AND Zlib",
            True,
        ),
    ],
)
def test_an_expression_is_met_by_its_choices_and_needs_all_of_its_conjunctions(
    text: str, expected: bool
) -> None:
    """`OR` is the licensee's choice and `AND` is every term; operators are matched without
    regard to case because metadata in the wild writes them in lower case."""
    assert satisfied(parse(text), ALLOWED) is expected


@pytest.mark.parametrize("text", ["", "MIT AND", "(MIT", "MIT)", "OR MIT", "MIT WITH", "MIT MIT"])
def test_an_expression_that_does_not_parse_is_refused(text: str) -> None:
    with pytest.raises(LicenceSyntaxError):
        parse(text)


def test_an_expression_renders_the_way_an_entry_writes_it() -> None:
    """The rendering is what a failing line prints and what an `Accepted` entry is compared
    against, so a parse followed by a render must be stable."""
    assert render(parse("mpl-2.0 and (apache-2.0 or mit)")) == "MPL-2.0 AND (Apache-2.0 OR MIT)"
    assert render(parse("MPL-1.1 OR GPL-2.0-only")) == "MPL-1.1 OR GPL-2.0-only"


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("AGPL-3.0-only", "AGPL-3.0-only"),
        ("SSPL-1.0", "SSPL-1.0"),
        ("LicenseRef-NVIDIA-Proprietary", "LicenseRef-NVIDIA-Proprietary"),
        ("MIT AND AGPL-3.0-or-later", "AGPL-3.0-or-later"),
        ("AGPL-3.0-only OR MIT", None),
        ("GPL-2.0-or-later", None),
        ("MIT", None),
    ],
)
def test_only_an_exclusion_the_expression_requires_is_forbidden(
    text: str, found: str | None
) -> None:
    """An option on the far side of an `OR` is one the licensee need not take. GPL is not on
    the list: it attaches to conveying the software, which a hosted service does not do, and
    is admitted per package with its reopen trigger written down."""
    assert forbidden(parse(text)) == found


def test_an_spdx_expression_is_taken_whole_and_beats_the_classifiers() -> None:
    node = resolve(
        _package(expression="Apache-2.0 OR MIT", classifiers=("OSI Approved :: BSD License",))
    )
    assert render(node) == "Apache-2.0 OR MIT"


def test_classifiers_read_as_a_conjunction() -> None:
    """A flat list is not an expression: `GPL` and `MPL` classifiers may mean either, so the
    conservative reading is both, and a genuinely dual-licensed package is an explicit entry."""
    node = resolve(
        _package(
            classifiers=(
                "OSI Approved :: MIT License",
                "OSI Approved :: Mozilla Public License 2.0 (MPL 2.0)",
            )
        )
    )
    assert render(node) == "MIT AND MPL-2.0"


def test_a_classifier_that_asserts_approval_and_no_licence_is_ignored() -> None:
    node = resolve(_package(classifiers=("OSI Approved", "OSI Approved :: MIT License")))
    assert render(node) == "MIT"


def test_an_unmapped_classifier_is_refused_by_name() -> None:
    with pytest.raises(UnresolvedError, match="Some Other Licence"):
        resolve(_package(classifiers=("OSI Approved :: Some Other Licence",)))


def test_an_unversioned_lgpl_classifier_is_not_guessed_at() -> None:
    """`python-bidi` carries it while shipping the version 3 text, so a mapping would have
    recorded the wrong licence."""
    with pytest.raises(UnresolvedError):
        resolve(
            _package(
                classifiers=("OSI Approved :: GNU Library or Lesser General Public License (LGPL)",)
            )
        )


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("MIT", "MIT"),
        ("Apache License 2.0", "Apache-2.0"),
        ("BSD", "BSD-3-Clause"),
        ("3-Clause BSD License", "BSD-3-Clause"),
        ("Apache-2.0 AND MIT", "Apache-2.0 AND MIT"),
    ],
)
def test_a_short_license_field_is_read_when_nothing_better_exists(
    field: str, expected: str
) -> None:
    assert render(resolve(_package(field=field))) == expected


@pytest.mark.parametrize(
    "field",
    [None, "", "UNKNOWN", "Proprietary and confidential", "LGPLv3 or BSD", "x" * 101, "Line\nTwo"],
)
def test_a_license_field_that_is_not_a_statement_is_not_read(field: str | None) -> None:
    """A long field is a whole licence text — a file, not a statement — and an unrecognised
    short one is a guess. Neither is parsed; both need a `Verified` entry."""
    with pytest.raises(UnresolvedError):
        resolve(_package(field=field))


def test_a_permissive_package_passes() -> None:
    assert check([_package(expression="MIT")], verified=(), accepted=()) == []


def test_the_project_itself_is_not_checked() -> None:
    """Its own grant is `LicenseRef-Proprietary` (§32.90), which is the point of the check."""
    project = _package("eulen_backend", expression="LicenseRef-Proprietary")
    assert check([project], verified=(), accepted=()) == []


def test_a_licence_outside_the_allow_list_is_reported_with_the_text_that_would_admit_it() -> None:
    found = check([_package(expression="MPL-2.0")], verified=(), accepted=())

    assert len(found) == 1
    assert found[0].subject == "sample 1.0"
    assert "licensed MPL-2.0" in found[0].message
    assert "Accepted" in found[0].message


def test_an_unresolvable_package_is_reported_rather_than_skipped() -> None:
    found = check([_package(field="UNKNOWN")], verified=(), accepted=())

    assert len(found) == 1
    assert "Verified" in found[0].message


def test_an_accepted_entry_admits_exactly_the_licence_it_records() -> None:
    entry = Accepted(package="sample", licence="MPL-2.0", decision="§28, a test")

    assert check([_package(expression="MPL-2.0")], verified=(), accepted=(entry,)) == []

    # The package relicenses. The earlier decision was about something else.
    changed = check([_package(expression="LGPL-3.0-only")], verified=(), accepted=(entry,))
    assert len(changed) == 2, changed
    assert any("outside the allow-list" in violation.message for violation in changed)
    assert any("no longer resolves to the licence it records" in v.message for v in changed)


def test_an_accepted_entry_is_matched_by_the_package_s_canonical_name() -> None:
    """`pi_heif` is how the wheel names itself and `pi-heif` is how a person writes it."""
    entry = Accepted(package="pi-heif", licence="LGPL-3.0-only", decision="§28, a test")
    assert (
        check([_package("pi_heif", expression="LGPL-3.0-only")], verified=(), accepted=(entry,))
        == []
    )
    assert normalise("Pi__Heif") == "pi-heif"


@pytest.mark.parametrize("licence", ["AGPL-3.0-only", "SSPL-1.0", "LicenseRef-NVIDIA-Proprietary"])
def test_no_entry_can_admit_what_section_28_excludes(licence: str) -> None:
    """Reopening an exclusion is a founder decision made in §28 first, not a line here."""
    entry = Accepted(package="sample", licence=licence, decision="a decision that cannot hold")

    found = check([_package(expression=licence)], verified=(), accepted=(entry,))

    assert any("§28 excludes" in violation.message for violation in found), found
    assert any("no longer resolves" in violation.message for violation in found), found


def test_an_accepted_entry_for_an_absent_package_is_reported() -> None:
    entry = Accepted(package="gone", licence="MPL-2.0", decision="§28, a test")

    found = check([_package(expression="MIT")], verified=(), accepted=(entry,))

    assert len(found) == 1
    assert "is not installed" in found[0].message


def test_a_verified_entry_replaces_the_metadata_and_is_still_judged() -> None:
    """It supplies the licence and nothing else: the result goes through the same allow-list."""
    permissive = Verified(
        package="sample", version="1.0", licence="Apache-2.0", evidence="LICENSE, read"
    )
    assert check([_package(field="UNKNOWN")], verified=(permissive,), accepted=()) == []

    copyleft = Verified(
        package="sample", version="1.0", licence="AGPL-3.0-only", evidence="LICENSE, read"
    )
    found = check([_package(field="UNKNOWN")], verified=(copyleft,), accepted=())
    assert any("§28 excludes" in violation.message for violation in found), found


def test_a_verified_entry_for_an_absent_package_is_reported() -> None:
    entry = Verified(package="gone", version="1.0", licence="MIT", evidence="LICENSE, read")

    found = check([_package(expression="MIT")], verified=(entry,), accepted=())

    assert len(found) == 1
    assert "not installed" in found[0].message


def test_a_verified_entry_applies_only_to_the_release_whose_files_were_read() -> None:
    """The next release can carry another licence file, as `bibtexparser` did between 1.4.4
    ("LGPLv3 or BSD") and 2.x (MIT): an entry read at one version fails at any other rather
    than go on substituting the old text for the new."""
    entry = Verified(
        package="sample", version="0.9", licence="BSD-3-Clause", evidence="0.9's COPYING, read"
    )

    found = check([_package(expression="GPL-3.0-only")], verified=(entry,), accepted=())

    assert len(found) == 1, found
    assert "read at 0.9, and 1.0 is installed" in found[0].message
    assert "not installed" not in found[0].message


def test_a_verified_entry_at_another_release_does_not_admit_its_old_licence() -> None:
    """A mismatched entry admits nothing: its licence is not substituted, so a package that
    became copyleft is not passed on the strength of what an older release said."""
    entry = Verified(package="sample", version="0.9", licence="MIT", evidence="0.9, read")

    found = check([_package(field="UNKNOWN")], verified=(entry,), accepted=())

    assert [violation.subject for violation in found] == ["sample 1.0"]


def test_a_dual_licence_with_a_permissive_side_needs_no_entry() -> None:
    found = check([_package(expression="Apache-2.0 OR GPL-2.0-only")], verified=(), accepted=())
    assert found == []


def test_the_recorded_entries_are_consistent() -> None:
    """The register's own invariants, which need no environment to check.

    Every entry parses; no package is recorded twice; an `Accepted` entry is for a licence the
    allow-list does *not* already admit and §28 does not exclude — otherwise it admits nothing
    and is a claim with no work to do — and a `Verified` entry says what was read.
    """
    for verified in VERIFIED:
        parse(verified.licence)
        assert verified.evidence.strip(), verified.package
        assert verified.version.strip(), verified.package
    for accepted in ACCEPTED:
        node = parse(accepted.licence)
        assert render(node) == accepted.licence, f"{accepted.package} is not written as printed"
        assert not satisfied(node, ALLOWED), f"{accepted.package} needs no entry"
        assert forbidden(node) is None, f"{accepted.package} is excluded by §28"
        assert accepted.decision.strip(), accepted.package
    for entries in (VERIFIED, ACCEPTED):
        names = [normalise(entry.package) for entry in entries]
        assert len(names) == len(set(names)), "a package is recorded twice"


def test_the_entry_point_fails_on_a_violation_and_prints_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(licences, "installed_evidence", lambda: [_package(field="UNKNOWN")])
    monkeypatch.setattr(licences, "VERIFIED", ())
    monkeypatch.setattr(licences, "ACCEPTED", ())

    assert licences.main([]) == 1
    assert "sample 1.0" in capsys.readouterr().err


def test_the_entry_point_passes_a_clean_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(licences, "installed_evidence", lambda: [_package(expression="MIT")])
    monkeypatch.setattr(licences, "VERIFIED", ())
    monkeypatch.setattr(licences, "ACCEPTED", ())

    assert licences.main([]) == 0
    assert capsys.readouterr().err == ""


def test_the_entry_point_takes_no_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    assert licences.main(["somewhere"]) == 2
    assert "usage" in capsys.readouterr().err


def test_the_installed_environment_is_readable() -> None:
    """The gate's input: every distribution yields a name and a version, and `pytest`, which
    is installed wherever this runs, yields the licence evidence the resolver expects."""
    evidence = {normalise(item.name): item for item in licences.installed_evidence()}

    assert evidence, "no distribution was found"
    pytest_evidence: Callable[[], Evidence] = lambda: evidence["pytest"]  # noqa: E731
    assert pytest_evidence().version
    assert render(resolve(pytest_evidence())) == "MIT"
