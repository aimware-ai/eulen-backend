"""The files a rotation touches, and the five properties that make touching them safe.

* **Atomic.** Every write goes to a sibling temporary file and is renamed into place, so the watched
  directory never contains a half-written document for the reloader to read. The temporary file's
  extension is not `.env` or `.json`, which is also what keeps a partial write from being mistaken
  for a change by GoTrue's file watcher (`internal/reloader/reloader.go`, `isPathReloadable`).
* **Durable.** The file and the directory entry are flushed, so a rotation that reported success has
  survived a power loss. Directory flushing is POSIX; Windows has no equivalent and the rename there
  is already durable, so the platform saying so is not an error.
* **Reversible.** The previous good document is kept beside the state, and `rollback` restores it
  the same way it was written. A rotation that fails verification leaves the deployment as it was.
* **One pass at a time.** The hourly pass and one an operator runs are two processes. A pass that
  fails its check puts back what it found, which would undo what the other had done meanwhile, a
  key withdrawn included, so the second waits for the first (`alone`).
* **Isolated.** Private material is written `0600` inside directories the tool creates `0700`, and
  no method here ever returns it: `write_config` takes the document, and the audit trail records
  only identities, states and digests.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

logger = logging.getLogger("vendors.supabase_auth.rotation")

CONFIG_NAME: Final = "50-managed.json"
"""Named to sort after any other document a deployment keeps in the watch directory, because GoTrue
applies the files in sorted order and the last one wins: this tool's values must be the last word on
the keys it manages, and it manages no others."""

FILE_MODE: Final = 0o600
DIRECTORY_MODE: Final = 0o700


@dataclass(frozen=True, slots=True)
class Store:
    """The watch directory and the rotation state beside it."""

    base: Path
    config_name: str = CONFIG_NAME

    def __post_init__(self) -> None:
        # The layout exists from construction, before anything can be started against it: a
        # container that bind-mounts a directory that is not there yet gets Docker's own directory,
        # owned by root, and the first write then fails on a path the tool believed it owned.
        self._prepare()

    @property
    def config(self) -> Path:
        return self.base / "config" / self.config_name

    @property
    def config_directory(self) -> Path:
        return self.base / "config"

    @property
    def state(self) -> Path:
        return self.base / "state" / "rotation.json"

    @property
    def audit(self) -> Path:
        return self.base / "state" / "audit.jsonl"

    @property
    def previous(self) -> Path:
        return self.base / "state" / "previous" / self.config_name

    @property
    def keys_directory(self) -> Path:
        return self.base / "keys"

    @contextmanager
    def alone(self) -> Iterator[None]:
        """Keep every other pass out for the length of this one.

        The lock is the kernel's, so it ends with the process that holds it. Windows has none to
        offer, and only the tests run there.
        """
        if sys.platform == "win32":
            yield
        else:
            import fcntl

            directory = os.open(self.state.parent, os.O_RDONLY)
            try:
                try:
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    logger.info("another pass is under way: this one starts when it ends")
                    fcntl.flock(directory, fcntl.LOCK_EX)
                yield
            finally:
                os.close(directory)

    # ------------------------------------------------------------------ the managed document
    def read_config(self) -> dict[str, str]:
        if not self.config.exists():
            return {}
        loaded: Any = json.loads(self.config.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"{self.config} is not a JSON object")
        return {str(key): str(value) for key, value in loaded.items()}

    def write_config(self, values: Mapping[str, str], *, forget: Collection[str] = ()) -> str:
        """Replace the document, keeping the replaced one for rollback. Returns its digest.

        `forget` names what the kept copy must not carry either: a credential the deployment has
        given up, which a rollback has no reason to bring back.
        """
        self._prepare()
        if self.config.exists():
            kept = {name: v for name, v in self.read_config().items() if name not in forget}
            self._atomic(self.previous, _document_bytes(kept))
        body = _document_bytes(values)
        self._atomic(self.config, body)
        return hashlib.sha256(body).hexdigest()

    def rollback(self) -> bool:
        """Restore the last good document. False when there is nothing to restore."""
        if not self.previous.exists():
            return False
        self._atomic(self.config, self.previous.read_bytes())
        return True

    # ------------------------------------------------------------------ the trail and the state
    def append_audit(self, record: Mapping[str, Any]) -> None:
        self._prepare()
        line = json.dumps(dict(record), sort_keys=True) + "\n"
        with self.audit.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        self.audit.chmod(FILE_MODE)

    def read_audit(self) -> list[dict[str, Any]]:
        if not self.audit.exists():
            return []
        return [
            json.loads(line)
            for line in self.audit.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def load_state(self) -> dict[str, Any]:
        if not self.state.exists():
            return {}
        loaded: Any = json.loads(self.state.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"{self.state} is not a JSON object")
        return loaded

    def save_state(self, state: Mapping[str, Any]) -> None:
        self._prepare()
        body = json.dumps(dict(state), indent=1, sort_keys=True).encode("utf-8")
        self._atomic(self.state, body)

    # ------------------------------------------------------------------ mechanics
    def _prepare(self) -> None:
        for directory in (
            self.config_directory,
            self.state.parent,
            self.previous.parent,
            self.keys_directory,
        ):
            directory.mkdir(parents=True, exist_ok=True)
            directory.chmod(DIRECTORY_MODE)

    def _atomic(self, target: Path, body: bytes) -> None:
        temporary = target.with_name(target.name + ".tmp")
        with temporary.open("wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(FILE_MODE)
        temporary.replace(target)
        fsync_directory(target.parent)


def _document_bytes(values: Mapping[str, str]) -> bytes:
    return json.dumps(dict(sorted(values.items())), indent=1).encode("utf-8")


def fsync_directory(path: Path) -> None:
    """Flush a directory entry, so a rename survives a power loss where the platform allows it."""
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:  # Windows cannot open a directory; the rename there is already durable
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def redact(values: Mapping[str, str]) -> dict[str, str]:
    """What may be said about a document in the audit trail: a digest, never the value.

    A JWK's public half is not a secret, but the set that carries it also carries the private
    half, so the rule is uniform and simple: the trail records the shape of what changed, and
    nothing that could be used to sign or to authenticate.
    """
    return {
        key: hashlib.sha256(value.encode("utf-8")).hexdigest()[:16] for key, value in values.items()
    }
