"""The licence allow-list gate (§28).

`EULEN_BACKEND_ARCHITECTURE.md` §28 ends: *"Every dependency added after this document is
written carries a licence check as part of its adoption, not after it."* Until this rule
existed that sentence was a process, and the register above it listed eight entries against a
lock of nearly three hundred packages. Nothing evaluated the rest, so a transitive dependency
that arrived under the GPL, the AGPL or a vendor's proprietary terms was found by whoever read
the lock next — the "discovered months apart by different engineers" outcome §28 exists to
prevent. This is the check, run where the dependency is installed: the lint job in CI, over the
environment `uv sync --frozen --all-groups` builds.

**The evidence is the package's own metadata, in a fixed order of trust.** A PEP 639
`License-Expression` is an SPDX expression the author wrote for the purpose, so it is taken
whole when it is present. Without one, the `License ::` classifiers are the next-best
structured statement; without those, a *short* `License` field is read, because a field that
carries a whole licence text (`ragas`, `rerankers`, `tiktoken` ship their `LICENSE` there) is
a file rather than a statement and cannot be parsed. A package none of these resolves is not
guessed at: it fails, and the fix is a `Verified` entry that records which file was read.

**Deny by default, and `OR` is a choice while a list of classifiers is not.** An SPDX
expression `A OR B` offers the licensee either, so it is acceptable when one side is. A flat
list of classifiers is not an expression — a package listing `GPL` and `MPL` classifiers may
mean either — so it is read as `AND`, the conservative reading, and a genuinely dual-licensed
package is then an explicit `Accepted` entry that names the licence it is used under. That
entry *is* the §28 decision: it carries the row or the founder decision it rests on, and it
pins the exact licence the metadata resolved to, so a package that later changes licence stops
matching and fails rather than inheriting the earlier decision.

**Some families are not decisions anyone can make here.** `FORBIDDEN` names the licences §28
excludes outright — the network-copyleft and source-available terms it records for Firecrawl's
server, PyMuPDF, MinerU and Browserless, and any proprietary grant. A package that resolves to
one of them fails even with an `Accepted` entry, because reopening an exclusion is a founder
decision made in §28 first and not a line in this file.

A stale entry fails, in the same shape `tools/unused_code.py` closes: an `Accepted` entry
whose package is no longer installed or no longer resolves to what it records, or a `Verified`
entry whose package is no longer installed or is installed at a release other than the one
whose files were read, is a claim about the dependency graph that has stopped being true. Run
it from a fully synchronised environment (`uv sync --frozen --all-groups`, as CI does); against
a partial one, an entry for an absent group reads as stale.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Final

PROJECT: Final = "eulen-backend"
"""The distribution this repository builds. Its own grant is `LicenseRef-Proprietary`
(`pyproject.toml`, §32.90), which is the point of the check rather than a finding of it."""

ALLOWED: Final[frozenset[str]] = frozenset(
    {
        "0BSD",
        "Apache-2.0",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "BSL-1.0",
        "CNRI-Python",
        "ISC",
        "LicenseRef-PublicDomain",
        "MIT",
        "MIT-0",
        "MIT-CMU",
        "PSF-2.0",
        "TCL",
        "Zlib",
    }
)
"""The SPDX identifiers a package may carry with no decision attached.

Permissive terms only: they ask for attribution and no disclosure, whether the software is
distributed or only run, and a public-domain dedication asks for nothing. Everything else —
weak and strong copyleft included — is an `Accepted` entry, because "file-level" and
"dynamically linked" and "never conveyed" are claims about *how a package is used* and the gate
cannot see that."""

FORBIDDEN: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"^AGPL-"),
    re.compile(r"^SSPL-"),
    re.compile(r"^LicenseRef-.*Proprietary", re.IGNORECASE),
)
"""Identifiers no `Accepted` entry can admit: the exclusions §28 records.

