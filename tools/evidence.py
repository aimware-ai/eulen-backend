"""Complete, reproducible evidence capture for the launch-readiness benchmarks (§33.1, §32.72).

The load test and its kin are measurements, and a measurement that reports a number without
the observations behind it is a claim rather than evidence. This module is where the
observations are kept: the exact request payload sent, the exact response returned, the
per-request timing and token reconciliation, and a manifest that fixes the configuration so
any of it can be checked afterwards — offline, without re-spending.

**Raw and processed, side by side.** `requests.jsonl.gz`, `responses.jsonl` and
`observations.jsonl` are the raw record; `report.json` is the derivation, and it is always
regenerable from the raw files. A reader who distrusts an aggregate can rebuild it.

**The prompt corpus is archived, not discarded.** The request payloads are the largest files
by far and the one part a reader is most likely to want verbatim, so they are written in full
and gzipped on finalize rather than summarised. Each request line also carries its own
SHA-256, so a corpus regenerated from a recorded seed can be proven byte-identical.

**Secrets are excluded by construction, not by remembering to redact.** Only the request and
response *bodies* are written — never a transport header — so the provider credential, which
lives in an `Authorization` header the SDK adds, has no path into the dataset. The one place
external text can intrude is a provider error message, and every observation string passes
through the shared §21.1 scrubber before it is written. This is the same `Redactor` the
logging boundary and the tool-error path use, deliberately: two credential rules that drift
apart are worse than one that is imperfect.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any, Final

from eulen.knowledge.external.scrub import scrub_text
from eulen.observability.redaction import Redactor

REQUESTS: Final = "requests.jsonl"
ARCHIVED_REQUESTS: Final = "requests.jsonl.gz"
RESPONSES: Final = "responses.jsonl"
OBSERVATIONS: Final = "observations.jsonl"
MANIFEST: Final = "manifest.json"
REPORT: Final = "report.json"
CHECKSUMS: Final = "SHA256SUMS"
"""The files a complete dataset is made of. `requests.jsonl` is transient — it is archived to
`requests.jsonl.gz` on finalize and the plain file removed, so only the `.gz` is committed."""


def sha256_text(text: str) -> str:
    """SHA-256 of one string, as the per-payload digest the manifest records."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    """SHA-256 of a file, read in chunks so a large one does not have to fit in memory."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


class EvidenceRecorder:
    """Streams one run's raw evidence to a directory, then seals it with a manifest.

    Streaming rather than accumulating: a 256K-token prompt corpus is hundreds of megabytes,
    and holding it in memory to write it at the end would make the instrument's own footprint
    a variable in the measurement.
    """

    def __init__(self, directory: Path, redactor: Redactor) -> None:
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self._redactor = redactor
        self._requests: IO[str] = (directory / REQUESTS).open("w", encoding="utf-8", newline="\n")
        self._responses: IO[str] = (directory / RESPONSES).open("w", encoding="utf-8", newline="\n")
        self._observations: IO[str] = (directory / OBSERVATIONS).open(
            "w", encoding="utf-8", newline="\n"
        )

    def request(self, payload: Mapping[str, Any], *, payload_sha256: str) -> None:
        """One request body exactly as it went on the wire, with its own digest."""
        record = dict(payload)
        record["_payload_sha256"] = payload_sha256
        _write(self._requests, record)

    def response(self, record: Mapping[str, Any]) -> None:
        """One response body, with the provider's own `usage` block."""
        _write(self._responses, dict(record))

    def observation(self, record: Mapping[str, Any]) -> None:
        """One request's timing and reconciliation. Every string is scrubbed (§21.1)."""
        _write(
            self._observations,
            {key: _scrub(value, self._redactor) for key, value in record.items()},
        )

    def finalize(self, *, manifest: Mapping[str, Any], report: Mapping[str, Any]) -> dict[str, Any]:
        """Close the raw files, write the derived report, and seal the dataset.

        The manifest is written after the report so it can carry the report's digest, and the
        checksums are written last so they cover everything a reader would verify.
        """
        self._requests.close()
        self._responses.close()
        self._observations.close()
        self._archive_requests()
        _write_json(self.directory / REPORT, report)
        files = {
            name: sha256_file(self.directory / name)
            for name in (ARCHIVED_REQUESTS, RESPONSES, OBSERVATIONS, REPORT)
        }
        full = dict(manifest)
        full["files"] = files
        manifest_path = self.directory / MANIFEST
        _write_json(manifest_path, full)
        checksums = dict(files)
        checksums[MANIFEST] = sha256_file(manifest_path)
        lines = "".join(f"{digest}  {name}\n" for name, digest in checksums.items())
        (self.directory / CHECKSUMS).write_text(lines, encoding="utf-8", newline="\n")
        return full

    def _archive_requests(self) -> None:
        """gzip the prompt corpus and drop the plain file, so the dataset keeps the bytes at a
        fraction of the size — the payloads are highly redundant prose, which compresses hard."""
        source = self.directory / REQUESTS
        destination = self.directory / ARCHIVED_REQUESTS
        with source.open("rb") as src, gzip.open(destination, "wb") as dst:
            while chunk := src.read(1 << 20):
                dst.write(chunk)
        source.unlink()


def _write(handle: IO[str], record: Mapping[str, Any]) -> None:
    handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    # `newline="\n"` explicitly: the default translates "\n" to os.linesep, so on Windows
    # these files would be CRLF while the `.jsonl` streams (opened with `newline="\n"`) are
    # LF — and the SHA-256s would then only verify on the platform that produced them.
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _scrub(value: object, redactor: Redactor) -> object:
    """Redact one field's string leaves, walking nested structures the same way the recorder
    writes them."""
    if isinstance(value, str):
        return scrub_text(value, redactor)
    if isinstance(value, Mapping):
        return {key: _scrub(item, redactor) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(item, redactor) for item in value]
    return value


__all__ = [
    "ARCHIVED_REQUESTS",
    "CHECKSUMS",
    "MANIFEST",
    "OBSERVATIONS",
    "REPORT",
    "REQUESTS",
    "RESPONSES",
    "EvidenceRecorder",
    "sha256_file",
    "sha256_text",
]
