# ruff: noqa: T201, PTH207, PTH123
# (stdout is the workflow-command channel; glob.glob is the recursive-glob semantics the
# upload-artifact patterns need, and this script is a standalone CI tool, not application code.)
"""Upload and download CI artifacts through Cloudflare R2 (S3 API), not GitHub's artifact store.

Why this exists: GitHub bills artifact storage in GB-hours against a monthly allowance, and when
the allowance is spent every ``actions/upload-artifact`` call fails with "Artifact storage quota
has been hit" — turning a green test run red at its last step. R2 has no such cliff (10 GB-month
free, zero egress), and compute is already off-loaded the same way (Namespace runners).

Layout of the bucket: ``ci/<owner>/<repo>/<run_id>-<attempt>/<artifact name>/<repo-relative path>``.
A 30-day lifecycle rule on the bucket (``expire-ci-artifacts-30d``) removes everything; nothing in
this script deletes.

Semantics follow ``actions/upload-artifact`` / ``download-artifact`` where the workflows rely on
them: newline-separated glob patterns (``**`` recursive, a directory means every file under it),
``if-no-files-found`` of ``error`` | ``warn`` | ``ignore``, and download by exact name or by glob
``pattern`` into one sub-directory per artifact.

An unconfigured store (no endpoint — a pull request from a fork gets no secrets) is a warning and
exit 0, never a failure: the build must not be red because evidence has nowhere to go.

Standard library plus ``boto3``, imported lazily so the pure helpers are testable without it.
"""

from __future__ import annotations

import argparse
import fnmatch
import glob
import os
import posixpath
import sys
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

WORKERS = 8
NO_FILES_POLICIES = ("error", "warn", "ignore")


class ArtifactError(RuntimeError):
    """A failure the step should fail on."""


def prefix_for(repository: str, run_id: str, attempt: str) -> str:
    """The key prefix every artifact of one workflow run shares."""
    for value in (repository, run_id, attempt):
        if not value or value.startswith("/") or ".." in value.split("/"):
            raise ArtifactError(f"unusable run coordinates: {value!r}")
    return f"ci/{repository}/{run_id}-{attempt}"


def artifact_key(prefix: str, name: str, relative: str) -> str:
    """The object key of one file of artifact ``name``."""
    if not name or "/" in name or name in {".", ".."}:
        raise ArtifactError(f"an artifact name is one path segment, not {name!r}")
    cleaned = posixpath.normpath(relative.replace("\\", "/")).lstrip("/")
    if cleaned.startswith("..") or cleaned in {"", "."}:
        raise ArtifactError(f"a path outside the workspace cannot be uploaded: {relative!r}")
    return f"{prefix}/{name}/{cleaned}"


def collect(patterns: Iterable[str], root: Path) -> list[Path]:
    """Every regular file the glob patterns name, relative to ``root``, de-duplicated and sorted."""
    found: dict[str, Path] = {}
    for raw in patterns:
        pattern = raw.strip()
        if not pattern:
            continue
        for hit in glob.glob(str(root / pattern), recursive=True):
            path = Path(hit)
            members = [path] if path.is_file() else [p for p in path.rglob("*") if p.is_file()]
            for member in members:
                found[member.resolve().as_posix()] = member.resolve().relative_to(root.resolve())
    return sorted(found.values(), key=lambda p: p.as_posix())


def _client(args: argparse.Namespace) -> Any:
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=args.endpoint,
        aws_access_key_id=args.access_key_id,
        aws_secret_access_key=args.secret_access_key,
        region_name="auto",
        config=Config(
            # R2 does not need (and older gateways reject) the SDK's default trailing checksums.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            retries={"max_attempts": 5, "mode": "standard"},
            signature_version="s3v4",
        ),
    )


def _note(level: str, message: str) -> None:
    print(f"::{level}::{message}", flush=True)