AGPL is Firecrawl's server, PyMuPDF and MinerU; SSPL is Browserless; proprietary covers
`llama-parse` and the `nvidia-*` CUDA wheels, which are excluded while the CPU index pin on
`torch` holds (`pyproject.toml`). A network-use or source-available term attaches to running
the software, which is all Eulen does, so no reading of "hosted only" makes these acceptable;
copyleft that attaches to *conveying* it (GPL, LGPL) does not bind a hosted service, and is
admitted per package with the reopen trigger written down."""


class LicenceSyntaxError(ValueError):
    """An SPDX expression that does not parse."""


class UnresolvedError(ValueError):
    """The package's metadata states no licence the gate can read."""


type Node = str | tuple[str, tuple[Node, ...]]
"""An expression: a licence identifier, or `("AND" | "OR", operands)`."""

_TOKEN = re.compile(r"\(|\)|[^\s()]+")

_LEGACY_FIELD: Final[dict[str, str]] = {
    "apache license 2.0": "Apache-2.0",
    "apache 2.0 license": "Apache-2.0",
    "3-clause bsd license": "BSD-3-Clause",
    "bsd": "BSD-3-Clause",
}
"""Free-text `License` values seen in the lock that are a licence's name rather than its
identifier. `BSD` alone is ambiguous between the two- and three-clause forms; both are in
`ALLOWED`, so resolving it to the three-clause form changes nothing the gate decides. An
unlisted value is `UnresolvedError`, never a guess."""

_CLASSIFIER: Final[dict[str, str]] = {
    "OSI Approved :: MIT License": "MIT",
    "OSI Approved :: BSD License": "BSD-3-Clause",
    "OSI Approved :: Apache Software License": "Apache-2.0",
    "OSI Approved :: Python Software Foundation License": "PSF-2.0",
    "OSI Approved :: ISC License (ISCL)": "ISC",
    "OSI Approved :: Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "OSI Approved :: Mozilla Public License 1.1 (MPL 1.1)": "MPL-1.1",
    "OSI Approved :: GNU Lesser General Public License v2 or later (LGPLv2+)": (
        "LGPL-2.0-or-later"
    ),
    "OSI Approved :: GNU Lesser General Public License v3 (LGPLv3)": "LGPL-3.0-only",
    "OSI Approved :: GNU General Public License v2 or later (GPLv2+)": "GPL-2.0-or-later",
    "OSI Approved :: GNU General Public License v3 (GPLv3)": "GPL-3.0-only",
    "OSI Approved :: GNU Affero General Public License v3": "AGPL-3.0-only",
    "Other/Proprietary License": "LicenseRef-Proprietary",
}
"""A `License ::` classifier, minus its `License :: ` prefix, and the SPDX identifier it
states. An unlisted classifier is `UnresolvedError`, which names it so the mapping is added by a
person who has read what it means. "GNU Library or Lesser General Public License (LGPL)" is
deliberately unlisted: it names no version, and `python-bidi` carries it while shipping the
version 3 text — a mapping would have guessed, and a guess is what a `Verified` entry replaces."""

_NO_INFORMATION: Final[frozenset[str]] = frozenset({"OSI Approved", "DFSG approved"})
"""Classifiers that assert approval and no licence."""

_PUBLIC_DOMAIN: Final = "Public Domain"
"""The classifier for a dedication rather than a licence, carried as an identifier of its own
(`LicenseRef-PublicDomain`), which `ALLOWED` admits: it asks for nothing."""


@dataclass(frozen=True, slots=True)
class Evidence:
    """What one installed distribution says about its own licence."""

    name: str
    version: str
    expression: str | None
    classifiers: tuple[str, ...]
    field: str | None


@dataclass(frozen=True, slots=True)
class Verified:
    """A licence read from the package itself, for metadata the gate cannot parse.

    `licence` is the SPDX expression that replaces the metadata's, and `evidence` says what was
    read to arrive at it — the file, the line, the date — so the entry is a statement a
    reviewer can check rather than a verdict. It supplies the licence and nothing else: the
    result still goes through `ALLOWED`, `FORBIDDEN` and `Accepted` like any other.

    `version` is the release whose files were read, and the entry applies to that release
    only. What was read is a file inside one wheel, and the next release can carry another:
    `bibtexparser` went from "LGPLv3 or BSD" at 1.4.4 to MIT at 2.x, and an entry that
    outlived the upgrade would have gone on substituting the old text for the new. A
    different installed version fails until the files are read again.
    """

    package: str
    version: str
    licence: str
    evidence: str


