"""Where a measurement came from: code, configuration, inputs and machine, pinned in a run header.

A number in a report is only as reproducible as the description of what produced it. The tuning
campaign said which commit the tools were at in prose, in a pre-registration written by hand; a
reader could not tell from the data whether a row came from the frozen implementation or from a
working tree three edits later. Every stage of the v2 campaign therefore writes a `run` line to
`runs.jsonl` before it writes any evidence, and every evidence row carries that run's id.

**What is pinned, and why each item is there.**

- *The retrieval code's own digest* — a SHA-256 over the source of every module that decides what a
  provider is asked and how the answers are ordered. It does not depend on git being present or on
  the tree being clean, so two runs with the same digest ran the same retrieval logic even if the
  commits differ. The git commit and a dirty flag are recorded too, for a reader who wants them.
- *The inputs' fingerprints* — the query set's content digest, the router decisions' digest, the
  grader prompt's digest. A grade attaches to the prompt that produced it; a prompt edited between
  two runs makes them two scales, which is why the digest, not the name, is what is recorded.
- *A settings snapshot* — only what shapes retrieval and is not a secret: the depths, the reranker
  route and model, the user agent, which providers were configured and which authenticated. A
  credential is recorded as a boolean, never as a value or a prefix.
- *The machine* — a label the operator gives it (`--network`), the interpreter, and the versions of
  the libraries whose behaviour the results depend on. No address: an IP in a committed file is
  personal data with no analytic value that a label does not carry.

**Nothing here reads a secret or the environment.** Settings arrive as an object.
"""

from __future__ import annotations

import hashlib
import platform
import subprocess
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any, Final

from config.base import AppSettings
from eulen.knowledge.runtime import authenticated_providers
from tools.paths import REPOSITORY_ROOT, recorded

RETRIEVAL_CODE: Final[tuple[str, ...]] = (
    "eulen/knowledge/external/plans.py",
    "eulen/knowledge/external/query.py",
    "eulen/knowledge/external/fusion.py",
    "eulen/knowledge/external/credibility.py",
    "eulen/knowledge/external/candidate_ranking.py",
    "eulen/knowledge/external/language.py",
    "eulen/knowledge/external/materialise.py",
    "eulen/knowledge/external/pacing.py",
    "eulen/knowledge/external/providers/__init__.py",
    "eulen/knowledge/external/providers/arxiv.py",
    "eulen/knowledge/external/providers/core.py",
    "eulen/knowledge/external/providers/crossref.py",
    "eulen/knowledge/external/providers/doaj.py",
    "eulen/knowledge/external/providers/openalex.py",
    "eulen/knowledge/external/providers/pubmed.py",
    "eulen/knowledge/external/providers/semanticscholar.py",
    "eulen/knowledge/external/providers/springer.py",
    "eulen/knowledge/rerank.py",
)
"""The modules whose source decides what the retrieval stack asks and how it orders the answers."""

LIBRARIES: Final[tuple[str, ...]] = ("httpx2", "openai", "lxml", "sqlalchemy", "pydantic")


def digest_text(text: str) -> str:
    """SHA-256 of text with line endings normalised, so a CRLF checkout matches an LF one."""
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def digest_files(paths: Iterable[str], *, root: Path = REPOSITORY_ROOT) -> str:
    """One digest over several files, each named by its repository path.

    The names are hashed with the contents so renaming a module, or swapping the contents of two,
    changes the digest.
    """
    combined = hashlib.sha256()
    for name in sorted(paths):
        combined.update(name.encode("utf-8"))
        combined.update(b"\x00")
        combined.update(digest_text((root / name).read_text(encoding="utf-8")).encode("ascii"))
        combined.update(b"\x00")
    return combined.hexdigest()


def git(*arguments: str, root: Path = REPOSITORY_ROOT) -> str | None:
    """`git` output, or `None` where git is absent or this is not a repository."""
    try:
        completed = subprocess.run(
            ["git", *arguments],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip()


def library_versions() -> dict[str, str]:
    """Installed versions of the libraries the results depend on."""
    versions: dict[str, str] = {}
    for name in LIBRARIES:
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = "absent"
    return versions


def settings_snapshot(settings: AppSettings) -> dict[str, Any]:
    """What shapes retrieval, with every credential reduced to whether one is configured."""
    return {
        "retrieval_candidate_limit": settings.retrieval_candidate_limit,
        "retrieval_rerank_candidates": settings.retrieval_rerank_candidates,
        "retrieval_rerank_candidates_arabic": settings.retrieval_rerank_candidates_arabic,
        "retrieval_enrichment_providers": list(settings.retrieval_enrichment_providers),
        "retrieval_enrichment_grace_seconds": settings.retrieval_enrichment_grace_seconds,
        "retrieval_top_k": settings.retrieval_top_k,
        "retrieval_reranker_model": settings.retrieval_reranker_model,
        "retrieval_reranker_base_url": settings.retrieval_reranker_base_url,
        "retrieval_reranker_timeout_seconds": settings.retrieval_reranker_timeout_seconds,
        "arabic_verification_ratio": settings.arabic_verification_ratio,
        "fetch_user_agent": settings.fetch_user_agent,
        "inference_model": settings.inference_model,
        "providers_configured": {
            "openalex": bool(settings.openalex_api_key),
            "springer": bool(settings.springer_nature_api_key),
            "pubmed": bool(settings.pubmed_api_key),
            "core": bool(settings.core_api_key),
            "semanticscholar": bool(settings.semantic_scholar_api_key),
            "contact_email": bool(settings.crossref_contact_email),
        },
        "providers_authenticated": sorted(authenticated_providers(settings)),
    }


def header(
    stage: str,
    *,
    split: str | None,
    network: str,
    settings: AppSettings,
    inputs: Mapping[str, str],
    now: datetime | None = None,
) -> dict[str, Any]:
    """The `run` line a stage writes before it writes any evidence.

    `inputs` maps a name to a digest — the query set, the router decisions, the grader prompt —
    so a run records not just the code it ran but the data it ran on.
    """
    moment = now if now is not None else datetime.now(UTC)
    status = git("status", "--porcelain")
    return {
        "kind": "run",
        "schema": "free-stack-v2",
        "run": uuid.uuid4().hex[:12],
        "stage": stage,
        "split": split,
        "started_at": moment.isoformat(),
        "now_year": moment.year,
        "network": network,
        "git": {
            "commit": git("rev-parse", "HEAD"),
            "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": None if status is None else bool(status),
        },
        "retrieval_code_sha256": digest_files(RETRIEVAL_CODE),
        "inputs": dict(inputs),
        "settings": settings_snapshot(settings),
        "python": platform.python_version(),
        "platform": platform.system(),
        "libraries": library_versions(),
    }


def input_digest(path: Path) -> str:
    """A committed input's digest, named by the repository path it lives at."""
    return f"{recorded(path)}@{digest_text(path.read_text(encoding='utf-8'))}"


__all__ = [
    "LIBRARIES",
    "RETRIEVAL_CODE",
    "digest_files",
    "digest_text",
    "git",
    "header",
    "input_digest",
    "library_versions",
    "settings_snapshot",
]