def upload(args: argparse.Namespace, root: Path) -> int:
    files = collect(args.path.splitlines(), root)
    if not files:
        message = f"no files matched for artifact {args.name!r}: {args.path.strip()!r}"
        if args.if_no_files_found == "error":
            raise ArtifactError(message)
        if args.if_no_files_found == "warn":
            _note("warning", message)
        return 0

    prefix = prefix_for(args.repository, args.run_id, args.run_attempt)
    client = _client(args)
    metadata = {"sha": args.sha[:40], "workflow": args.workflow[:100], "ref": args.ref[:100]}

    def put(relative: Path) -> tuple[str, int]:
        key = artifact_key(prefix, args.name, relative.as_posix())
        client.upload_file(
            str(root / relative),
            args.bucket,
            key,
            ExtraArgs={
                "Metadata": {k: v.encode("ascii", "replace").decode() for k, v in metadata.items()}
            },
        )
        return key, (root / relative).stat().st_size

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(put, files))
    total = sum(size for _, size in results)
    where = f"s3://{args.bucket}/{prefix}/{args.name}/"
    print(f"Uploaded {len(results)} file(s), {total} bytes, to {where}", flush=True)
    _summary(
        f"**{args.name}** — {len(results)} file(s), {total:,} bytes → `{where}`  \n"
        f"Retrieve: `python .github/actions/r2-artifact/r2.py download --name {args.name} "
        f"--run-id {args.run_id} --run-attempt {args.run_attempt} ...`"
    )
    return len(results)


def _list(client: Any, bucket: str, prefix: str) -> Iterator[dict[str, Any]]:
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        yield from page.get("Contents", [])


def download(args: argparse.Namespace, dest_root: Path) -> int:
    prefix = prefix_for(args.repository, args.run_id, args.run_attempt) + "/"
    client = _client(args)
    wanted: list[tuple[str, str, str]] = []  # (key, artifact name, relative path)
    for item in _list(client, args.bucket, prefix):
        name, _, relative = item["Key"][len(prefix) :].partition("/")
        if not relative:
            continue
        if args.name and name != args.name:
            continue
        if args.pattern and not fnmatch.fnmatch(name, args.pattern):
            continue
        wanted.append((item["Key"], name, relative))
    if not wanted:
        raise ArtifactError(
            f"no artifact matched name={args.name!r} pattern={args.pattern!r} under s3://{args.bucket}/{prefix}"
        )

    def get(entry: tuple[str, str, str]) -> None:
        key, name, relative = entry
        target = dest_root / (name if args.pattern else "") / relative
        resolved = target.resolve()
        if dest_root.resolve() not in resolved.parents:
            raise ArtifactError(f"refusing to write outside the destination: {key}")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        client.download_file(args.bucket, key, str(resolved))

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        list(pool.map(get, wanted))
    print(f"Downloaded {len(wanted)} file(s) into {dest_root}", flush=True)
    return len(wanted)


def _summary(markdown: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(markdown + "\n")


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    root.add_argument("mode", choices=("upload", "download"))
    root.add_argument("--name", default="")
    root.add_argument("--path", default="")
    root.add_argument("--pattern", default="")
    root.add_argument("--dest", default=".")
    root.add_argument("--if-no-files-found", default="warn", choices=NO_FILES_POLICIES)
    root.add_argument("--endpoint", default=os.environ.get("R2_ENDPOINT", ""))
    root.add_argument("--bucket", default=os.environ.get("R2_BUCKET", ""))
    root.add_argument("--access-key-id", default=os.environ.get("R2_ACCESS_KEY_ID", ""))
    root.add_argument("--secret-access-key", default=os.environ.get("R2_SECRET_ACCESS_KEY", ""))
    root.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    root.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    root.add_argument("--run-attempt", default=os.environ.get("GITHUB_RUN_ATTEMPT", "1"))
    root.add_argument("--sha", default=os.environ.get("GITHUB_SHA", ""))
    root.add_argument("--workflow", default=os.environ.get("GITHUB_WORKFLOW", ""))
    root.add_argument("--ref", default=os.environ.get("GITHUB_REF", ""))
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if not (args.endpoint and args.bucket and args.access_key_id and args.secret_access_key):
        # A fork's pull request gets no secrets. Evidence with nowhere to go is not a failed build.
        _note(
            "warning", "R2 artifact store is not configured for this run; nothing was transferred."
        )
        return 0
    try:
        if args.mode == "upload":
            if not args.name or not args.path.strip():
                raise ArtifactError("upload needs --name and --path")
            upload(args, Path.cwd())
        else:
            if not (args.name or args.pattern):
                raise ArtifactError("download needs --name or --pattern")
            download(args, Path(args.dest))
    except ArtifactError as failure:
        _note("error", str(failure))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