@dataclass(frozen=True, slots=True)
class Accepted:
    """A package whose licence is outside `ALLOWED`, and the decision that admits it.

    `licence` is the expression the metadata resolves to, written as the gate prints it, and
    the entry applies only while the package still resolves to exactly that. `decision` is the
    §28 row or the founder decision the acceptance rests on, with the reason it holds — which
    is what makes this a register rather than a suppression list.
    """

    package: str
    licence: str
    decision: str


@dataclass(frozen=True, slots=True)
class Violation:
    """One rule failure, rendered as a single line."""

    subject: str
    message: str

    def render(self) -> str:
        return f"{self.subject}: {self.message}"


VERIFIED: Final[tuple[Verified, ...]] = (
    Verified(
        package="bibtexparser",
        version="1.4.4",
        licence="BSD-3-Clause OR LGPL-3.0-only",
        evidence=(
            "1.4.4's COPYING: 'distributed under a dual license (at your choice)' — the "
            "three-clause BSD text, then the LGPL v3 (read 2026-10-18). `pyproject.toml` "
            "called it MIT, which neither text is"
        ),
    ),
    Verified(
        package="crc32c",
        version="2.9",
        licence="LGPL-2.1-or-later",
        evidence=(
            "2.9's LICENSE is the LGPL v2.1 text and its License field says "
            "LGPL-2.1-or-later (read 2026-10-18); the classifier says 'v2 or later'. It also "
            "bundles google-crc32c and slice-by-8, both BSD-style"
        ),
    ),
    Verified(
        package="pypdfium2",
        version="5.15.2",
        licence="Apache-2.0 AND BSD-3-Clause",
        evidence=(
            "5.15.2's License field is 'BSD-3-Clause, Apache-2.0, dependency licenses'; "
            "every file under licenses/ in the manylinux_2_17_x86_64 wheel the lock pins was "
            "read (read 2026-11-21, sha256 dc31aea5…1e37 as locked): LICENSES/ holds "
            "Apache-2.0 and BSD-3-Clause for the code and CC-BY-4.0 for the data files its "
            "REUSE.toml names; BUILD_LICENSES/ holds abseil, llvm-libc and highway Apache-2.0, "
            "dragonbox Apache-2.0 with the LLVM exception or Boost-1.0, fast_float, simdutf, "
            "pdfium-binaries, lcms and HarfBuzz's 'Old MIT', pdfium BSD with Apache-2.0, "
            "openjpeg BSD, freetype FTL, ICU Unicode-3.0 (its two GPL notices are ICU4C's "
            "aclocal.m4 and config.guess build scripts, under the Autoconf exception), "
            "libjpeg-turbo IJG and BSD, libpng, zlib, libtiff's notice licence and Anti-Grain "
            "Geometry 2.3's notice-only grant — all permissive. 5.15.2 ships every platform's "
            "notices in every wheel: android/ (catapult BSD, cpu_features Apache-2.0 and BSD, "
            "libunwind Apache-2.0 with the LLVM exception), v8_xfa/ (V8, inspector_protocol "
            "and strongtalk BSD, fp16 MIT, fdlibm's notice grant, bigint public domain), "
            "pbin_and_sbuild/ (brotli MIT, libyuv BSD), pbin_musl/ (musl MIT, parts BSD) and "
            "cibw_musl/ (libgcc and libstdc++, GPL-3.0 with the GCC Runtime Library "
            "Exception) — and none of the GCC or musl code is in this wheel: it bundles one "
            "library, pypdfium2_raw/libpdfium.so, built against LLVM's libc++ and linking the "
            "system's libgcc_s dynamically rather than carrying it. Against 5.15.0 "
            "(837520be…aea5): SHARED_LICENSES/ became SHARED/ and pdfium-binaries_musl/ "
            "became pbin_musl/ with byte-identical files, highway and pdfium #include the "
            "shared Apache-2.0 text instead of copying it, and pbin_and_sbuild/ is new — "
            "notices for the Brotli decoder and libyuv, whose symbols 5.15.0's libpdfium.so "
            "already carried. The library's DT_NEEDED is unchanged"
        ),
    ),
    Verified(
        package="pyphen",
        version="0.18.1",
        licence="GPL-2.0-or-later OR LGPL-2.1-or-later OR MPL-1.1",
        evidence=(
            "0.18.1's LICENSE: 'released under the GPL 2.0+/LGPL 2.1+/MPL 1.1 tri-license', "
            "with COPYING.GPL, COPYING.LGPL and COPYING.MPL beside it (read 2026-10-18). "
            "Its classifiers list the three, which read as a conjunction"
        ),
    ),
    Verified(
        package="python-bidi",
        version="0.6.11",
        licence="LGPL-3.0-only",
        evidence=(
            "0.6.11 ships COPYING.LESSER (LGPL v3) beside COPYING (GPL v3), the layout of an "
            "LGPL-3.0 project (read 2026-10-18); its only classifier names 'LGPL' without a "
            "version"
        ),
    ),
    Verified(
        package="ragas",
        version="0.4.4",
        licence="Apache-2.0",
        evidence=(
            "0.4.4 carries its LICENSE as the License field: the Apache License, Version 2.0, "
            "January 2004 (read 2026-11-16)"
        ),
    ),
    Verified(
        package="rerankers",
        version="0.10.0",
        licence="Apache-2.0",
        evidence=(
            "0.10.0 carries its LICENSE as the License field: the Apache License, Version "
            "2.0, January 2004 (read 2026-10-18)"
        ),
    ),
    Verified(
        package="tiktoken",
        version="0.14.0",
        licence="MIT",
        evidence=(
            "0.14.0 carries its LICENSE as the License field: 'MIT License, Copyright (c) "
            "2022 OpenAI, Shantanu Jain' (read 2026-10-18)"
        ),
    ),
)
"""Licences read from the package where its metadata states none the gate can parse."""

ACCEPTED: Final[tuple[Accepted, ...]] = (
    Accepted(
        package="certifi",
        licence="MPL-2.0",
        decision=(
            "§28, founders 2026-10-18: MPL-2.0 is file-level weak copyleft with no network-use "
            "clause; certifi ships Mozilla's CA bundle unmodified"
        ),
    ),
    Accepted(
        package="crc32c",
        licence="LGPL-2.1-or-later",
        decision=(
            "§28, founders 2026-10-18: `bakeoff` group only (paddlex → aistudio-sdk → "
            "bce-python-sdk), installed in no deployed process role"
        ),
    ),
    Accepted(
        package="hypothesis",
        licence="MPL-2.0",
        decision=(
            "§28, founders 2026-10-18 (recorded in `pyproject.toml` since adoption): `dev` "
            "group only; file-level, and no hypothesis file is modified or redistributed"
        ),
    ),
    Accepted(
        package="mutagen",
        licence="GPL-2.0-or-later",
        decision=(
            "§28, founders 2026-10-18: used hosted-only, in the `ingest` group, to read an "
            "upload's duration; Eulen has not conveyed it. Reopened by any shipment of an "
            "image or wheel outside Eulen's own infrastructure — the pi-heif row's trigger"
        ),
    ),
    Accepted(
        package="orjson",
        licence="MPL-2.0 AND (Apache-2.0 OR MIT)",
        decision=(
            "§28, founders 2026-10-18: `dev` group only; the MPL-2.0 part is file-level, and "
            "the rest is used under Apache-2.0 or MIT"
        ),
    ),
    Accepted(
        package="pathspec",
        licence="MPL-2.0",
        decision=(
            "§28, founders 2026-10-18: `dev` group only; file-level weak copyleft, unmodified"
        ),
    ),
    Accepted(
        package="pi-heif",
        licence="LGPL-3.0-only",
        decision=(
            "§28 pi-heif row, founders 2026-10-12, extended 2026-12-29 from the `ingest` group to "
            "every backend service: decode-only, dynamically linked, replaceable by the user; "
            "reopened by any shipment outside Eulen's own infrastructure"
        ),
    ),
    Accepted(
        package="pyphen",
        licence="GPL-2.0-or-later OR LGPL-2.1-or-later OR MPL-1.1",
        decision=(
            "§28, founders 2026-10-18: used under MPL-1.1, the option taken for `tld`, whose "
            "reasoning applies unchanged (file-level, no network-use clause); WeasyPrint's "
            "hyphenation dictionary"
        ),
    ),
    Accepted(
        package="python-bidi",
        licence="LGPL-3.0-only",
        decision=(
            "§28, founders 2026-10-18: `bakeoff` group only (easyocr, paddlex), installed in "
            "no deployed process role"
        ),
    ),
    Accepted(
        package="tld",
        licence="MPL-1.1 OR GPL-2.0-only OR LGPL-2.1-or-later",
        decision=(
            "§28, founders 2026-10-18: used under MPL-1.1, file-level weak copyleft with no "
            "network-use clause (recorded in `pyproject.toml` since adoption); arrives through "
            "courlan, from trafilatura"
        ),
    ),
    Accepted(
        package="tqdm",
        licence="MPL-2.0 AND MIT",
        decision=(
            "§28, founders 2026-10-18: MPL-2.0 covers the files tqdm marks as such, "
            "unmodified; the rest is MIT"
        ),
    ),
)
"""Packages outside `ALLOWED`, each with the §28 decision that admits it."""


def normalise(name: str) -> str:
    """PEP 503's canonical form, which is how a package is named in an entry."""
    return re.sub(r"[-_.]+", "-", name).lower()


_CASE: Final[dict[str, str]] = {
    identifier.lower(): identifier
    for identifier in (
        *ALLOWED,
        "MPL-1.1",
        "MPL-2.0",
        "LGPL-2.0-or-later",
        "LGPL-2.1-or-later",
        "LGPL-3.0-only",
        "GPL-2.0-only",
        "GPL-2.0-or-later",
        "GPL-3.0-only",
        "AGPL-3.0-only",
        "LicenseRef-Proprietary",
    )
}
"""SPDX identifiers are case-insensitive and metadata in the wild is not consistent, so an
identifier is folded to the spelling used here before it is compared or printed."""


class _Parser:
    """SPDX expression grammar: `OR` binds loosest, then `AND`, then `WITH`, then parentheses."""

    def __init__(self, text: str) -> None:
        self._tokens = _TOKEN.findall(text)
        self._at = 0

    def parse(self) -> Node:
        node = self._or()
        if self._at != len(self._tokens):
            raise LicenceSyntaxError(f"unexpected {self._tokens[self._at]!r}")
        return node

    def _peek(self) -> str | None:
        return self._tokens[self._at] if self._at < len(self._tokens) else None

    def _operator(self, word: str) -> bool:
        if (token := self._peek()) is not None and token.upper() == word:
            self._at += 1
            return True
        return False

    def _or(self) -> Node:
        operands = [self._and()]
        while self._operator("OR"):
            operands.append(self._and())
        return operands[0] if len(operands) == 1 else ("OR", tuple(operands))

    def _and(self) -> Node:
        operands = [self._with()]
        while self._operator("AND"):
            operands.append(self._with())
        return operands[0] if len(operands) == 1 else ("AND", tuple(operands))

    def _with(self) -> Node:
        base = self._atom()
        if self._operator("WITH"):
            # An exception narrows the obligations of the licence it modifies, so the
            # expression is judged by the licence it is an exception *to*.
            if self._peek() is None:
                raise LicenceSyntaxError("WITH has no exception")
            self._at += 1
        return base

    def _atom(self) -> Node:
        token = self._peek()
        if token is None:
            raise LicenceSyntaxError("the expression ends where a licence was expected")
        self._at += 1
        if token == "(":
            node = self._or()
            if self._peek() != ")":
                raise LicenceSyntaxError("unclosed parenthesis")
            self._at += 1
            return node
        if token in {")"} or token.upper() in {"AND", "OR", "WITH"}:
            raise LicenceSyntaxError(f"unexpected {token!r}")
        return _CASE.get(token.lower(), token)


def parse(text: str) -> Node:
    """An SPDX expression as a tree. Raises `LicenceSyntaxError` where it is not one."""
    return _Parser(text).parse()


def render(node: Node) -> str:
    """The expression as the gate prints it, which is how an `Accepted` entry writes it."""
    if isinstance(node, str):
        return node
    operator, operands = node
    inner = [
        render(operand) if isinstance(operand, str) else f"({render(operand)})"
        for operand in operands
    ]
    return f" {operator} ".join(inner)


def identifiers(node: Node) -> Iterator[str]:
    """Every licence identifier in an expression, on either side of an `OR`."""
    if isinstance(node, str):
        yield node
        return
    for operand in node[1]:
        yield from identifiers(operand)


def satisfied(node: Node, allowed: frozenset[str]) -> bool:
    """Whether an expression can be met using only `allowed` licences.

    `A OR B` is met by either side. `A AND B` needs both.
    """
    if isinstance(node, str):
        return node in allowed
    operator, operands = node
    results = (satisfied(operand, allowed) for operand in operands)
    return any(results) if operator == "OR" else all(results)


def forbidden(node: Node) -> str | None:
    """The first forbidden identifier that the expression *requires*, or `None`.

    An identifier on the far side of an `OR` is an option the licensee does not have to take,
    so only an identifier no alternative avoids counts: `GPL-2.0-only OR MIT` requires nothing
    forbidden, `GPL-2.0-only AND MIT` requires the GPL.
    """
    if isinstance(node, str):
        return node if any(pattern.search(node) for pattern in FORBIDDEN) else None
    operator, operands = node
    found = [forbidden(operand) for operand in operands]
    if operator == "OR":
        return None if any(item is None for item in found) else found[0]
    return next((item for item in found if item is not None), None)


def resolve(evidence: Evidence) -> Node:
    """The licence expression a distribution's metadata states. Raises `UnresolvedError`."""
    try:
        if evidence.expression:
            return parse(evidence.expression)
        stated = _classified(evidence.classifiers)
        if stated:
            return stated[0] if len(stated) == 1 else ("AND", tuple(stated))
        field = (evidence.field or "").strip()
        if field and field != "UNKNOWN" and "\n" not in field and len(field) <= 100:
            return _field(field)
    except LicenceSyntaxError as error:
        raise UnresolvedError(
            f"its licence metadata is not an SPDX expression ({error})"
        ) from error
    raise UnresolvedError(
        "its metadata states no licence the gate can read; add a `Verified` entry saying "
        "which file was read"
    )


def _classified(classifiers: Iterable[str]) -> list[Node]:
    found: list[Node] = []
    for classifier in classifiers:
        if classifier in _NO_INFORMATION:
            continue
        if classifier == _PUBLIC_DOMAIN:
            found.append("LicenseRef-PublicDomain")
        elif (identifier := _CLASSIFIER.get(classifier)) is not None:
            found.append(identifier)
        else:
            raise UnresolvedError(
                f"its classifier 'License :: {classifier}' is not one the gate maps; add it "
                "to `_CLASSIFIER` once its terms are read"
            )
    return found


def _field(field: str) -> Node:
    if (identifier := _LEGACY_FIELD.get(field.lower())) is not None:
        return identifier
    try:
        node = parse(field)
    except LicenceSyntaxError:
        node = None
    if node is not None and all(
        identifier.lower() in _CASE or identifier.startswith("LicenseRef-")
        for identifier in identifiers(node)
    ):
        return node
    raise UnresolvedError(f"its License field {field!r} is not an identifier the gate knows")


def evidence_of(distribution: metadata.Distribution) -> Evidence:
    """The licence statements of one installed distribution."""
    meta = distribution.metadata
    return Evidence(
        name=meta["Name"],
        version=distribution.version,
        expression=meta.get("License-Expression"),
        classifiers=tuple(
            classifier.removeprefix("License :: ")
            for classifier in meta.get_all("Classifier") or ()
            if classifier.startswith("License ::")
        ),
        field=meta.get("License"),
    )


def check(
    installed: Iterable[Evidence],
    *,
    verified: Iterable[Verified],
    accepted: Iterable[Accepted],
) -> list[Violation]:
    """Evaluate every installed distribution, and return every failure."""
    verifications = {normalise(item.package): item for item in verified}
    acceptances = {normalise(item.package): item for item in accepted}
    used_verifications: set[str] = set()
    used_acceptances: set[str] = set()
    violations: list[Violation] = []
    seen: set[str] = set()

    for evidence in sorted(installed, key=lambda item: normalise(item.name)):
        key = normalise(evidence.name)
        if key == PROJECT:
            continue
        seen.add(key)
        subject = f"{evidence.name} {evidence.version}"

        verification = verifications.get(key)
        if verification is not None:
            used_verifications.add(key)
            if verification.version != evidence.version:
                violations.append(
                    Violation(
                        subject,
                        f"a `Verified` entry read at {verification.version}, and "
                        f"{evidence.version} is installed. Its evidence "
                        f"({verification.evidence}) describes another release's files; read "
                        "this release's and update the entry.",
                    )
                )
                continue
        try:
            node = parse(verification.licence) if verification is not None else resolve(evidence)
        except (UnresolvedError, LicenceSyntaxError) as error:
            violations.append(Violation(subject, str(error)))
            continue

        rendered = render(node)
        if (excluded := forbidden(node)) is not None:
            violations.append(
                Violation(
                    subject,
                    f"licensed {rendered}, and {excluded} is a licence §28 excludes. An entry "
                    "cannot admit it; reopening an exclusion is a founder decision made in "
                    "§28 first.",
                )
            )
            continue
        if satisfied(node, ALLOWED):
            continue
        acceptance = acceptances.get(key)
        if acceptance is not None and render(parse(acceptance.licence)) == rendered:
            used_acceptances.add(key)
            continue
        violations.append(
            Violation(
                subject,
                f"licensed {rendered}, which is outside the allow-list. Replace the "
                "dependency, or record the decision as an `Accepted` entry naming the §28 row "
                "or founder decision it rests on.",
            )
        )

    for key, verification in verifications.items():
        if key not in used_verifications:
            violations.append(
                Violation(
                    verification.package,
                    "a `Verified` entry for a package that is not installed. Its evidence "
                    f"({verification.evidence}) is no longer a claim about this graph; remove it.",
                )
            )
    for key, acceptance in acceptances.items():
        if key not in used_acceptances:
            reason = (
                "is not installed"
                if key not in seen
                else "no longer resolves to the licence it records"
            )
            violations.append(
                Violation(
                    acceptance.package,
                    f"an `Accepted` entry for a package that {reason} ({acceptance.licence}). "
                    f"The decision it records ({acceptance.decision}) was made about "
                    "something else; remove it, or review the new licence first.",
                )
            )
    return violations


def installed_evidence() -> list[Evidence]:
    """Evidence for every distribution in the running interpreter's environment."""
    return [evidence_of(distribution) for distribution in metadata.distributions()]


def main(argv: list[str] | None = None) -> int:
    """Entry point. Takes no arguments; the environment it runs in is the graph it checks."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments:
        print(f"usage: python -m {Path(__file__).stem}", file=sys.stderr)  # noqa: T201
        return 2
    violations = check(installed_evidence(), verified=VERIFIED, accepted=ACCEPTED)
    # A lint rule's findings are its output, not diagnostics, so they go to stderr as plain
    # lines rather than through the structured logger (§25.1 governs the application's log
    # stream, not a developer tool's console).
    for violation in violations:
        print(violation.render(), file=sys.stderr)  # noqa: T201
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
